"""transcribe_fax のテスト。OpenRouter には接続せず、transcribe を差し替える。"""

from datetime import date
import io
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from unittest.mock import patch

import transcribe_fax


class TranscribeFaxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mail = Path(self.tmp.name) / "mail"
        self.old = self.make_pdf("2026-12-01", "old.pdf")
        self.new = self.make_pdf("2026-12-10", "new.pdf")
        self.done = self.make_pdf("2026-12-10", "done.pdf")
        self.done.with_suffix(".md").write_text("既存", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def make_pdf(self, day, name):
        path = self.mail / day / "pdf" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"%PDF-1.4")
        return path

    def run_main(self, *argv, transcribe=None):
        transcribe = transcribe or (lambda pdf, model, key, prompt: "```markdown\n## ページ 1\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n```")
        out = io.StringIO()
        with patch.object(transcribe_fax, "transcribe", side_effect=transcribe) as mock, \
             patch.dict("os.environ", {"OPENROUTER_API_KEY": "test"}), \
             redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = transcribe_fax.main(["--dir", str(self.mail), *argv])
        return code, mock, out.getvalue()

    def test_converts_only_pdfs_without_markdown(self):
        code, mock, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertEqual(sorted(c.args[0] for c in mock.call_args_list), sorted([self.old, self.new]))
        self.assertEqual(mock.call_args.kwargs["prompt"], transcribe_fax.FAX_PROMPT)
        self.assertEqual(self.done.with_suffix(".md").read_text(encoding="utf-8"), "既存")
        self.assertEqual(
            self.new.with_suffix(".md").read_text(encoding="utf-8"),
            "# FAX 2026-12-10 受信\n\n- 元ファイル: new.pdf\n\n## ページ 1\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n",
        )

    def test_days_filters_by_folder_date(self):
        with patch.object(transcribe_fax, "datetime") as fake:
            fake.now.return_value.date.return_value = date(2026, 12, 11)
            code, mock, _ = self.run_main("--days", "7")
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0] for c in mock.call_args_list], [self.new])

    def test_failure_continues_and_returns_1(self):
        def flaky(pdf, model, key, prompt):
            if pdf == self.old:
                raise ValueError("OpenRouterとの通信に失敗しました。")
            return "## ページ 1\n本文"
        code, mock, _ = self.run_main(transcribe=flaky)
        self.assertEqual(code, 1)
        self.assertEqual(mock.call_count, 2)
        self.assertFalse(self.old.with_suffix(".md").exists())
        self.assertTrue(self.new.with_suffix(".md").exists())

    def test_dry_run_writes_nothing(self):
        code, mock, out = self.run_main("--dry-run")
        self.assertEqual(code, 0)
        mock.assert_not_called()
        self.assertIn("変換対象 2 件", out)
        self.assertFalse(self.new.with_suffix(".md").exists())


if __name__ == "__main__":
    unittest.main()
