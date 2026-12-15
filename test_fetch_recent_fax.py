"""fetch_recent_fax のテスト。IMAP には接続せず、偽のクライアントを使う。"""

from datetime import date
from email.message import EmailMessage
from pathlib import Path
import tempfile
import unittest

from fetch_recent_fax import fetch_recent

MAILBOX = b"1794377617"


def fax_message(name):
    message = EmailMessage()
    message["Subject"] = "FAX"
    message.set_content("FAX受信")
    message.add_attachment(b"%PDF-1.4 test", maintype="application", subtype="pdf", filename=name)
    return message.as_bytes()


def plain_message():
    message = EmailMessage()
    message["Subject"] = "お知らせ"
    message.set_content("本文のみ")
    return message.as_bytes()


class FakeClient:
    def __init__(self, mails):
        self.mails = mails  # uid -> (INTERNALDATE 文字列, 本文)
        self.body_fetches = []

    def select(self, mailbox, readonly=False):
        assert mailbox == "INBOX" and readonly
        return "OK", [b"3"]

    def response(self, name):
        return name, [MAILBOX]

    def uid(self, command, *args):
        if command == "SEARCH":
            return "OK", [b" ".join(self.mails)]
        uid, what = args
        internal_date, body = self.mails[uid]
        if what == "(INTERNALDATE)":
            return "OK", [b'1 (UID %s INTERNALDATE "%s")' % (uid, internal_date.encode())]
        assert what == "(BODY.PEEK[])"
        self.body_fetches.append(uid)
        return "OK", [(b"1 (UID %s BODY[] {10}" % uid, body), b")"]


class FetchRecentTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.output = self.root / "mail"
        fax_dir = self.root / "fax" / "2026-12-05"
        fax_dir.mkdir(parents=True)
        (fax_dir / "1794377617-44-3-old_001.pdf").write_bytes(b"x")
        self.client = FakeClient({
            b"40": ("03-Dec-2026 09:00:00 +0900", fax_message("too_old.pdf")),
            b"44": ("05-Dec-2026 08:30:55 +0900", fax_message("old_001.pdf")),
            # UTC 12/10 16:00 は日本時間 12/11
            b"55": ("10-Dec-2026 16:00:00 +0000", fax_message("new_001.pdf")),
            b"56": ("11-Dec-2026 09:00:00 +0900", plain_message()),
        })

    def tearDown(self):
        self.tmp.cleanup()

    def run_fetch(self, dry_run=False):
        return fetch_recent(self.client, date(2026, 12, 4), self.output,
                            [self.root / "fax", self.output], dry_run, log=lambda _: None)

    def test_saves_only_missing_faxes_in_range(self):
        result = self.run_fetch()
        expected = self.output / "2026-12-11" / "pdf" / "1794377617-55-3-new_001.pdf"
        self.assertEqual(result["saved"], [expected])
        self.assertEqual(expected.read_bytes(), b"%PDF-1.4 test")
        self.assertEqual((result["target"], result["existing"], result["no_pdf"]), (3, 1, 1))
        self.assertEqual(self.client.body_fetches, [b"55", b"56"])

    def test_second_run_saves_nothing(self):
        self.run_fetch()
        self.client.body_fetches.clear()
        result = self.run_fetch()
        self.assertEqual(result["saved"], [])
        self.assertEqual(self.client.body_fetches, [b"56"])

    def test_dry_run_writes_nothing(self):
        result = self.run_fetch(dry_run=True)
        self.assertEqual(len(result["missing"]), 2)
        self.assertEqual(self.client.body_fetches, [])
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
