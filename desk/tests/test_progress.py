import json
import unittest

from ray import brain, progress, talklog


class ProgressTest(unittest.TestCase):
    # 進み具合：Ray が今なにをしているかを、画面に1行ずつ出す（2026-12-06）

    def tearDown(self):
        progress.set_sink(None)

    def test_tool_lines(self):
        self.assertEqual(progress.tool("Read", {"file_path": "/a/b/デイリー.md"}), "読んでいます：b／デイリー.md")
        self.assertEqual(progress.tool("Edit", {"file_path": "x/index.html"}), "書きかえています：index.html")
        self.assertIn("「天気」", progress.tool("WebSearch", {"query": "天気"}))
        self.assertEqual(progress.tool("WebFetch", {"url": "https://example.com/a?b"}), "ページを読んでいます：example.com")
        todo = progress.tool("TodoWrite", {"todos": [{"content": "a", "status": "completed"},
                                                     {"content": "b", "activeForm": "bを直しています", "status": "in_progress"}]})
        self.assertEqual(todo, "手順 1/2：bを直しています")
        self.assertEqual(progress.tool("Mystery", None), "Mystery を使っています")

    def test_no_sink_is_quiet_and_errors_are_swallowed(self):
        progress.step("だれも聞いていない")
        progress.set_sink(lambda t: 1 / 0)
        progress.step("落ちても続く")

    def test_claude_tool_use_becomes_a_step(self):
        got = []
        progress.set_sink(got.append)
        lines = [json.dumps({"type": "assistant", "message": {"content": [
                     {"type": "tool_use", "name": "Read", "input": {"file_path": "/x/Inbox.md"}}]}}),
                 json.dumps({"type": "result", "subtype": "success", "result": "はい。"})]
        brain.parse_stream(lines, lambda t: None)
        self.assertEqual(got, ["読んでいます：x／Inbox.md"])

    def test_answer_line_carries_steps(self):
        st = [{"text": "Claude に頼みました", "sec": 0}, {"text": "まとめました", "sec": 3.2}]
        item = talklog.parse("💬 " + json.dumps({"text": "はい。", "steps": st}, ensure_ascii=False))
        self.assertEqual(item["steps"], st)


if __name__ == "__main__":
    unittest.main()
