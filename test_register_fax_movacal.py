"""Tests for register_fax_movacal.py without IMAP, Slack, Codex, or MobaCal."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from fax_movacal import MovacalQueue, read_json, write_json
from register_fax_movacal import job_identifier, parse_received, register_pdf


JST = timezone(timedelta(hours=9))
RECEIVED = datetime(2026, 12, 22, 11, 51, 15, tzinfo=JST)
PATIENT = {"id": "22", "name": "架空 花子", "birth_date": "1940-03-11", "patient_number": "123456"}
IDENTITY = {"name": "架空花子", "birth_date": "", "patient_number": ""}


class RegisterFaxMovacalTests(unittest.TestCase):
    def test_job_identifier_matches_fax_watcher_for_mail_filename(self):
        with tempfile.TemporaryDirectory() as root:
            pdf = Path(root) / "1794377617-76-3-012623043220261222115115_001.pdf"
            pdf.write_bytes(b"%PDF-fake")
            expected = "FAX-" + sha256(b"1794377617-76:3").hexdigest()[:24]
            self.assertEqual(job_identifier(pdf), expected)

    def test_job_identifier_falls_back_to_content_hash(self):
        with tempfile.TemporaryDirectory() as root:
            pdf = Path(root) / "manual.pdf"
            pdf.write_bytes(b"%PDF-fake")
            expected = "FAX-" + sha256(b"%PDF-fake").hexdigest()[:24]
            self.assertEqual(job_identifier(pdf), expected)

    def test_parse_received_from_filename_and_override(self):
        with tempfile.TemporaryDirectory() as root:
            pdf = Path(root) / "1794377617-76-3-012623043220261222115115_001.pdf"
            pdf.write_bytes(b"%PDF-fake")
            self.assertEqual(parse_received(pdf), RECEIVED)
            self.assertEqual(parse_received(pdf, "2026-12-22 10:00"),
                             datetime(2026, 12, 22, 10, 0, tzinfo=JST))
            self.assertEqual(parse_received(pdf, "2026-12-22T01:00:00+00:00"),
                             datetime(2026, 12, 22, 10, 0, tzinfo=JST))

    def test_dry_run_does_not_write_queue(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            pdf = root / "1794377617-76-3-012623043220261222115115_001.pdf"
            pdf.write_bytes(b"%PDF-fake")
            queue = MovacalQueue(root / "movacal", datetime.min.replace(tzinfo=JST), Mock(), None)
            logs = []
            self.assertEqual(register_pdf(queue, pdf, RECEIVED, dry_run=True, log=logs.append), 0)
            self.assertFalse(queue.root.exists())
            self.assertTrue(any("未登録" in line for line in logs))

    def test_registers_and_marks_done_then_skips_duplicate(self):
        with tempfile.TemporaryDirectory() as root:
            root = Path(root)
            pdf = root / "1794377617-76-3-012623043220261222115115_001.pdf"
            pdf.write_bytes(b"%PDF-fake")
            identifier = job_identifier(pdf)
            browser = Mock()
            browser.run.side_effect = [
                {"status": "ok", "candidates": [PATIENT]},
                {"status": "verified"},
            ]
            queue = MovacalQueue(root / "movacal", datetime.min.replace(tzinfo=JST), browser, None)
            path = queue.root / f"{identifier}.json"
            png = f"{identifier}-01-001.png"
            path.with_suffix("").mkdir(parents=True)
            (path.with_suffix("") / png).write_bytes(b"png")
            write_json(path, {
                "reference": identifier, "received": RECEIVED.isoformat(),
                "pdf": str(pdf), "status": "pending",
                "records": [{
                    "status": "pending", "identity": IDENTITY, "images": [png],
                    "reference": f"{identifier}-01", "text": "架空の本文",
                    "sender": "架空の施設", "document_type": "報告書",
                }],
            })

            logs = []
            self.assertEqual(register_pdf(queue, pdf, RECEIVED, log=logs.append), 0)
            self.assertFalse(path.exists())
            self.assertTrue(path.with_suffix(".done").exists())
            self.assertEqual(read_json(path.with_suffix(".done"))["status"], "done")
            self.assertTrue(any("登録確認 1件、要確認 なし" in line for line in logs))

            browser.reset_mock()
            logs = []
            self.assertEqual(register_pdf(queue, pdf, RECEIVED, log=logs.append), 0)
            browser.run.assert_not_called()
            self.assertTrue(any("すでに処理済み" in line for line in logs))


if __name__ == "__main__":
    unittest.main()
