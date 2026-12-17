"""visit_karte_check のテスト。caravan・モバカル・Slack には接続しない。"""

from datetime import date, datetime, timedelta
import unittest
from unittest import mock

from caravan_client import CaravanError
from fax_movacal import BrowserUnavailable
from fax_watcher import JST
import visit_karte_check
from visit_karte_check import (Visit, check_visit, check_with_retry, fetch_with_retry, run, session_problem,
                               todays_visits)

DAY = date(2026, 12, 11)
PATIENT = {"id": "22", "name": "架空 花子", "birth_date": "1940-03-11", "patient_number": "123456"}


def appointment(**fields):
    base = {"date": "2026-12-11", "startTime": "10:00", "endTime": "10:30", "staffIds": ["me", "nurse"],
            "patientId": "p1", "patientName": "架空 花子", "facilityName": None}
    return dict(base, **fields)


class FakeBrowser:
    def __init__(self, visit, candidates=(PATIENT,), search="ok"):
        self.visit, self.candidates, self.search = visit, list(candidates), search
        self.calls = []

    def run(self, action, **data):
        self.calls.append((action, data))
        if action == "search":
            return {"status": self.search, "candidates": self.candidates}
        if isinstance(self.visit, Exception):
            raise self.visit
        return self.visit


VISIT = Visit("架空 花子", datetime(2026, 12, 11, 10, 0, tzinfo=JST), "10:30", "")


class SelectionTests(unittest.TestCase):
    def test_only_my_patient_visits_today_in_check_order(self):
        visits = todays_visits([
            appointment(startTime="14:00", patientName="架空 次郎"),
            appointment(),
            appointment(staffIds=["nurse", "me"]),
            appointment(patientId=None, patientName=None, title="会議"),
            appointment(date="2026-12-12"),
        ], "me", DAY)
        self.assertEqual([v.name for v in visits], ["架空 花子", "架空 次郎"])
        self.assertEqual(visits[0].check_at, datetime(2026, 12, 11, 10, 30, tzinfo=JST))


SENT = {"status": "ok", "documents": [{"state": "作成済", "faxed": ["2026-12-11 10:40"]}]}
NO_PRESCRIPTION = {"status": "ok", "documents": []}


def visit_result(billing=3, outside=2, prescriptions=SENT, status="ok"):
    result = {"status": status, "prescriptions": prescriptions}
    if status == "ok":
        result["charts"] = [{"kind": "定期訪問", "billing": billing, "outside": outside}]
    return result


class CheckTests(unittest.TestCase):
    def test_chart_with_billing_and_sent_prescription_is_fine(self):
        browser = FakeBrowser(visit_result())
        self.assertIsNone(check_visit(browser, VISIT))
        self.assertEqual(browser.calls[1], ("visit", {"patient": PATIENT, "date": "2026-12-11"}))

    def test_prescription_marked_fax_sent_or_not_needed_is_fine(self):
        marked = {"status": "ok", "documents": [{"state": "FAX済", "faxed": []}]}
        for result in (visit_result(prescriptions=marked), visit_result(outside=0, prescriptions=NO_PRESCRIPTION)):
            with self.subTest(result=result):
                self.assertIsNone(check_visit(FakeBrowser(result), VISIT))

    def test_prescription_problems(self):
        unsent = {"status": "ok", "documents": [{"state": "作成済", "faxed": []}, SENT["documents"][0]]}
        cases = [
            (visit_result(prescriptions=unsent), "当日の処方せんが FAX されていません（2件中1件）"),
            (visit_result(prescriptions=NO_PRESCRIPTION), "院外処方がありますが、当日の処方せんがありません"),
            (visit_result(prescriptions={"status": "documents_unverified"}), "処方せんを確認できませんでした（documents_unverified）"),
        ]
        for result, expected in cases:
            with self.subTest(expected=expected):
                self.assertEqual(check_visit(FakeBrowser(result), VISIT), expected)

    def test_chart_and_prescription_problems_together(self):
        unsent = {"status": "ok", "documents": [{"state": "作成中", "faxed": []}]}
        self.assertEqual(check_visit(FakeBrowser(visit_result(status="absent", prescriptions=unsent)), VISIT),
                         "当日のカルテがありません\n当日の処方せんが FAX されていません（1件）")

    def test_problems(self):
        cases = [
            (FakeBrowser(visit_result(status="absent")), "カルテがありません"),
            (FakeBrowser(visit_result(billing=0)), "行為欄"),
            (FakeBrowser(visit_result(status="chart_unverified")), "確認できませんでした"),
            (FakeBrowser(None, candidates=[PATIENT, dict(PATIENT, id="33", patient_number="654321")]), "1人に絞れません"),
            (FakeBrowser(None, candidates=[]), "1人に絞れません"),
            (FakeBrowser(None, search="login_required"), "ログイン"),
            (FakeBrowser({"status": "login_required"}), "ログイン"),
        ]
        for browser, expected in cases:
            with self.subTest(expected=expected):
                self.assertIn(expected, check_visit(browser, VISIT))

    def test_busy_session_is_retried(self):
        waits = []
        browser = FakeBrowser(BrowserUnavailable("busy"))
        self.assertIn("接続できず", check_with_retry(browser, VISIT, sleep=waits.append))
        self.assertEqual(len(waits), 2)


class ScheduleTests(unittest.TestCase):
    def test_waits_until_thirty_minutes_after_start_and_notifies_problems_only(self):
        clock = [datetime(2026, 12, 11, 8, 0, tzinfo=JST)]
        later = Visit("架空 次郎", datetime(2026, 12, 11, 11, 0, tzinfo=JST), "11:30", "架空ホーム")
        checked, posted = [], []

        def check(visit):
            checked.append((visit.name, clock[0]))
            return None if visit is VISIT else "当日のカルテがありません"

        def sleep(seconds):
            clock[0] += timedelta(seconds=seconds)

        run([VISIT, later], check, posted.append, now=lambda: clock[0], sleep=sleep)
        self.assertEqual(checked, [("架空 花子", datetime(2026, 12, 11, 10, 30, tzinfo=JST)),
                                   ("架空 次郎", datetime(2026, 12, 11, 11, 30, tzinfo=JST))])
        self.assertEqual(posted, ["*訪問カルテ確認* 11:00–11:30 架空 次郎さん・架空ホーム\n当日のカルテがありません"])

    def test_slack_failure_does_not_stop_later_checks(self):
        checked = []

        def notify(text):
            raise ValueError("Slack との通信に失敗しました。")

        run([VISIT, VISIT], lambda visit: checked.append(visit) or "x", notify,
            now=lambda: datetime(2026, 12, 11, 23, 0, tzinfo=JST), sleep=None)
        self.assertEqual(len(checked), 2)


class StartupTests(unittest.TestCase):
    ENV = {"CARAVAN_STAFF_ID": "me", "SLACK_BOT_TOKEN": "token", "SLACK_CHANNEL_ID": "C1",
           "VISIT_CHECK_SLACK_CHANNEL_ID": "", "FAX_MOVACAL_CLINIC": "架空医院",
           "FAX_MOVACAL_URL": "https://s2.movacal.net/25.6/"}

    def test_fetch_is_retried_until_it_succeeds(self):
        waits = []
        fetch = mock.Mock(side_effect=[CaravanError("x"), CaravanError("x"), ["予定"]])
        self.assertEqual(fetch_with_retry(fetch, sleep=waits.append), ["予定"])
        self.assertEqual(waits, [60, 60])

    def start(self, argv, **fetch):
        with mock.patch.dict("os.environ", self.ENV), \
                mock.patch("sys.argv", ["visit_karte_check.py", *argv]), \
                mock.patch.object(visit_karte_check, "load_env"), \
                mock.patch.object(visit_karte_check, "fetch_appointments", **fetch) as fetched, \
                mock.patch.object(visit_karte_check, "EhrBrowser",
                                  return_value=mock.Mock(run=lambda action, **_: {"status": "login_required"})), \
                mock.patch.object(visit_karte_check, "FETCH_WAIT", 0), \
                mock.patch.object(visit_karte_check, "slack_post") as post:
            try:
                code = visit_karte_check.main()
            except SystemExit as exc:
                code = exc.code
        return code, fetched.call_count, [call.args[2] for call in post.call_args_list]

    def test_fetch_failure_is_notified_after_all_attempts(self):
        code, attempts, posts = self.start([], side_effect=CaravanError("x"))
        self.assertEqual((code, attempts, len(posts)), (1, 5, 1))
        self.assertIn("予定を取得できなかった", posts[0])

    def test_dry_run_neither_retries_nor_posts(self):
        code, attempts, posts = self.start(["--dry-run"], side_effect=CaravanError("x"))
        self.assertIn("取得できませんでした", code)
        self.assertEqual((attempts, posts), (1, []))

    def test_expired_login_is_notified_at_start_and_checks_continue(self):
        today = datetime.now(JST).date().isoformat()
        code, _, posts = self.start(["--now"], return_value=([appointment(date=today)], {}))
        self.assertEqual((code, len(posts)), (0, 2))
        self.assertIn("ログインが切れています", posts[0])
        self.assertIn("架空 花子", posts[1])

    def test_session_problem(self):
        ready, broken = mock.Mock(), mock.Mock()
        ready.run.return_value = {"status": "ok"}
        broken.run.side_effect = BrowserUnavailable("x")
        self.assertIsNone(session_problem(ready))
        self.assertIn("接続できません", session_problem(broken))


class PatientNumberTests(unittest.TestCase):
    def test_checks_the_patient_with_the_caravan_number(self):
        browser = FakeBrowser(visit_result())
        visit = Visit("架空 花子", datetime(2026, 12, 11, 10, 0, tzinfo=JST), "10:30", "", "123456")
        self.assertIsNone(check_visit(browser, visit))
        self.assertEqual(browser.calls[0], ("search", {"name": "123456"}))

    def test_reports_a_number_missing_in_movacal(self):
        visit = Visit("架空 花子", datetime(2026, 12, 11, 10, 0, tzinfo=JST), "10:30", "", "654321")
        self.assertIn("患者番号 654321", check_visit(FakeBrowser(visit_result()), visit))


if __name__ == "__main__":
    unittest.main()
