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


class DeniedTest(unittest.TestCase):
    """許可がなくて断られた操作を、Ray が「確認です。」の形で聞き直す（2026-12-08）"""

    def test_denials_are_read_from_result(self):
        lines = [json.dumps({"type": "result", "subtype": "success", "result": "送れませんでした。",
                             "permission_denials": [{"tool_name": "Bash", "tool_input": {"command": "git -C /x push"}}]})]
        res = brain.parse_stream(lines, lambda t: None)
        self.assertEqual(len(res.denied), 1)

    def test_question_is_a_confirm(self):
        q = brain.describe_denied([{"tool_name": "Bash", "tool_input": {"command": "git -C /x push"}},
                                   {"tool_name": "Bash", "tool_input": {"command": "launchctl kickstart -k gui/501/a"}}])
        self.assertEqual(q, "確認です。変更をギットハブに送るとレイを再起動することをします。よいですか？")
        self.assertTrue(brain.is_confirm("送れませんでした。\n" + q))

    def test_which_denials_need_an_ok(self):
        long = "吉村家は家系ラーメンの元祖とされるお店で、豚骨に醤油だれを合わせたスープが特徴です。"
        bash = lambda c: [{"tool_name": "Bash", "tool_input": {"command": c}}]  # noqa: E731
        self.assertEqual(brain.needs_ok(bash("curl x"), long), [])
        self.assertEqual(len(brain.needs_ok(bash("curl x"), "")), 1)
        self.assertEqual(len(brain.needs_ok(bash("curl x"), long + "ただし、一覧はコマンドの許可がなくて読めていません。")), 1)
        for c in ("git push", "rm a.txt", "git commit -m x", "launchctl kickstart x"):
            self.assertEqual(len(brain.needs_ok(bash(c), long)), 1, c)
        self.assertEqual(len(brain.needs_ok([{"tool_name": "Write", "tool_input": {}}], long)), 1)

    def test_confirm_survives_candidate_line(self):
        # 声の整形で「候補：」が「候補、」になっても、確認の問いかけとして読む
        self.assertTrue(brain.is_confirm("確認です。送ることをします。よいですか？\n候補：はい｜やめておく"))
        self.assertTrue(brain.is_confirm("確認です。送ることをします。よいですか？候補、はい｜やめておく"))
        self.assertFalse(brain.is_confirm("送りました。候補：はい｜いいえ"))

    def test_no_denials(self):
        res = brain.parse_stream([json.dumps({"type": "result", "subtype": "success", "result": "はい。"})], lambda t: None)
        self.assertEqual(res.denied, [])


if __name__ == "__main__":
    unittest.main()
