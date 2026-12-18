"""Synthetic coverage for movacal_new_patients. No MobaCal session or Caravan server is used."""

import csv
from pathlib import Path
import stat
import tempfile
import unittest

from fax_movacal import BrowserUnavailable
from movacal_new_patients import (HEADER, Movacal, MovacalError, caravan_facilities, find_new_patients, scan, to_row,
                                  write_csv)

BASE = "https://s2.movacal.net/25.6/"


def listed(number, residence="居宅"):
    return {"id": str(int(number)), "patient_number": number, "name": f"架空 {number}", "residence": residence}


def profile(patient_id, kind="居宅", facility=""):
    return {"id": patient_id, "patient_number": f"{int(patient_id):06d}", "name": f"架空 {patient_id}",
            "birth_date": "1940-03-11", "kana": "カクウ ハナコ", "visit_kind": kind, "facility": facility,
            "address": "架空県架空市1-1"}


class FakeBrowser:
    def __init__(self, numbers, kinds=None, busy=0, status="ok"):
        self.numbers, self.kinds, self.busy, self.status = numbers, kinds or {}, busy, status
        self.calls = []

    def run(self, action, **data):
        self.calls.append((action, data))
        if self.busy:
            self.busy -= 1
            raise BrowserUnavailable("busy")
        if self.status != "ok":
            return {"status": self.status}
        if action == "recent_patients":
            return {"status": "ok", "patients": [listed(n, "外来" if self.kinds.get(n) == "外来" else "居宅")
                                                 for n in self.numbers[:data["limit"]]]}
        patient_id = data["patient"]["id"]
        return {"status": "ok", "patient": profile(patient_id, self.kinds.get(f"{int(patient_id):06d}", "居宅"))}


class ScanTests(unittest.TestCase):
    def test_collects_unknown_patients_until_enough_known_ones_in_a_row(self):
        recent = [listed("000050"), listed("000049", "外来"), listed("000048")] + \
                 [listed(f"{n:06d}") for n in range(47, 20, -1)]
        known = {f"{n:06d}" for n in range(48, 0, -1)} - {"000046"}
        found, skipped, stopped = scan(recent, known, profile, stop_after=3)
        self.assertEqual([p["patient_number"] for p in found], ["000050", "000046"])
        self.assertEqual((skipped, stopped), (1, True))

    def test_outpatients_neither_count_nor_reset_the_streak(self):
        recent = [listed("000010"), listed("000009", "外来 架空"), listed("000008"), listed("000007")]
        found, skipped, stopped = scan(recent, {"000010", "000008"}, profile, stop_after=2)
        self.assertEqual((found, skipped, stopped), ([], 1, True))

    def test_profile_kind_also_excludes_outpatients_unless_asked(self):
        recent = [listed("000003", "")]
        out = lambda pid: profile(pid, "外来")
        self.assertEqual(scan(recent, set(), out)[:2], ([], 1))
        self.assertEqual(len(scan(recent, set(), out, include_outpatient=True)[0]), 1)
        self.assertEqual(len(scan([listed("000003", "外来")], set(), out, include_outpatient=True)[0]), 1)


class FindTests(unittest.TestCase):
    def test_reads_more_of_the_list_only_when_needed_and_reuses_profiles(self):
        numbers = [f"{n:06d}" for n in range(250, 0, -1)]
        browser = FakeBrowser(numbers)
        known = {n for n in numbers if int(n) <= 130}
        found, skipped, stopped = find_new_patients(Movacal(browser), known)
        self.assertEqual(len(found), 120)
        self.assertTrue(stopped)
        self.assertEqual([c[1]["limit"] for c in browser.calls if c[0] == "recent_patients"], [100, 300])
        self.assertEqual(sum(c[0] == "patient_profile" for c in browser.calls), 120)

    def test_reaching_the_end_of_a_short_list_is_complete(self):
        found, _, stopped = find_new_patients(Movacal(FakeBrowser(["000002", "000001"])), {"000001"})
        self.assertEqual(([p["id"] for p in found], stopped), (["2"], True))

    def test_waits_for_a_busy_session_and_explains_a_missing_login(self):
        waits = []
        browser = FakeBrowser(["000001"], busy=2)
        Movacal(browser, sleep=waits.append).recent(100)
        self.assertEqual(len(waits), 2)
        with self.assertRaises(MovacalError):
            Movacal(FakeBrowser([], busy=3), sleep=lambda s: None).recent(100)
        with self.assertRaisesRegex(MovacalError, "ehr-browser mobacal login"):
            Movacal(FakeBrowser([], status="login_required")).recent(100)
        with self.assertRaisesRegex(MovacalError, "list_unverified"):
            Movacal(FakeBrowser([], status="list_unverified")).recent(100)


class CsvTests(unittest.TestCase):
    def test_rows_match_the_caravan_template_and_facilities_only_when_registered(self):
        facilities = caravan_facilities([{"facility": {"name": "架空ホーム　北"}}, {"facility": None}])
        row, check = to_row(profile("12", "施設", "架空ホーム 北"), BASE, facilities)
        self.assertEqual(row, ["000012", "架空 12", "カクウ ハナコ", "架空県架空市1-1", "架空ホーム　北",
                               BASE + "?pid=patient_detail&patient_id=12", ""])
        self.assertFalse(check)
        row, check = to_row(profile("13", "施設", "未登録の家"), BASE, facilities)
        self.assertEqual((row[4], check), ("", True))
        row, check = to_row(profile("14", "居宅"), BASE, facilities)
        self.assertEqual((row[4], check), ("", False))

    def test_csv_has_bom_quotes_crlf_and_owner_only_permissions(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "out" / "新規患者.csv"
            write_csv(path, [["000001", "架空 \"一\"", "", "", "", BASE, ""]])
            data = path.read_bytes()
            self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
            self.assertIn(b"\r\n", data)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with open(path, encoding="utf-8-sig", newline="") as f:
                rows = list(csv.reader(f))
            self.assertEqual(rows[0], HEADER)
            self.assertEqual(rows[1][1], "架空 \"一\"")
            self.assertTrue(data.decode("utf-8-sig").startswith('"患者番号","氏名"'))


if __name__ == "__main__":
    unittest.main()
