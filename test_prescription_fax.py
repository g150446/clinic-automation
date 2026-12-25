"""prescription_fax のテスト。caravan・モバカルには接続しない。"""

from datetime import date, datetime
import unittest
from unittest import mock

from fax_movacal import BrowserUnavailable, SessionBusy
from fax_watcher import JST
import prescription_fax
from prescription_fax import main, prepare, select_visit, send
from visit_karte_check import Visit

DAY = date(2026, 12, 25)
PATIENT = {"id": "22", "name": "架空 太郎", "birth_date": "1940-03-11", "patient_number": "123456"}
READY = {"status": "ready", "document": "610", "pharmacy": "架空薬局", "fax_number": "0123-45-6789",
         "previous_date": "2026-12-11"}


def visit(name="架空 太郎", number="123456"):
    return Visit(name, datetime(2026, 12, 25, 13, 30, tzinfo=JST), "14:00", "架空ホーム", number)


class FakeBrowser:
    def __init__(self, prepared=READY, sent=None):
        self.prepared, self.sent = prepared, sent or {"status": "sent"}
        self.calls = []

    def run(self, action, **data):
        self.calls.append(action)
        if action == "search":
            return {"status": "ok", "candidates": [PATIENT]}
        if action == "prescription_fax_prepare":
            if isinstance(self.prepared, Exception):
                raise self.prepared
            return self.prepared
        if action == "prescription_fax_send":
            assert data["document"] == "610" and data["fax_number"] == "0123-45-6789"
            self.send_data = data
            return self.sent
        raise AssertionError(action)


APPOINTMENT = {"date": "2026-12-25", "startTime": "13:30", "endTime": "14:00", "staffIds": ["me"],
               "patientId": "p1", "patientName": "架空 太郎", "facilityName": "架空ホーム"}


class SelectTest(unittest.TestCase):
    def test_by_number_or_name(self):
        visits = [visit(), visit("架空 次郎", "000200")]
        self.assertEqual(select_visit(visits, "123456").name, "架空 太郎")
        self.assertEqual(select_visit(visits, "架空次郎").number, "000200")
        self.assertIsNone(select_visit(visits, "000999"))

    def test_same_name_twice_is_refused(self):
        with self.assertRaises(ValueError):
            select_visit([visit(number="123456"), visit(number="123457")], "架空 太郎")


class FlowTest(unittest.TestCase):
    def run_main(self, browser, argv):
        with mock.patch.object(prescription_fax, "load_env"), \
                mock.patch.object(prescription_fax, "required_env", return_value="me"), \
                mock.patch.object(prescription_fax, "datetime") as clock, \
                mock.patch.object(prescription_fax, "fetch_appointments", return_value=([APPOINTMENT], {"p1": "123456"})), \
                mock.patch.object(prescription_fax, "movacal_browser", return_value=browser), \
                mock.patch("builtins.print"):
            clock.now.return_value = datetime(2026, 12, 25, 12, 0, tzinfo=JST)
            return main(argv)

    def test_without_send_stops_before_sending(self):
        browser = FakeBrowser()
        self.assertEqual(self.run_main(browser, ["--patient", "123456"]), 0)
        self.assertNotIn("prescription_fax_send", browser.calls)

    def test_send_goes_without_asking(self):
        browser = FakeBrowser()
        with mock.patch("builtins.input", side_effect=AssertionError("asked")):
            self.assertEqual(self.run_main(browser, ["--patient", "123456", "--send"]), 0)
        self.assertEqual(browser.calls.count("prescription_fax_send"), 1)

    def test_patient_not_visited_today(self):
        browser = FakeBrowser()
        self.assertEqual(self.run_main(browser, ["--patient", "000999", "--send"]), 1)
        self.assertEqual(browser.calls, [])

    def test_problem_before_the_dialog_does_not_ask(self):
        browser = FakeBrowser(prepared={"status": "no_previous"})
        self.assertEqual(self.run_main(browser, ["--patient", "123456", "--send"]), 1)
        self.assertNotIn("prescription_fax_send", browser.calls)

    def test_resend_passes_the_history_count(self):
        prepared = dict(READY, sent_before=[{"at": "2026-12-25 13:40", "to": "架空薬局"}])
        browser = FakeBrowser(prepared=prepared)
        self.assertEqual(self.run_main(browser, ["--patient", "123456", "--resend", "--send"]), 0)
        self.assertEqual((browser.send_data["resend"], browser.send_data["sent_count"]), (True, 1))

    def test_plain_send_is_not_a_resend(self):
        browser = FakeBrowser()
        self.run_main(browser, ["--patient", "123456", "--send"])
        self.assertNotIn("resend", browser.send_data)

    def test_resend_without_send_does_not_send(self):
        prepared = dict(READY, sent_before=[{"at": "2026-12-25 13:40", "to": "架空薬局"}])
        browser = FakeBrowser(prepared=prepared)
        self.assertEqual(self.run_main(browser, ["--patient", "123456", "--resend"]), 0)
        self.assertNotIn("prescription_fax_send", browser.calls)

    def test_unverified_send_is_a_failure(self):
        browser = FakeBrowser(sent={"status": "send_unverified"})
        self.assertEqual(self.run_main(browser, ["--patient", "123456", "--send"]), 1)


class PartsTest(unittest.TestCase):
    def test_prepare_retries_a_busy_session(self):
        browser = FakeBrowser(prepared=SessionBusy("busy"))
        waits = []
        self.assertEqual(prepare(browser, PATIENT, DAY, sleep=waits.append)["status"], "session_busy")
        self.assertEqual(browser.calls.count("prescription_fax_prepare"), 3)
        self.assertEqual(len(waits), 2)

    def test_prepare_does_not_retry_other_failures(self):
        browser = FakeBrowser(prepared=BrowserUnavailable("failed"))
        waits = []
        self.assertEqual(prepare(browser, PATIENT, DAY, sleep=waits.append)["status"], "browser_error")
        self.assertEqual((browser.calls.count("prescription_fax_prepare"), waits), (1, []))

    def test_send_messages(self):
        self.assertEqual(send(FakeBrowser(), PATIENT, DAY, READY)[1], True)
        message, ok = send(FakeBrowser(sent={"status": "state_changed"}), PATIENT, DAY, READY)
        self.assertFalse(ok)
        self.assertIn("送っていません", message)

    def test_pharmacy_problem_names_the_pharmacy(self):
        text = prescription_fax.problem_text({"status": "pharmacy_unverified", "pharmacy": "架空薬局"})
        self.assertIn("架空薬局", text)


if __name__ == "__main__":
    unittest.main()
