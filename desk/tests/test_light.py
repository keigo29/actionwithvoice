"""軽い Claude（道具なし）を標準にし、要るときだけ深い Claude に回す（2026-12-31）"""
import io
import json
import unittest
from unittest import mock

from ray import brain
from tests.test_freetier import FakeGeminiHttp, FakeHttp, cfg, hybrid

GENERAL = "東京と大阪、どっちが暮らしやすい？"


def stream(text, error=False):
    evs = [{"type": "result", "subtype": "error" if error else "success", "is_error": error, "result": text, "usage": {"input_tokens": 5}}]
    if not error:
        evs.insert(0, {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
    return "\n".join(json.dumps(e, ensure_ascii=False) for e in evs)


class CommandTest(unittest.TestCase):
    def ask(self, out):
        proc = mock.Mock(stdin=io.StringIO(), stdout=io.StringIO(out))
        got = []
        return brain.Brain(cfg(), popen=mock.Mock(return_value=proc)).ask_light("q", got.append), got

    def test_carries_no_tools_and_no_folder_rules(self):
        cmd = brain.build_light_command(cfg())
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        for x in ("--allowedTools", "--add-dir", "--resume", "--append-system-prompt"):
            self.assertNotIn(x, cmd)
        p = brain.light_prompt(cfg())
        self.assertIn(brain.SCREEN_PROMPT, p)
        self.assertNotIn("CLAUDE.md", p)
        for w in brain._WORK_LINES:  # 決まりの言い回しを変えたら、ここも直す
            self.assertTrue(any(l.startswith(w) for l in brain.VOICE_PROMPT.splitlines()), w)

    def test_answers_or_hands_over_silently(self):
        (res, why), got = self.ask(stream("大阪です。"))
        self.assertEqual((res.answer, res.usage["light"], got), ("大阪です。", True, ["大阪です。"]))
        for mark, want in (("@深く", "tools"), ("＠深く", "tools"), ("@深く考える", "think")):
            self.assertEqual(self.ask(stream(mark)), ((None, want), []), mark)
        self.assertEqual(self.ask(""), ((None, "error"), []))
        self.assertEqual(self.ask(stream("usage limit reached", error=True)), ((None, "error"), []))  # 声に出さない


class RouteTest(unittest.TestCase):
    def make(self, *light):
        h, claude = hybrid(FakeGeminiHttp([]), FakeHttp({}), env={})
        h.gemini.available = lambda: False
        h.use_codex = h.use_codex_cmd = False
        claude.light, claude.deep, answers, full = [], [], list(light), claude.ask

        def ask_light(text, on_text):
            claude.light.append(text)
            a = answers.pop(0)
            if isinstance(a, str):
                on_text(a)
                return brain.Result(answer=a, usage={"tools": [], "light": True}), ""
            return None, a[0]

        def ask(text, on_text, session_id=None, confirmed=False, deep=False):
            claude.deep.append(deep)
            return full(text, on_text, session_id=session_id, confirmed=confirmed)
        claude.ask_light, claude.ask = ask_light, ask
        return h, claude

    def test_light_is_the_default(self):
        h, c = self.make("大阪です。", "家賃です。")
        res = h.ask(GENERAL, lambda t: None)
        self.assertEqual((res.answer, res.by, len(c.light), c.calls), ("大阪です。", "claude", 1, []))
        h.ask("理由を詳しく", lambda t: None, session_id=res.session_id)  # 続きも軽いほう（前の答えを渡す）
        self.assertIn("レイ：大阪です。", c.light[1])
        self.assertEqual(c.calls, [])

    def test_hands_over_to_deep(self):
        for why, deep in (("tools", False), ("think", True), ("error", False)):
            h, c = self.make((why,))
            got = []
            res = h.ask(GENERAL, got.append)
            self.assertEqual((res.answer, len(c.light), c.deep), ("クロードの答えです。", 1, [deep]), why)
            self.assertEqual(sum("@待ち" in t for t in got), 1)  # 待ちのひとことは1回だけ

    def test_deep_from_the_start(self):
        for q, deep in (("じっくり考えて、東京と大阪どっちがいい？", True), ("今日の予定を教えて", False), ("メモに牛乳を追加して", False),
                        ("https://example.com/a これ読んで", False), ("レイの仕組みを教えて", False)):
            h, c = self.make()
            h.ask(q, lambda t: None)
            self.assertEqual((c.light, c.deep), ([], [deep]), q)

    def test_deep_talk_stays_deep(self):
        h, c = self.make()
        res = h.ask("メモに牛乳を追加して", lambda t: None)
        h.ask("もっと詳しく", lambda t: None, session_id=res.session_id)
        h.ask("はい", lambda t: None, session_id=res.session_id, confirmed=True)
        self.assertEqual((c.light, len(c.calls)), ([], 3))

    def test_deep_learns_what_light_said(self):
        h, c = self.make("大阪です。")
        res = h.ask(GENERAL, lambda t: None)
        h.ask("それをメモに追加して", lambda t: None, session_id=res.session_id)
        self.assertIn("大阪です。", c.calls[0]["text"])

    def test_can_be_turned_off(self):
        h, c = self.make()
        h.cfg["claude"]["light"] = False
        h.ask(GENERAL, lambda t: None)
        self.assertEqual((c.light, len(c.calls)), ([], 1))

    def test_deep_raises_effort(self):
        seen = []
        proc = lambda *a, **k: mock.Mock(stdin=io.StringIO(), stdout=io.StringIO(stream("はい。")), stderr=io.StringIO())
        with mock.patch.object(brain, "build_command", side_effect=lambda c, **k: seen.append(c["claude"]["effort"]) or ["x"]):
            for deep in (False, True):
                brain.Brain(cfg(), popen=proc).ask("q", lambda t: None, deep=deep)
        self.assertEqual(seen, ["low", "high"])


if __name__ == "__main__":
    unittest.main()
