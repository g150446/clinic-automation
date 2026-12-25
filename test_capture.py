"""Synthetic capture pipeline coverage. No Slack, LLM account, Caravan or patient chart is used."""

import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import uuid

from capture_destinations import (ConfigError, Destinations, add_category, folder_choice, parse, render,
                                  template_values)
from capture_handlers import NeedsReview, Retry, find_patient, movacal, movacal_box, reference
from capture_relocate import plan
from capture_server import accept, make_handler, peer_allowed, Rejected, TailscaleAuthorizer, watch
from capture_slack import NEW_FOLDER, blocks, edit_view, register, submitted_edits
from capture_store import Store
from capture_triage import MOVACAL_MAX_SIDE, PatientDirectory, normalized, rank_patients, rotated, to_png
from capture_worker import Worker

try:
    import pymupdf
except ImportError:
    pymupdf = None

JPEG = b"\xff\xd8\xff\xe0fake-jpeg"
PATIENT = {"id": "22", "name": "架空 花子", "birth_date": "1940-03-11", "patient_number": "123456"}


def config(root):
    return {"destinations": [
        {"id": "karte", "label": "診療", "handler": "movacal", "categories": ["皮膚所見", "その他"]},
        {"id": "accounting", "label": "会計", "handler": "accounting", "root": str(root / "会計"),
         "categories": {"未払い": "未払い", "支払い済み": "支払い済みFree未処理"},
         "path": "{folder}", "filename": "{date}_{vendor}_{amount}"},
        {"id": "docs", "label": "書類", "handler": "archive", "root": str(root / "書類"),
         "categories": {"契約": "取引先関連"}, "path": "{folder}/{year}", "filename": "{date}_{title}",
         "new_folders": True},
        {"id": "box", "label": "患者の書類", "handler": "movacal_box", "categories": ["検査結果", "介護保険証"]},
    ]}


def proposal(**changes):
    base = {"destination": "docs", "category": "契約", "confidence": "high", "reason": "契約書",
            "summary": "保守契約書", "title": "保守契約", "document_date": "2026-12-10",
            "document_type": "", "patient_name": "", "patient_birth_date": "", "transcript": "",
            "vendor": "", "amount": "", "tax_rate": "", "account_item": "", "patients": []}
    return dict(base, **changes)


class Fixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = Store(self.root / "capture")
        (self.root / "dest.json").write_text(json.dumps(config(self.root)), encoding="utf-8")
        self.destinations = Destinations(self.root / "dest.json")
        self.notifier = Mock()

    def tearDown(self):
        self.temp.cleanup()

    def receive(self, photos=(JPEG,), comment="メモ"):
        capture_id = str(uuid.uuid4())
        accept(self.store, {"id": capture_id, "comment": comment,
                            "taken_at": "2026-12-15T10:30:00+09:00"}, list(photos))
        return capture_id

    def worker(self, llm=None, browser=None):
        return Worker(self.store, self.destinations, lambda: llm, None, browser, self.notifier,
                      log=lambda message: None)


class DestinationTests(Fixture):
    def test_rejects_bad_templates_and_handlers(self):
        bad = config(self.root)
        bad["destinations"][1]["filename"] = "{date}_{secret}"
        with self.assertRaises(ConfigError):
            parse(bad)
        bad = config(self.root)
        bad["destinations"][2]["handler"] = "shell"
        with self.assertRaises(ConfigError):
            parse(bad)

    def test_render_stays_inside_root(self):
        destination = parse(config(self.root))["docs"]
        values = template_values("契約", "取引先関連", "2026-12-10", title="../../etc/passwd")
        path = render(destination, values, ".jpg")
        self.assertEqual(path.parent, self.root / "書類" / "取引先関連" / "2026")
        self.assertNotIn("/", path.name)

    def test_folder_choice_reuses_existing_and_cleans(self):
        destination = parse(config(self.root))["docs"]
        self.assertEqual(folder_choice(destination, "取引先関連"), ("契約", False))
        self.assertEqual(folder_choice(destination, "契約"), ("契約", False))
        self.assertEqual(folder_choice(destination, " 保険/../会社 "), ("保険-..-会社", True))
        self.assertIsNone(folder_choice(destination, " / "))
        self.assertIsNone(folder_choice(destination, ""))

    def test_add_category_once_and_only_for_archive(self):
        path = self.root / "dest.json"
        self.assertTrue(add_category(path, "docs", "保険会社"))
        self.assertFalse(add_category(path, "docs", "保険会社"))
        self.assertTrue(add_category(path, "karte", "紹介状"))  # list form
        loaded = parse(json.loads(path.read_text(encoding="utf-8")))
        self.assertEqual(loaded["docs"]["categories"]["保険会社"], "保険会社")
        self.assertIn("紹介状", loaded["karte"]["categories"])
        bad = config(self.root)
        bad["destinations"][1]["new_folders"] = True
        with self.assertRaises(ConfigError):
            parse(bad)

    def test_broken_file_keeps_previous_configuration(self):
        first, error = self.destinations.get()
        self.assertIsNone(error)
        (self.root / "dest.json").write_text("{broken", encoding="utf-8")
        again, error = self.destinations.get()
        self.assertIs(again, first)
        self.assertIn("前の設定", error)


class ReceiveTests(Fixture):
    def test_duplicate_id_is_not_stored_twice(self):
        capture_id = str(uuid.uuid4())
        fields = {"id": capture_id, "comment": "x", "taken_at": "2026-12-15T10:30:00+09:00"}
        first = accept(self.store, fields, [JPEG, JPEG])
        second = accept(self.store, fields, [b"\xff\xd8\xffother"])
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["photos"], second["photos"])
        self.assertEqual(len(list(self.store.photo_dir(capture_id).iterdir())), 2)

    def test_rejects_non_jpeg_and_bad_ids(self):
        with self.assertRaises(Rejected):
            accept(self.store, {"id": str(uuid.uuid4())}, [b"%PDF"])
        with self.assertRaises(Rejected):
            accept(self.store, {"id": "../../x"}, [JPEG])

    def test_peer_allowed_needs_same_owner_untagged_and_listed_device(self):
        def whois(login, name="my-phone", tags=None):
            return {"Node": {"ComputedName": name, "Tags": tags}, "UserProfile": {"LoginName": login}}
        self.assertTrue(peer_allowed(whois("me@github"), "me@github"))
        self.assertFalse(peer_allowed(whois("other@github"), "me@github"))
        self.assertFalse(peer_allowed(whois("me@github", tags=["tag:server"]), "me@github"))
        self.assertFalse(peer_allowed(whois("me@github"), None))
        self.assertTrue(peer_allowed(whois("me@github"), "me@github", {"my-phone"}))
        self.assertFalse(peer_allowed(whois("me@github", name="ipad"), "me@github", {"my-phone"}))

    def test_authorizer_asks_tailscale_and_caches(self):
        calls = []

        def run(args, **kwargs):
            calls.append(args[-1])
            login = {"100.1.1.1": "me@github", "100.2.2.2": "me@github"}.get(args[-1])
            if not login:
                return Mock(returncode=1, stdout="")
            return Mock(returncode=0, stdout=json.dumps(
                {"Node": {"ComputedName": "x"}, "UserProfile": {"LoginName": login}}))
        authorize = TailscaleAuthorizer("tailscale", "100.1.1.1", log=lambda m: None, run=run)
        self.assertTrue(authorize("100.2.2.2"))
        self.assertTrue(authorize("100.2.2.2"))
        self.assertFalse(authorize("192.168.1.5"))
        self.assertEqual(calls, ["100.1.1.1", "100.2.2.2", "192.168.1.5"])

    def test_http_requires_allowed_device_and_parses_multipart(self):
        from http.server import ThreadingHTTPServer
        wake = threading.Event()
        allowed = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, lambda ip: bool(allowed),
                                                                     wake.set, log=lambda m: None))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_address[1]}"
        capture_id = str(uuid.uuid4())
        boundary = "XyZ"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"id\"\r\n\r\n{capture_id}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"comment\"\r\n\r\nやまだ 皮膚\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"a.jpg\"\r\n"
                f"Content-Type: image/jpeg\r\n\r\n").encode() + JPEG + f"\r\n--{boundary}--\r\n".encode()

        def post():
            return urlopen(Request(url + "/api/captures", data=body, method="POST", headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}"}), timeout=5)
        try:
            with self.assertRaises(HTTPError) as caught:
                post()
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()
            allowed.append(True)
            with post() as response:
                result = json.load(response)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result["id"], capture_id)
        self.assertTrue(wake.is_set())
        self.assertEqual(self.store.read(capture_id)["comment"], "やまだ 皮膚")


class TriageTests(Fixture):
    def test_normalized_keeps_answers_within_configuration(self):
        destinations, _ = self.destinations.get()
        result = normalized(proposal(destination="nowhere", category="?", document_date="昨日",
                                     amount="¥3,300"), destinations, "2026-12-15T10:30:00+09:00")
        self.assertEqual(result["destination"], "karte")
        self.assertEqual(result["category"], "皮膚所見")
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(result["document_date"], "2026-12-15")
        self.assertEqual(result["amount"], "3300")

    def test_normalized_new_folder_only_where_allowed(self):
        destinations, _ = self.destinations.get()
        taken = "2026-12-15T10:30:00+09:00"
        result = normalized(proposal(category="?", new_folder="保険会社"), destinations, taken)
        self.assertEqual((result["category"], result["new_folder"], result["confidence"]), ("保険会社", "保険会社", "high"))
        result = normalized(proposal(new_folder="取引先関連"), destinations, taken)
        self.assertEqual((result["category"], result["new_folder"]), ("契約", ""))
        result = normalized(proposal(destination="accounting", category="未払い", new_folder="雑"), destinations, taken)
        self.assertEqual((result["category"], result["new_folder"]), ("未払い", ""))

    def test_normalized_rotations_match_photo_count(self):
        destinations, _ = self.destinations.get()
        taken = "2026-12-15T10:30:00+09:00"
        self.assertEqual(normalized(proposal(rotations=[90, 45, 180, 270]), destinations, taken, 3)["rotations"],
                         [90, 0, 180])
        self.assertEqual(normalized(proposal(), destinations, taken, 2)["rotations"], [0, 0])

    @unittest.skipIf(pymupdf is None, "PyMuPDF is required for image conversion")
    def test_to_png_scales_to_the_longest_side(self):
        source = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 2400, 1800), False)
        source.clear_with(200)
        path = self.root / "s.jpg"
        path.write_bytes(source.tobytes("jpeg"))
        small = pymupdf.Pixmap(str(to_png(path, self.root / "m.png", MOVACAL_MAX_SIDE, 90)))
        self.assertEqual((small.width, small.height), (1200, 1600))
        large = pymupdf.Pixmap(str(to_png(path, self.root / "l.png")))
        self.assertEqual((large.width, large.height), (2400, 1800))

    @unittest.skipIf(pymupdf is None, "PyMuPDF is required for image conversion")
    def test_rotated_turns_clockwise_pixel_for_pixel(self):
        source = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 4, 2), False)
        source.clear_with(255)
        source.set_pixel(0, 0, (255, 0, 0))  # red at top-left
        path = self.root / "s.png"
        path.write_bytes(source.tobytes("png"))
        turned = rotated(path, 90)  # clockwise: top-left goes to top-right
        self.assertEqual((turned.width, turned.height), (2, 4))
        self.assertEqual(turned.pixel(1, 0), (255, 0, 0))
        self.assertEqual(rotated(path, 180).pixel(3, 1), (255, 0, 0))
        self.assertEqual(rotated(path, 270).pixel(0, 3), (255, 0, 0))
        self.assertEqual(rotated(path, 0).pixel(0, 0), (255, 0, 0))

    def test_rank_patients_by_name_then_visit(self):
        patients = [{"id": "1", "name": "山田 太郎", "kana": "ヤマダ タロウ"},
                    {"id": "2", "name": "山田 花子", "kana": "ヤマダ ハナコ"},
                    {"id": "3", "name": "架空 次郎", "kana": "カクウ ジロウ"}]
        visits = [{"date": "2026-12-15", "patientId": "2"}]
        ranked = rank_patients("やまだ", "2026-12-15", patients, visits)
        self.assertEqual([c["name"] for c in ranked], ["山田 花子", "山田 太郎"])
        self.assertTrue(ranked[0]["visit"])
        self.assertEqual([c["name"] for c in rank_patients("", "2026-12-15", patients, visits)],
                         ["山田 花子"])

    def test_directory_confirms_caravan_patients_by_number(self):
        class Caravan:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def list_patients(self):
                return {"data": {"patients": [{"id": "u1", "name": "架空 花子", "kana": "カクウ ハナコ",
                                               "number": "123456"}]}}

            def list_appointments(self, start, end):
                return {"data": {"appointments": []}}

        browser = Mock(run=Mock(return_value={"status": "ok", "candidates": [PATIENT]}))
        [candidate] = PatientDirectory(Caravan, browser).candidates("架空", "2026-12-15")
        self.assertEqual((candidate["number"], candidate["movacal"]), ("123456", PATIENT))
        browser.run.assert_called_once_with("search", name="123456")


class WorkerTests(Fixture):
    @unittest.skipIf(pymupdf is None, "PyMuPDF is required for image conversion")
    def test_triage_then_approve_saves_once(self):
        source = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
        photo = source.tobytes("jpeg")
        capture_id = self.receive([photo, photo])
        llm = Mock(name="llm")
        llm.name = "fake"
        llm.extract.return_value = proposal()
        worker = self.worker(llm)
        worker.step()
        job = self.store.read(capture_id)
        self.assertEqual(job["status"], "proposed")
        self.notifier.propose.assert_called_with(capture_id)  # Notifier.propose posts at most once.
        self.assertFalse((self.root / "書類").exists())  # Nothing is saved before approval.

        self.store.update(capture_id, lambda j: j.update(status="approved"))
        worker.step()
        job = self.store.read(capture_id)
        self.assertEqual(job["status"], "done")
        saved = sorted((self.root / "書類" / "取引先関連" / "2026").iterdir())
        self.assertEqual([p.name for p in saved], ["2026-12-10_保守契約-01.jpg", "2026-12-10_保守契約-02.jpg"])
        self.assertEqual(len(self.store.entries()), 2)

        self.store.update(capture_id, lambda j: j.update(status="approved"))
        worker.step()
        self.assertEqual(len(list(saved[0].parent.iterdir())), 2)  # Re-running copies nothing new.

    def test_new_folder_is_created_and_remembered(self):
        capture_id = self.receive()
        self.store.update(capture_id, lambda j: j.update(status="approved", proposal=proposal(
            category="保険会社", new_folder="保険会社")))
        self.worker().step()
        job = self.store.read(capture_id)
        self.assertEqual(job["status"], "done")
        self.assertIn("次回から選択肢", job["result"])
        self.assertTrue((self.root / "書類" / "保険会社" / "2026" / "2026-12-10_保守契約.jpg").is_file())
        self.assertIn("保険会社", self.destinations.get()[0]["docs"]["categories"])

    @unittest.skipIf(pymupdf is None, "PyMuPDF is required for image conversion")
    def test_saves_turned_upright(self):
        source = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False)
        capture_id = self.receive([source.tobytes("jpeg")])
        self.store.update(capture_id, lambda j: j.update(status="approved", slack={},
                                                         proposal=proposal(rotations=[90])))
        self.worker().step()
        target = self.root / "書類" / "取引先関連" / "2026" / "2026-12-10_保守契約.jpg"
        saved = pymupdf.Pixmap(str(target))
        self.assertEqual((saved.width, saved.height), (30, 40))
        entry = self.store.entries()[-1]
        self.assertEqual(entry["rotation"], 90)
        from hashlib import sha256
        self.assertEqual(entry["sha256"], sha256(target.read_bytes()).hexdigest())  # relocate checks this

    def test_rejected_and_unapproved_are_never_processed(self):
        capture_id = self.receive()
        self.store.update(capture_id, lambda j: j.update(status="rejected", proposal=proposal(), slack={}))
        self.worker().step()
        self.assertEqual(self.store.read(capture_id)["status"], "rejected")
        self.assertFalse((self.root / "書類").exists())

    def test_accounting_writes_freee_draft(self):
        capture_id = self.receive()
        self.store.update(capture_id, lambda j: j.update(status="approved", slack={}, proposal=proposal(
            destination="accounting", category="支払い済み", vendor="架空商店", amount="3300",
            title="消耗品")))
        self.worker().step()
        job = self.store.read(capture_id)
        self.assertEqual(job["status"], "done", job.get("result"))
        folder = self.root / "会計" / "支払い済みFree未処理"
        self.assertTrue((folder / "2026-12-10_架空商店_3300.jpg").is_file())
        draft = json.loads((folder / "2026-12-10_架空商店_3300.json").read_text(encoding="utf-8"))
        self.assertEqual((draft["amount"], draft["partner_name"], draft["freee"]), (3300, "架空商店", None))


@unittest.skipIf(pymupdf is None, "PyMuPDF is required for image conversion")
class MovacalTests(Fixture):
    def setUp(self):
        super().setUp()
        photo = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False).tobytes("jpeg")
        self.capture_id = self.receive([photo], comment="やまだ 皮膚")
        self.destination = self.destinations.get()[0]["karte"]
        self.store.update(self.capture_id, lambda j: j.update(proposal=proposal(
            destination="karte", category="皮膚所見", transcript="右下腿に発赤", patient=PATIENT)))

    def run_handler(self, browser):
        job = self.store.read(self.capture_id)
        return movacal(self.store, job, self.destination, {"browser": browser})

    def test_creates_then_only_verifies(self):
        browser = Mock()
        browser.run.return_value = {"status": "verified"}
        message = self.run_handler(browser)
        self.assertIn("架空 花子", message)
        action, request = browser.run.call_args.args[0], browser.run.call_args.kwargs
        self.assertEqual(action, "create")
        ref = reference(self.capture_id)
        self.assertIn(f"登録識別子 {ref}", request["body"].splitlines())
        self.assertEqual(request["images"], [f"{ref}-001.png"])
        self.assertTrue(Path(request["files"][0]).read_bytes().startswith(b"\x89PNG"))
        self.assertEqual(self.run_handler(browser), message)
        self.assertEqual(browser.run.call_count, 1)

    def test_unknown_save_outcome_is_verified_not_recreated(self):
        browser = Mock()
        browser.run.return_value = {"status": "save_unverified"}
        with self.assertRaises(NeedsReview):
            self.run_handler(browser)
        browser.run.return_value = {"status": "verified"}
        self.run_handler(browser)
        self.assertEqual([c.args[0] for c in browser.run.call_args_list], ["create", "verify"])

    def test_login_retries_and_unclear_patient_needs_review(self):
        browser = Mock()
        browser.run.return_value = {"status": "login_required"}
        with self.assertRaises(Retry):
            self.run_handler(browser)
        self.store.update(self.capture_id, lambda j: (j.pop("movacal"), j["proposal"].update(
            patient=None, patient_name="架空花子")))
        browser.run.return_value = {"status": "ok", "candidates": [PATIENT, dict(PATIENT, id="33")]}
        with self.assertRaisesRegex(NeedsReview, "同姓同名の候補が複数"):
            self.run_handler(browser)

    def test_find_patient_resolves_exact_kana_via_caravan_and_rejects_ambiguity(self):
        other = {"id": "33", "name": "架空 華子", "birth_date": "1955-05-05", "patient_number": "654321"}

        class Caravan:
            patients = [{"id": "u1", "name": "架空 花子", "kana": "かくう はなこ", "number": "123456"}]

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def list_patients(self):
                return {"data": {"patients": self.patients}}

            def list_appointments(self, start, end):
                return {"data": {"appointments": []}}

        def search_side_effect(action, **kwargs):
            if kwargs["name"] == "123456":
                return {"status": "ok", "candidates": [PATIENT]}
            if kwargs["name"] == "654321":
                return {"status": "ok", "candidates": [other]}
            return {"status": "ok", "candidates": []}

        browser = Mock(run=Mock(side_effect=search_side_effect))
        directory = PatientDirectory(Caravan, browser)
        decision = {"patient_name": "カクウ ハナコ", "patient_birth_date": "", "document_date": "2026-12-15"}
        self.assertEqual(find_patient(browser, decision, directory), PATIENT)

        # Ambiguous kana in Caravan needs birth_date.
        Caravan.patients = [
            {"id": "u1", "name": "架空 花子", "kana": "かくう はなこ", "number": "123456"},
            {"id": "u2", "name": "架空 華子", "kana": "かくう はなこ", "number": "654321"},
        ]
        directory.cached = None
        with self.assertRaisesRegex(NeedsReview, "漢字のフルネーム"):
            find_patient(browser, decision, directory)
        self.assertEqual(
            find_patient(browser, dict(decision, patient_birth_date="1940-03-11"), directory),
            PATIENT,
        )

        # Another plausible candidate returned by MobaCal itself (e.g. outpatient) blocks Caravan override.
        Caravan.patients = [{"id": "u1", "name": "架空 花子", "kana": "かくう はなこ", "number": "123456"}]
        directory.cached = None

        def with_outpatient(action, **kwargs):
            if kwargs["name"] == "123456":
                return {"status": "ok", "candidates": [PATIENT]}
            return {"status": "ok", "candidates": [PATIENT, other]}

        browser.run.side_effect = with_outpatient
        with self.assertRaises(NeedsReview):
            find_patient(browser, decision, directory)
        self.assertEqual(
            find_patient(browser, dict(decision, patient_birth_date="1940-03-11"), directory),
            PATIENT,
        )


class MovacalBoxTests(Fixture):
    def setUp(self):
        super().setUp()
        photo = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 30), False).tobytes("jpeg")
        self.capture_id = self.receive([photo, photo], comment="やまだ 採血")
        self.destination = self.destinations.get()[0]["box"]
        self.store.update(self.capture_id, lambda j: j.update(proposal=proposal(
            destination="box", category="検査結果", title="採血結果", document_date="2026-12-04",
            patient=PATIENT, rotations=[90, 0])))

    def run_handler(self, browser):
        job = self.store.read(self.capture_id)
        return movacal_box(self.store, job, self.destination, {"browser": browser})

    def test_uploads_upright_jpegs_with_the_reference_once(self):
        browser = Mock()
        browser.run.return_value = {"status": "verified"}
        message = self.run_handler(browser)
        self.assertIn("書類BOX（検査結果）に2枚", message)
        action, request = browser.run.call_args.args[0], browser.run.call_args.kwargs
        self.assertEqual(action, "box_upload")
        ref = reference(self.capture_id)
        self.assertEqual(request["images"], [f"{ref}-001.jpg", f"{ref}-002.jpg"])
        self.assertEqual((request["category"], request["title"], request["date"]),
                         ("検査結果", "採血結果", "2026-12-04"))
        self.assertTrue(request["comment"].endswith(f"登録識別子 {ref}"))
        first = pymupdf.Pixmap(request["files"][0])
        self.assertEqual((first.width, first.height), (30, 40))  # turned 90°
        self.assertEqual(self.run_handler(browser), message)
        self.assertEqual(browser.run.call_count, 1)

    def test_unconfirmed_upload_is_sent_again_and_bad_category_needs_review(self):
        browser = Mock()
        browser.run.return_value = {"status": "save_unverified"}
        with self.assertRaisesRegex(NeedsReview, "まだ入っていない写真だけ"):
            self.run_handler(browser)
        browser.run.return_value = {"status": "category_unverified"}
        with self.assertRaisesRegex(NeedsReview, "区分「検査結果」"):
            self.run_handler(browser)
        browser.run.return_value = {"status": "login_required"}
        with self.assertRaises(Retry):
            self.run_handler(browser)
        self.assertEqual({c.args[0] for c in browser.run.call_args_list}, {"box_upload"})


class FakeApp:
    def __init__(self):
        self.handlers = {}

    def action(self, name):
        return lambda function: self.handlers.setdefault(name, function)

    view = action


class SlackTests(Fixture):
    def setUp(self):
        super().setUp()
        self.capture_id = self.receive()
        self.store.update(self.capture_id, lambda j: j.update(status="proposed", proposal=proposal(
            destination="karte", category="皮膚所見", patients=[
                {"name": "架空 花子", "kana": "", "visit": True, "movacal": PATIENT},
                {"name": "架空 次郎", "kana": "", "visit": False, "movacal": None}])))
        self.app = FakeApp()
        self.wake = threading.Event()
        register(self.app, self.store, self.destinations, None, {"UAPPROVER"}, self.wake, self.notifier)

    def press(self, name, user="UAPPROVER", **action):
        body = {"user": {"id": user}, "channel": {"id": "C1"}, "trigger_id": "t",
                "message": {"blocks": blocks(self.store.read(self.capture_id), self.destinations.get()[0])[0]}}
        action.setdefault("value", self.capture_id)
        self.app.handlers[name](ack=Mock(), body=body, action=action, client=Mock())

    def test_message_has_text_only_and_controls(self):
        content, text = blocks(self.store.read(self.capture_id), self.destinations.get()[0])
        kinds = [block["type"] for block in content]
        self.assertNotIn("向きの補正", json.dumps(content, ensure_ascii=False))
        self.store.update(self.capture_id, lambda j: j["proposal"].update(rotations=[180]))
        shown = json.dumps(blocks(self.store.read(self.capture_id), self.destinations.get()[0])[0], ensure_ascii=False)
        self.assertIn("1枚目 180°", shown)
        self.assertNotIn("image", kinds)
        ids = [e["action_id"] for b in content if b["type"] == "actions" for e in b["elements"]]
        self.assertEqual(ids, ["destination", "category", "patient", "edit", "approve", "reject"])

    def test_only_approvers_can_approve(self):
        self.press("approve", user="USOMEONE")
        self.assertEqual(self.store.read(self.capture_id)["status"], "proposed")
        self.assertFalse(self.wake.is_set())
        self.press("approve")
        job = self.store.read(self.capture_id)
        self.assertEqual((job["status"], job["decided_by"]), ("approved", "UAPPROVER"))
        self.assertEqual(job["edits"]["patient"], PATIENT)  # The shown default is what is approved.
        self.assertTrue(self.wake.is_set())
        self.press("reject")
        self.assertEqual(self.store.read(self.capture_id)["status"], "approved")

    def test_select_other_patient_and_destination(self):
        self.press("patient", selected_option={"value": "1"})
        edits = self.store.read(self.capture_id)["edits"]
        self.assertEqual((edits["patient"], edits["patient_name"]), (None, "架空 次郎"))
        self.press("destination", selected_option={"value": "accounting"})
        edits = self.store.read(self.capture_id)["edits"]
        self.assertEqual((edits["destination"], edits["category"]), ("accounting", "未払い"))

    def test_switching_between_patient_destinations_keeps_patient_selection(self):
        self.store.update(self.capture_id, lambda j: j["proposal"].update(
            destination="box", category="検査結果", patient_name="カクウ ハナコ"))
        self.press("destination", selected_option={"value": "karte"})
        edits = self.store.read(self.capture_id)["edits"]
        self.assertNotIn("patient_choice", edits)
        self.press("approve")
        job = self.store.read(self.capture_id)
        self.assertEqual(job["edits"]["patient"], PATIENT)
        self.assertEqual(job["edits"]["patient_name"], "架空 花子")

    def test_switching_via_non_patient_destination_restores_default_patient(self):
        self.press("destination", selected_option={"value": "accounting"})
        self.press("destination", selected_option={"value": "box"})
        self.press("approve")
        job = self.store.read(self.capture_id)
        self.assertEqual(job["edits"]["patient"], PATIENT)

    def test_edit_modal_keeps_selected_patient_when_only_other_fields_change(self):
        self.store.update(self.capture_id, lambda j: j["proposal"].update(patient_name="カクウ ハナコ"))
        job = self.store.read(self.capture_id)
        view = edit_view(job, self.destinations.get()[0])
        initial_name = next(b["element"]["initial_value"] for b in view["blocks"] if b["block_id"] == "patient_name")
        self.assertEqual(initial_name, "架空 花子")
        submitted = {"state": {"values": {
            "document_date": {"value": {"type": "datepicker", "selected_date": "2026-12-10"}},
            "patient_name": {"value": {"type": "plain_text_input", "value": "架空 花子"}},
            "patient_birth_date": {"value": {"type": "plain_text_input", "value": ""}},
            "rotations": {"value": {"type": "plain_text_input", "value": "90"}},
        }}}
        edits, errors = submitted_edits(submitted, job)
        self.assertEqual(errors, {})
        self.assertEqual(edits, {"rotations": [90]})

        submitted["state"]["values"]["patient_birth_date"]["value"]["value"] = "1940-03-11"
        edits, errors = submitted_edits(submitted, job)
        self.assertEqual(errors, {})
        self.assertEqual(edits["patient_name"], "架空 花子")
        self.assertIsNone(edits["patient"])

    def test_new_folder_from_slack(self):
        options = lambda: [o["value"] for b in blocks(self.store.read(self.capture_id), self.destinations.get()[0])[0]
                           if b["type"] == "actions" for e in b["elements"] if e["action_id"] == "category"
                           for o in e["options"]]
        self.assertNotIn(NEW_FOLDER, options())  # karte has no folders
        self.press("destination", selected_option={"value": "docs"})
        self.assertEqual(options()[-1], NEW_FOLDER)
        client = Mock()
        body = {"user": {"id": "UAPPROVER"}, "channel": {"id": "C1"}, "trigger_id": "t",
                "message": {"blocks": blocks(self.store.read(self.capture_id), self.destinations.get()[0])[0]}}
        self.app.handlers["category"](ack=Mock(), body=body, action={"selected_option": {"value": NEW_FOLDER}},
                                      client=client)
        view = client.views_open.call_args.kwargs["view"]
        self.assertEqual(view["callback_id"], "new_folder")
        view["state"] = {"values": {"folder": {"value": {"type": "plain_text_input", "value": ""}}}}
        ack = Mock()
        self.app.handlers["new_folder"](ack=ack, body={"user": {"id": "UAPPROVER"}}, view=view)
        self.assertIn("folder", ack.call_args.kwargs["errors"])
        view["state"]["values"]["folder"]["value"]["value"] = "保険会社"
        self.app.handlers["new_folder"](ack=Mock(), body={"user": {"id": "UAPPROVER"}}, view=view)
        edits = self.store.read(self.capture_id)["edits"]
        self.assertEqual((edits["category"], edits["new_folder"]), ("保険会社", "保険会社"))
        shown = json.dumps(blocks(self.store.read(self.capture_id), self.destinations.get()[0])[0], ensure_ascii=False)
        self.assertIn("新規フォルダを作成", shown)
        self.assertIn("保険会社/2026", shown)
        self.press("category", selected_option={"value": "契約"})
        edits = self.store.read(self.capture_id)["edits"]
        self.assertEqual((edits["category"], edits["new_folder"]), ("契約", ""))

    def test_edit_modal_validation(self):
        job = self.store.read(self.capture_id)
        view = {"state": {"values": {
            "document_date": {"value": {"type": "datepicker", "selected_date": "2026-12-11"}},
            "patient_name": {"value": {"type": "plain_text_input", "value": "架空 三郎"}},
            "patient_birth_date": {"value": {"type": "plain_text_input", "value": "1940/1/1"}}}}}
        edits, errors = submitted_edits(view, job)
        self.assertIn("patient_birth_date", errors)
        view["state"]["values"]["patient_birth_date"]["value"]["value"] = "1940-01-01"
        edits, errors = submitted_edits(view, job)
        self.assertEqual(errors, {})
        self.assertEqual((edits["document_date"], edits["patient"]), ("2026-12-11", None))
        view["state"]["values"]["rotations"] = {"value": {"type": "plain_text_input", "value": "45"}}
        self.assertIn("rotations", submitted_edits(view, job)[1])
        view["state"]["values"]["rotations"]["value"]["value"] = "90°"
        edits, errors = submitted_edits(view, job)
        self.assertEqual((errors, edits["rotations"]), ({}, [90]))


class ConnectionTests(Fixture):
    def run_watch(self, states):
        clock = iter(range(0, 10000, 30))
        states = iter(states)
        stop = threading.Event()

        def sleep(_):
            if stop.is_set():
                return
        def connected():
            try:
                return next(states)
            except StopIteration:
                stop.set()
                return True
        return watch(connected, stop, lambda m: None, clock=lambda: next(clock), sleep=sleep)

    def test_watch_restarts_only_when_down_for_two_minutes(self):
        self.assertTrue(self.run_watch([True, False, False, False, False, False]))
        self.assertFalse(self.run_watch([False, False, True, False, False, True, True]))

    def test_remind_pending_posts_links_once(self):
        from capture_slack import Notifier
        client = Mock()
        client.chat_getPermalink.return_value = {"permalink": "https://example.slack.com/p1"}
        notifier = Notifier(client, "C1", self.store, self.destinations, log=lambda m: None)
        notifier.remind_pending()
        client.chat_postMessage.assert_not_called()
        capture_id = self.receive()
        self.store.update(capture_id, lambda j: j.update(status="proposed", proposal=proposal(),
                                                         slack={"channel": "C1", "ts": "1.2"}))
        notifier.remind_pending()
        text = client.chat_postMessage.call_args.kwargs["text"]
        self.assertIn("承認待ちが 1 件", text)
        self.assertIn("https://example.slack.com/p1", text)
        client.chat_update.assert_called()
        notifier.remind_pending()
        self.assertEqual(client.chat_postMessage.call_count, 1)  # Same items: not announced again.


class RelocateTests(Fixture):
    def test_moves_follow_the_new_layout(self):
        capture_id = self.receive()
        self.store.update(capture_id, lambda j: j.update(status="approved", slack={}, proposal=proposal()))
        self.worker().step()
        changed = config(self.root)
        changed["destinations"][2]["path"] = "{folder}"
        (self.root / "dest.json").write_text(json.dumps(changed), encoding="utf-8")
        moves, problems = plan(self.store, self.destinations.get()[0])
        self.assertEqual(problems, [])
        self.assertEqual([(s.parent.name, t.parent.name) for _, s, t, _ in moves], [("2026", "取引先関連")])


if __name__ == "__main__":
    unittest.main()
