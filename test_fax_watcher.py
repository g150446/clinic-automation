"""fax_watcher の起点（--from-now / --since）のテスト。IMAP には接続しない。"""

from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import fax_watcher
from fax_watcher import JST, parse_since, poll, start_uid

# UID 10–13: 受信日時（日本時間）
RECEIVED = {10: "24-Dec-2026 09:00:00 +0900", 11: "24-Dec-2026 18:00:00 +0900",
            12: "25-Dec-2026 08:30:00 +0900", 13: "25-Dec-2026 12:00:00 +0900"}


class FakeIMAP:
    def __init__(self, uidvalidity=b"7"):
        self.uidvalidity = uidvalidity
        self.searches = []
        self.fetched = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def login(self, *args):
        return "OK", [b""]

    def select(self, *args, **kwargs):
        return "OK", [b"4"]

    def response(self, name):
        return name, [self.uidvalidity]

    def uid(self, command, *args):
        if command == "SEARCH":
            self.searches.append(args)
            if args[1] == "ALL":
                return "OK", [b"10 11 12 13"]
            if args[1] == "SINCE":
                assert args[2] == "23-Dec-2026" or args[2] == "24-Dec-2026", args[2]
                return "OK", [b"10 11 12 13"]
            return "OK", [b""]  # UID n:* — nothing new in these tests
        if command == "FETCH":
            self.fetched.append(args)
            uids = [int(u) for u in args[0].split(",")]
            return "OK", [f'{u} (UID {u} INTERNALDATE "{RECEIVED[u]}")'.encode() for u in uids]
        raise AssertionError(command)


class StartTest(unittest.TestCase):
    def test_now_is_the_newest_uid(self):
        self.assertEqual(start_uid(FakeIMAP(), "now"), 13)

    def test_since_starts_before_the_first_mail_received_at_or_after_it(self):
        self.assertEqual(start_uid(FakeIMAP(), datetime(2026, 12, 24, 18, 0, tzinfo=JST)), 10)
        self.assertEqual(start_uid(FakeIMAP(), datetime(2026, 12, 25, tzinfo=JST)), 11)

    def test_since_after_everything_is_now(self):
        self.assertEqual(start_uid(FakeIMAP(), datetime(2026, 12, 25, 13, 0, tzinfo=JST)), 13)

    def test_since_values(self):
        self.assertEqual(parse_since("2026-12-24"), datetime(2026, 12, 24, tzinfo=JST))
        self.assertEqual(parse_since("2026-12-24T18:30"), datetime(2026, 12, 24, 18, 30, tzinfo=JST))
        with self.assertRaises(ValueError):
            parse_since("12/24")


class PollStartTest(unittest.TestCase):
    def run_poll(self, state, start):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            if state is not None:
                fax_watcher.write_state(output / "state.json", state)
            args = SimpleNamespace(output=output, credentials=output / "info.txt", start=start)
            with patch.object(fax_watcher, "read_credentials", return_value=("a", "b")), \
                    patch.object(fax_watcher.imaplib, "IMAP4_SSL", return_value=FakeIMAP()), \
                    patch.object(fax_watcher, "log"):
                poll(args, {})
            return fax_watcher.load_state(output / "state.json"), args

    def test_from_now_moves_an_old_position_and_keeps_posted_records(self):
        old = {"uidvalidity": "7", "last_uid": 3, "failures": {}, "slack_posted_parts": {"7-3": [1]}}
        state, args = self.run_poll(old, "now")
        self.assertEqual(state["last_uid"], 13)
        self.assertEqual(state["slack_posted_parts"], {"7-3": [1]})
        self.assertIsNone(args.start)

    def test_since_moves_back(self):
        old = {"uidvalidity": "7", "last_uid": 13, "failures": {}}
        state, _ = self.run_poll(old, datetime(2026, 12, 25, tzinfo=JST))
        self.assertEqual(state["last_uid"], 11)

    def test_without_a_start_option_it_resumes(self):
        old = {"uidvalidity": "7", "last_uid": 3, "failures": {}}
        state, _ = self.run_poll(old, None)
        self.assertEqual(state["last_uid"], 3)

    def test_first_run_starts_now(self):
        state, _ = self.run_poll(None, None)
        self.assertEqual(state["last_uid"], 13)


if __name__ == "__main__":
    unittest.main()
