import io
import json
import unittest

from ray import quickweb


class FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeFree:
    """無料枠：学習に使わない段（groq）だけを持つ"""

    def __init__(self, reply, no_training=("groq",)):
        self.reply, self.sent = reply, []
        self.no = list(no_training)
        self.st = {"count": 0}

    def no_training(self):
        return self.no

    def available(self):
        return [{"name": "groq", "model": "m"}]

    def _st(self, tier):
        return self.st

    def _save(self):
        pass

    def key(self, tier):
        return "k"

    def url(self, tier):
        return "https://api.example/v1/chat"

    def urlopen(self, req, timeout):
        self.sent.append(json.loads(req.data))
        return FakeResp(json.dumps({"choices": [{"message": {"content": self.reply}}]}).encode())


class PlanTest(unittest.TestCase):
    def test_parse(self):
        p = quickweb.parse('{"web": true, "url": "https://example.com/search?q=x", "act": false}')
        self.assertEqual((p.web, p.url, p.act), (True, "https://example.com/search?q=x", False))
        self.assertEqual(quickweb.parse('```json\n{"web": false, "url": "", "act": false}\n```').web, False)
        self.assertEqual(quickweb.parse('{"web": true, "url": "javascript:alert(1)", "act": false}').url, "")
        self.assertEqual(quickweb.parse('{"web": true, "url": "file:///etc/passwd", "act": false}').url, "")
        self.assertIsNone(quickweb.parse("わかりません"))

    def test_only_verbs_ask(self):
        self.assertTrue(quickweb.may_be_web("〇〇のサイトを開いて"))
        self.assertTrue(quickweb.may_be_web("〇〇で△△を流して"))
        self.assertTrue(quickweb.may_be_web("〇〇で△△を再生した"))  # 聞き取りの言い間違い
        self.assertFalse(quickweb.may_be_web("今日の予定は？"))

    def test_ask_free_tier(self):
        free = FakeFree('{"web": true, "url": "https://example.com/", "act": false}')
        p = quickweb.ask_plan(free, "〇〇のサイトを開いて")
        self.assertEqual(p.url, "https://example.com/")
        self.assertEqual(free.sent[0]["temperature"], 0)
        self.assertEqual(free.st["count"], 1)
        self.assertIsNotNone(quickweb.ask_plan(FakeFree('{"web": false}', no_training=()), "〇〇のサイトを開いて"))
        self.assertIsNone(quickweb.ask_plan(None, "〇〇のサイトを開いて"))

    def test_open_url_and_site(self):
        opened = []

        def run(cmd, **k):
            opened.append(cmd)

            class R:
                returncode = 0
            return R()
        self.assertTrue(quickweb.open_url({"browser": {}}, "https://www.example.com/", run=run))
        self.assertEqual(opened, [["open", "-a", "Google Chrome", "https://www.example.com/"]])
        self.assertEqual(quickweb.site_of("https://www.example.com/a"), "example.com")
        self.assertFalse(quickweb.enabled({"browser": {"quick": False}}))


class RouteTest(unittest.TestCase):
    def make(self, reply):
        from tests import test_codex as tc

        class OpsCodex(tc.FakeCodex):
            def ask(self, text, on_text, history=None, where="self", data="", files=None, ops=None):
                res = super().ask(text, on_text, history=history, where=where, data=data, files=files)
                self.calls[-1]["ops"] = ops
                return res
        h, claude, cx, _ = tc.make(cx=OpsCodex(), cmd=True)
        orig_ask = quickweb.ask_plan
        quickweb.ask_plan = lambda free, text: quickweb.parse(reply)
        self.addCleanup(setattr, quickweb, "ask_plan", orig_ask)
        self.opened = []
        orig_open, orig_start = quickweb.open_url, None
        quickweb.open_url = lambda cfg, url: self.opened.append(url) or True
        self.addCleanup(setattr, quickweb, "open_url", orig_open)
        from ray import pcops
        orig_start = pcops.start_browser
        pcops.start_browser = lambda cfg, **k: None
        self.addCleanup(setattr, pcops, "start_browser", orig_start)
        return h, claude, cx

    def test_open_only_needs_no_ai_agent(self):
        h, claude, cx = self.make('{"web": true, "url": "https://www.example.com/", "act": false}')
        res = h.ask("〇〇のサイトを開いて", lambda s: None)
        self.assertEqual((res.by, self.opened), ("local", ["https://www.example.com/"]))
        self.assertEqual((cx.calls, claude.calls), ([], []))

    def test_action_goes_to_codex_with_browser(self):
        h, claude, cx = self.make('{"web": true, "url": "https://www.example.com/", "act": true}')
        res = h.ask("〇〇で△△を流して", lambda s: None)
        self.assertEqual(res.by, "codex_cmd")
        self.assertEqual(cx.calls[0]["ops"], {"browser"})
        self.assertIn("https://www.example.com/", cx.calls[0]["text"])
        self.assertEqual(self.opened, [])

    def test_press_and_play_goes_to_browser(self):
        from ray.stt import fix_words
        text = fix_words("寿司だをplayを押して実際にプレイして")
        self.assertEqual(text, "寿司打をplayを押して実際にプレイして")
        self.assertEqual(fix_words("今日の夜は寿司だ"), "今日の夜は寿司だ")
        h, claude, cx = self.make('{"web": true, "url": "https://www.example.com/", "act": true}')
        h.ask("〇〇のplayを押して実際にプレイして", lambda s: None)  # 寿司打は sushida.py が受ける（本物を開かない）
        self.assertEqual(cx.calls[0]["ops"], {"browser"})

    def test_not_web_goes_on_as_usual(self):
        h, claude, cx = self.make('{"web": false, "url": "", "act": false}')
        h.ask("表を出して", lambda s: None)
        self.assertEqual(self.opened, [])
        self.assertTrue(all(c.get("ops") is None for c in cx.calls))
