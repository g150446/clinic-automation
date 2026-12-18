"""visit_karte_prepare のテスト。caravan・モバカルには接続しない（架空のデータだけ使う）。"""

from datetime import date
import unittest

from visit_karte_prepare import (assign_next_dates, month_start, prepare_one, regular_visits, select_targets,
                                 split_findings)

DAY = date(2026, 12, 17)
PATIENT = {"id": "22", "name": "架空 花子", "birth_date": "1940-03-11", "patient_number": "123456"}
FINDINGS = """【予定・事務】
★次回訪問日時 12/17
★処方日数 28日
【医学的な注意事項】
★NSAIDs は避ける

【プロブレム別のこれまでの経過】
85歳女性・居宅
#1 高血圧
・11/19 140/80
【本日の診察 2026/11/19 定期訪問（架空医師）】
S) 変わりなし
"""


def appointment(**fields):
    base = {"date": "2026-12-17", "startTime": "10:00", "endTime": "10:30", "staffIds": ["me"], "patientId": "p1",
            "patientName": "架空 花子", "mark": ""}
    return dict(base, **fields)


class FakeBrowser:
    def __init__(self, source, create="verified"):
        self.source, self.create, self.calls = source, create, []

    def run(self, action, **data):
        self.calls.append((action, data))
        if action == "search":
            return {"status": "ok", "candidates": [PATIENT]}
        if action == "regular_source":
            return self.source
        return {"status": self.create}


class SelectionTest(unittest.TestCase):
    def test_keeps_regular_visits_of_the_staff_only(self):
        targets = regular_visits([
            appointment(patientId="p1", startTime="11:00"),
            appointment(patientId="p2", patientName="往診 太郎", mark="往"),
            appointment(patientId="p3", patientName="看護 次郎", staffIds=["nurse", "me"]),
            appointment(patientId=None, patientName=None, title="初診の人"),
            appointment(patientId="p4", patientName="明日 三郎", date="2026-12-18"),
            appointment(patientId="p5", patientName="初診 四郎", mark="初", startTime="09:00"),
        ], "me", DAY)
        self.assertEqual([t.patient_id for t in targets], ["p5", "p1"])

    def test_next_date_is_the_first_visit_of_next_month(self):
        [target] = regular_visits([appointment()], "me", DAY)
        assign_next_dates([target], [appointment(), appointment(date="2027-01-28"),
                                     appointment(date="2027-01-14"), appointment(date="2027-02-04")], DAY)
        self.assertEqual((target.next_month, target.next_date), (["2027-01-14", "2027-01-28"], "2027-01-14"))
        self.assertEqual(target.notes, [])

    def test_next_time_is_the_earliest_start_on_the_next_date(self):
        [target] = regular_visits([appointment()], "me", DAY)
        assign_next_dates([target], [appointment(), appointment(date="2027-01-14", startTime="14:30"),
                                     appointment(date="2027-01-14", startTime="09:30"),
                                     appointment(patientId="p2", date="2027-01-14", startTime="08:00")], DAY)
        self.assertEqual((target.next_date, target.next_time), ("2027-01-14", "09:30"))

    def test_next_time_is_empty_when_caravan_has_none(self):
        [target] = regular_visits([appointment()], "me", DAY)
        assign_next_dates([target], [appointment(), appointment(date="2027-01-14", startTime="")], DAY)
        self.assertEqual((target.next_date, target.next_time), ("2027-01-14", ""))

    def test_leaves_next_date_empty_when_another_visit_is_left_this_month(self):
        [target] = regular_visits([appointment()], "me", DAY)
        assign_next_dates([target], [appointment(date="2026-12-24"), appointment(date="2027-01-14")], DAY)
        self.assertIsNone(target.next_date)
        self.assertIn("今月中にも予定があります", target.notes[0])

    def test_leaves_next_date_empty_without_next_month_visits(self):
        [target] = regular_visits([appointment()], "me", DAY)
        assign_next_dates([target], [appointment()], DAY)
        self.assertIsNone(target.next_date)
        self.assertIn("1月の予定がありません", target.notes[0])

    def test_month_start_crosses_the_year(self):
        self.assertEqual((month_start(DAY, 1), month_start(DAY, 2)), (date(2027, 1, 1), date(2027, 2, 1)))


class FindingsTest(unittest.TestCase):
    def test_splits_cautions_and_problems_without_todays_note(self):
        cautions, problems = split_findings(FINDINGS)
        self.assertTrue(cautions.startswith("【予定・事務】") and cautions.endswith("★NSAIDs は避ける"))
        self.assertTrue(problems.startswith("【プロブレム別のこれまでの経過】") and problems.endswith("・11/19 140/80"))
        self.assertNotIn("S)", cautions + problems)

    def test_missing_sections_are_empty(self):
        self.assertEqual(split_findings("S) 変わりなし\nA/P) 継続"), ("", ""))


class PrepareTest(unittest.TestCase):
    def setUp(self):
        [self.target] = regular_visits([appointment()], "me", DAY)
        self.target.next_date, self.target.next_time = "2027-01-14", "10:30"
        self.source = {"status": "ok", "today_regular": False,
                       "previous": {"date": "2026-11-19", "kind": "定期訪問", "findings": FINDINGS}}

    def test_dry_run_does_not_write(self):
        browser = FakeBrowser(self.source)
        message, body = prepare_one(browser, self.target, DAY, apply=False)
        self.assertTrue(message.endswith("作成予定"))
        self.assertIn("#1 高血圧", body)
        self.assertNotIn("regular_create", [action for action, _ in browser.calls])

    def test_apply_sends_next_date_and_body(self):
        browser = FakeBrowser(self.source)
        message, _ = prepare_one(browser, self.target, DAY, apply=True)
        self.assertTrue(message.endswith("「中断」で保存しました"))
        self.assertIn("診療時刻 10:00〜10:30", message)
        action, data = browser.calls[-1]
        self.assertEqual((action, data["date"], data["next_date"], data["next_time"]),
                         ("regular_create", "2026-12-17", "2027-01-14", "10:30"))
        self.assertEqual((data["start_time"], data["end_time"]), ("10:00", "10:30"))
        self.assertEqual(data["save_as"], "held")
        self.assertTrue(data["body"].startswith("【予定・事務】"))

    def test_visit_times_are_left_empty_when_caravan_cannot_give_them(self):
        for start, end in [("10:00", ""), ("10:30:00", "10:00"), ("", "")]:
            self.target.start, self.target.end = start, end
            browser = FakeBrowser(self.source)
            message, _ = prepare_one(browser, self.target, DAY, apply=True)
            self.assertIn("時刻はモバカルの既定のまま", message)
            self.assertEqual((browser.calls[-1][1]["start_time"], browser.calls[-1][1]["end_time"]), ("", ""))

    def test_visit_times_drop_seconds(self):
        self.target.start, self.target.end = "09:30:00", "10:05:00"
        browser = FakeBrowser(self.source)
        prepare_one(browser, self.target, DAY, apply=True)
        self.assertEqual((browser.calls[-1][1]["start_time"], browser.calls[-1][1]["end_time"]), ("09:30", "10:05"))

    def test_skips_when_todays_chart_exists(self):
        browser = FakeBrowser(dict(self.source, today_regular=True))
        message, _ = prepare_one(browser, self.target, DAY, apply=True)
        self.assertIn("すでにあります", message)
        self.assertNotIn("regular_create", [action for action, _ in browser.calls])

    def test_unclear_save_is_reported(self):
        message, _ = prepare_one(FakeBrowser(self.source, create="save_unverified"), self.target, DAY, apply=True)
        self.assertIn("二重に作らない", message)


class PatientNumberTest(unittest.TestCase):
    SOURCE = {"status": "ok", "today_regular": False,
              "previous": {"date": "2026-11-19", "kind": "定期訪問", "findings": FINDINGS}}

    def target(self, number):
        [target] = regular_visits([appointment()], "me", DAY, {"p1": number} if number else None)
        return target

    def test_searches_by_caravan_patient_number(self):
        browser = FakeBrowser(self.SOURCE)
        message, _ = prepare_one(browser, self.target("123456"), DAY, apply=True)
        self.assertEqual(browser.calls[0], ("search", {"name": "123456"}))
        self.assertEqual(browser.calls[-1][1]["patient"], PATIENT)
        self.assertTrue(message.startswith("前回"))

    def test_a_differently_written_name_is_noted_but_used(self):
        browser = FakeBrowser(self.SOURCE)
        browser.run = lambda action, _run=browser.run, **data: (
            {"status": "ok", "candidates": [dict(PATIENT, name="架空 花孑")]} if action == "search"
            else _run(action, **data))
        message, _ = prepare_one(browser, self.target("123456"), DAY, apply=True)
        self.assertIn("氏名の表記が違います", message)
        self.assertTrue(message.endswith("「中断」で保存しました"))

    def test_an_unknown_number_is_not_matched_by_name(self):
        browser = FakeBrowser(self.SOURCE)
        message, _ = prepare_one(browser, self.target("654321"), DAY, apply=True)
        self.assertIn("患者番号 654321 の患者が見つかりません", message)
        self.assertNotIn("regular_create", [action for action, _ in browser.calls])

    def test_falls_back_to_the_name_without_a_number(self):
        browser = FakeBrowser(self.SOURCE)
        message, _ = prepare_one(browser, self.target(""), DAY, apply=True)
        self.assertEqual(browser.calls[0], ("search", {"name": "架空 花子"}))
        self.assertIn("氏名で照合", message)


class SelectTest(unittest.TestCase):
    def targets(self):
        appointments = [appointment(), appointment(patientId="p2", patientName="架空 太郎", startTime="11:00")]
        return regular_visits(appointments, "me", DAY, {"p1": "123456"})

    def test_selects_by_patient_number(self):
        selected, missing = select_targets(self.targets(), ["123456"])
        self.assertEqual([target.patient_id for target in selected], ["p1"])
        self.assertEqual(missing, [])

    def test_selects_by_name_ignoring_spaces_and_width(self):
        selected, missing = select_targets(self.targets(), ["架空　太郎"])
        self.assertEqual([target.patient_id for target in selected], ["p2"])
        self.assertEqual(missing, [])

    def test_reports_keys_matching_nobody(self):
        selected, missing = select_targets(self.targets(), ["123456", "999999"])
        self.assertEqual([target.patient_id for target in selected], ["p1"])
        self.assertEqual(missing, ["999999"])


if __name__ == "__main__":
    unittest.main()
