"""Synthetic FAX coverage. No IMAP, Slack, Codex account, or patient chart is used."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from fax_documents import LAYOUT, OWNERSHIP, TRANSCRIPT, extract_records, verified_layout
from fax_movacal import (BrowserUnavailable, EhrBrowser, MovacalQueue, SessionBusy, patient_by_number,
                         read_json, resolve_patient, write_json)
from fax_watcher import process_fax

try:
    import pymupdf
except ImportError:
    pymupdf = None


JST = timezone(timedelta(hours=9))
RECEIVED = datetime(2026, 12, 2, 16, 30, tzinfo=JST)
PATIENT = {"id": "22", "name": "架空 花子", "birth_date": "1940-03-11", "patient_number": "123456"}
OTHER = {"id": "33", "name": "架空花子", "birth_date": "1942-01-01", "patient_number": "654321"}
IDENTITY = {"name": "架空花子", "birth_date": "", "patient_number": ""}


class MatchingTests(unittest.TestCase):
    def test_exact_match_or_different_name(self):
        self.assertEqual(resolve_patient(IDENTITY, [PATIENT]), PATIENT)
        self.assertIsNone(resolve_patient(IDENTITY, [dict(PATIENT, name="架空花代")]))

    def test_conflict_and_same_name(self):
        self.assertIsNone(resolve_patient(IDENTITY, [PATIENT, OTHER]))
        self.assertIsNone(resolve_patient(dict(IDENTITY, birth_date="1941-01-01"), [PATIENT]))
        with_birth = dict(IDENTITY, birth_date=PATIENT["birth_date"])
        self.assertEqual(resolve_patient(with_birth, [PATIENT, OTHER]), PATIENT)
        self.assertIsNone(resolve_patient(with_birth, [PATIENT, dict(OTHER, birth_date="")]))


class PatientNumberTests(unittest.TestCase):
    def test_matches_only_the_exact_patient_number(self):
        other = {"id": "23", "name": "架空 次郎", "birth_date": "", "patient_number": "1234567"}
        self.assertEqual(patient_by_number([other, PATIENT], "123456"), PATIENT)
        self.assertIsNone(patient_by_number([PATIENT, dict(PATIENT, id="24")], "123456"))
        self.assertIsNone(patient_by_number([PATIENT], "12345"))
        self.assertIsNone(patient_by_number([dict(PATIENT, id="x")], "123456"))


class BrowserLogTests(unittest.TestCase):
    def test_keeps_stage_messages_and_timeouts(self):
        with tempfile.TemporaryDirectory() as root:
            browser = EhrBrowser("ehr-browser", "https://example.invalid/", "架空クリニック")
            browser.LOG = Path(root) / "ehr-browser.log"
            browser.keep_log("create", "fax save stage: dialog=confirm accepted=true\n\n")
            browser.keep_log("create", b"", "300秒で打ち切り")
            browser.keep_log("search", "")
            lines = browser.LOG.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].endswith("create: fax save stage: dialog=confirm accepted=true"))
            self.assertTrue(lines[1].endswith("create: 300秒で打ち切り"))
            self.assertEqual(browser.LOG.stat().st_mode & 0o777, 0o600)

    def test_logs_error_status_and_raises_session_busy(self):
        with tempfile.TemporaryDirectory() as root:
            browser = EhrBrowser("ehr-browser", "https://example.invalid/", "架空クリニック")
            browser.LOG = Path(root) / "ehr-browser.log"
            for status, expected in (("session_busy", SessionBusy), ("runtime_error", BrowserUnavailable)):
                result = SimpleNamespace(stdout=json.dumps({"status": status}), stderr="")
                with patch("fax_movacal.executable", return_value="/fixture/ehr-browser"), \
                        patch("fax_movacal.subprocess.run", return_value=result):
                    with self.assertRaises(expected):
                        browser.run("create", body="架空本文")
            lines = browser.LOG.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(lines[0].endswith("create: session_busy"))
            self.assertTrue(lines[1].endswith("create: runtime_error"))


class BrowserTransportTests(unittest.TestCase):
    def test_uses_stdio_and_keeps_fax_text_and_secrets_out_of_arguments(self):
        browser = EhrBrowser(None, "https://s2.movacal.net/25.6/", "架空医院")
        result = SimpleNamespace(stdout='{"status":"verified"}', stderr="")
        with patch.dict(os.environ, {"EHR_AGENT_BROWSER_PATH": "/fixture/agent-browser",
                                     "SLACK_BOT_TOKEN": "fixture-secret"}), \
                patch("fax_movacal.executable", return_value="/fixture/ehr-browser"), \
                patch("fax_movacal.subprocess.run", return_value=result) as call:
            self.assertEqual(browser.run("create", body="架空本文"), {"status": "verified"})
        args, options = call.call_args
        self.assertEqual(args[0], ["/fixture/ehr-browser", "mobacal", "fax", "--stdio"])
        self.assertEqual(json.loads(options["input"])["body"], "架空本文")
        self.assertEqual(options["env"]["EHR_AGENT_BROWSER_PATH"], "/fixture/agent-browser")
        self.assertNotIn("SLACK_BOT_TOKEN", options["env"])


def region(name, bounds):
    return dict(IDENTITY, name=name, page=1, box=bounds)


class DocumentsTests(unittest.TestCase):
    def test_no_patient_and_overlap(self):
        self.assertEqual(verified_layout({"kind": "non_patient", "unclear": False, "regions": []}, 1),
                         ({}, False))
        result = {"kind": "patient", "unclear": False, "regions": [
            region("架空花子", [0, 0, 520, 1000]), region("架空太郎", [500, 0, 1000, 1000]),
        ]}
        self.assertEqual(verified_layout(result, 1), ({}, True))

    @unittest.skipUnless(pymupdf, "PyMuPDF is required for the raster test")
    def test_two_patients_on_one_page_have_separate_images_and_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pdf = root / "fixture.pdf"
            with pymupdf.open() as document:
                page = document.new_page(width=200, height=150)
                page.draw_rect(pymupdf.Rect(0, 0, 98, 150), color=None, fill=(0, 0, 0))
                document.save(pdf)
            layout = {"kind": "patient", "unclear": False, "regions": [
                region("架空花子", [10, 10, 470, 990]), region("架空太郎", [510, 10, 990, 990]),
            ]}

            def extracted(prompt, images, schema):
                if schema is LAYOUT:
                    return layout
                if schema is OWNERSHIP:
                    self.assertEqual(len(images), 2)
                    return {"belongs_to_patient": True, "complete_section": True}
                self.assertIs(schema, TRANSCRIPT)
                self.assertEqual(len(images), 1)
                samples = set(pymupdf.Pixmap(str(images[0])).samples)
                self.assertIn(samples, ({0}, {255}))
                return {"complete": True, "text": "左側の記載" if samples == {0} else "右側の記載",
                        "sender": "", "document_type": ""}
            codex = Mock()
            codex.extract.side_effect = extracted
            records, review = extract_records(pdf, root / "work", "FAX-test", codex)
            self.assertFalse(review)
            self.assertEqual([r["text"] for r in records], ["左側の記載", "右側の記載"])
            self.assertNotEqual(records[0]["images"], records[1]["images"])

            def partially_unreadable(prompt, images, schema):
                if schema is OWNERSHIP and set(pymupdf.Pixmap(str(images[1])).samples) == {0}:
                    return {"belongs_to_patient": False, "complete_section": True}
                return extracted(prompt, images, schema)
            codex.extract.side_effect = partially_unreadable
            records, review = extract_records(pdf, root / "review", "FAX-test", codex)
            self.assertTrue(review)
            self.assertEqual([r["text"] for r in records], ["右側の記載"])


class QueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.browser = Mock()
        self.notify = Mock()
        self.queue = MovacalQueue(self.root, RECEIVED, self.browser, None)

    def put_record(self):
        path = self.root / "FAX-test.json"
        png = "FAX-test-01-001.png"
        path.with_suffix("").mkdir()
        (path.with_suffix("") / png).write_bytes(b"fixture")
        job = {"reference": "FAX-test", "received": RECEIVED.isoformat(),
               "status": "pending", "records": [{
                   "status": "pending", "identity": IDENTITY, "images": [png],
                   "reference": "FAX-test-01", "text": "架空の本文",
                   "sender": "架空の施設", "document_type": "報告書",
               }]}
        write_json(path, job)
        return path

    def test_cutoff_and_idempotent_enqueue(self):
        self.queue.enqueue("1-42", 1, RECEIVED - timedelta(seconds=1), self.root / "before.pdf")
        self.assertEqual(list(self.root.glob("*.json")), [])
        self.queue.enqueue("1-42", 1, RECEIVED, self.root / "after.pdf")
        path, = self.root.glob("*.json")
        prior = read_json(path)
        self.queue.enqueue("1-42", 1, RECEIVED, self.root / "different.pdf")
        self.assertEqual(read_json(path), prior)
        write_json(path, dict(prior, status="done"))
        self.queue.drain(self.notify, Mock())
        self.queue.enqueue("1-42", 1, RECEIVED, self.root / "different.pdf")
        self.assertFalse(path.exists())
        self.assertEqual(read_json(path.with_suffix(".done"))["pdf"], prior["pdf"])

    def test_timeout_after_save_only_verifies_existing_record(self):
        path = self.put_record()

        def first(action, **data):
            if action == "search":
                return {"status": "ok", "candidates": [PATIENT]}
            self.assertEqual(action, "create")
            self.assertEqual(read_json(path)["records"][0]["status"], "attempted")
            self.assertIn("架空の本文", data["body"])
            self.assertEqual(data["date"], "2026-12-02")
            raise BrowserUnavailable

        self.browser.run.side_effect = first
        self.queue.advance(path, read_json(path), self.notify)
        self.browser.reset_mock(side_effect=True)
        self.browser.run.return_value = {"status": "verified"}
        self.queue.advance(path, read_json(path), self.notify)
        self.assertEqual(self.browser.run.call_count, 1)
        self.assertEqual(self.browser.run.call_args.args, ("verify",))
        self.assertEqual(read_json(path)["status"], "done")
        self.notify.assert_not_called()

    def test_uncertain_absence_goes_to_review_without_creating(self):
        path = self.put_record()
        job = read_json(path)
        job["records"][0].update(status="attempted", patient=PATIENT)
        write_json(path, job)
        self.browser.run.return_value = {"status": "absent"}
        self.queue.advance(path, read_json(path), self.notify)
        self.assertEqual(self.browser.run.call_args.args, ("verify",))
        self.assertIn("保存結果", self.notify.call_args.args[0])

    def test_login_expiry_before_save_can_retry(self):
        path = self.put_record()
        self.browser.run.side_effect = [
            {"status": "ok", "candidates": [PATIENT]}, {"status": "login_required"},
            {"status": "verified"},
        ]
        self.queue.advance(path, read_json(path), self.notify)
        job = read_json(path)
        self.assertEqual(job["records"][0]["status"], "pending")
        self.queue.advance(path, job, self.notify)
        self.assertEqual(self.browser.run.call_args.args, ("create",))
        self.assertEqual(read_json(path)["status"], "done")
        self.notify.assert_not_called()

    def test_session_busy_before_save_resets_to_pending_and_retries(self):
        path = self.put_record()
        self.browser.run.side_effect = [
            {"status": "ok", "candidates": [PATIENT]}, SessionBusy("busy"),
            {"status": "verified"},
        ]
        self.queue.advance(path, read_json(path), self.notify)
        job = read_json(path)
        self.assertEqual(job["records"][0]["status"], "pending")
        self.queue.advance(path, job, self.notify)
        self.assertEqual(self.browser.run.call_args.args, ("create",))
        self.assertEqual(read_json(path)["status"], "done")
        self.notify.assert_not_called()


class LLMChoiceTests(unittest.TestCase):
    def test_reads_received_faxes_with_chatgpt_by_default_and_agy_when_chosen(self):
        from capture_llm import AgyLLM
        from fax_codex import Codex
        with patch.dict("os.environ", {}, clear=False), patch("fax_movacal.executable", return_value="/bin/codex"):
            import os
            os.environ.pop("FAX_LLM", None)
            from fax_movacal import llm_choice
            self.assertEqual(llm_choice(), "codex")
            self.assertIsInstance(MovacalQueue(Path("q"), RECEIVED, Mock(), None).reader(), Codex)
        with patch.dict("os.environ", {"FAX_LLM": "agy"}):
            from fax_movacal import llm_choice
            queue = MovacalQueue(Path("q"), RECEIVED, Mock(), None, llm=llm_choice())
            with queue.reader() as llm:
                self.assertIsInstance(llm, AgyLLM)
        with self.assertRaises(ValueError):
            MovacalQueue(Path("q"), RECEIVED, Mock(), None, llm="openrouter")


class SlackTests(unittest.TestCase):
    def test_queue_failure_does_not_repost_or_skip_other_attachments(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state_path = root / "state.json"
            queue = Mock()
            queue.enqueue.side_effect = [OSError, None, None, None]
            config = dict(llm="fixture", SLACK_BOT_TOKEN="fixture", SLACK_CHANNEL_ID="fixture")
            pdfs = [(1, "one.pdf", b"one"), (2, "two.pdf", b"two")]
            args = SimpleNamespace(llm=None)
            with patch("fax_watcher.transcribe", return_value="架空の全文"), \
                    patch("fax_watcher.summarize", return_value="要約"), \
                    patch("fax_watcher.slack_post") as slack:
                with self.assertRaises(OSError):
                    process_fax("1-10", RECEIVED, pdfs, root, args, config, {}, state_path, queue)
                self.assertEqual(slack.call_count, 2)
                process_fax("1-10", RECEIVED, pdfs, root, args, config,
                            read_json(state_path), state_path, queue)
                self.assertEqual(slack.call_count, 2)
                self.assertEqual(queue.enqueue.call_count, 4)


if __name__ == "__main__":
    unittest.main()
