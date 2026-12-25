"""read_pdf_with_llm のテスト。Codex・agy は起動しない。"""

import unittest

from capture_llm import LLMUnavailable
from read_pdf_with_llm import summarize


class FakeLLM:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def extract(self, prompt, images, schema, timeout=None):
        self.calls.append((prompt, images, timeout))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class AskTest(unittest.TestCase):
    def test_summary_passes_text_as_data(self):
        llm = FakeLLM({"text": "・要点: 架空"})
        self.assertEqual(summarize("本文", llm, "要約して"), "・要点: 架空")
        prompt, images, _ = llm.calls[0]
        self.assertIn("--- ここから対象の文章 ---\n本文", prompt)
        self.assertEqual(images, [])

    def test_nested_json_answer_is_unwrapped(self):
        llm = FakeLLM({"text": '{"text": "## ページ 1\\n架空"}'})
        self.assertEqual(summarize("本文", llm, "要約して"), "## ページ 1\n架空")

    def test_other_json_text_is_kept(self):
        llm = FakeLLM({"text": '{"a": 1}'})
        self.assertEqual(summarize("本文", llm, "要約して"), '{"a": 1}')

    def test_empty_or_unavailable_is_a_value_error(self):
        for answer in ({"text": " "}, {}, LLMUnavailable("Codex: ログイン")):
            with self.assertRaises(ValueError):
                summarize("本文", FakeLLM(answer), "要約して")


if __name__ == "__main__":
    unittest.main()
