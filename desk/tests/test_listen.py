"""聞き取りモード（「ずっと聞いて」）と、頭が切り替わっても話を引き継ぐ（share_answers）"""

import tempfile
import threading
import time
import unittest
from types import SimpleNamespace

from ray import app as app_mod
from ray import local
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

VOICE = b"\x10\x00" * 16000  # 1秒ぶんの音（中身は使わない。文字はにせの聞き取りが返す）


class PhraseTest(unittest.TestCase):
    def test_on_off(self):
        for q in ["ずっと聞いて", "聞きっぱなしモードにして", "会話モード", "ライブモード開始", "レイ、ずっと聞いてて", "音声ライブモード"]:
            self.assertTrue(app_mod.LISTEN_ON_RE.match(q), q)
        for q in ["聞き取り終わり", "聞き取りモード終了", "会話モードやめて", "もう聞かなくていいよ"]:
            self.assertTrue(app_mod.LISTEN_OFF_RE.match(q), q)
        for q in ["ずっと聞いてほしい話がある", "会話モードって何？"]:
            self.assertFalse(app_mod.LISTEN_ON_RE.match(q), q)

    def test_noise(self):
        for q in ["うん", "はい", "えっと", "なるほど", "ありがとう"]:
            self.assertTrue(app_mod.LISTEN_NOISE_RE.match(q), q)
        for q in ["今日の天気は？", "はい、それでお願い"]:
            self.assertFalse(app_mod.LISTEN_NOISE_RE.match(q), q)


class ListenTest(unittest.TestCase):
    def make(self, answers, heard, name=""):
        """heard：聞き取りモードで順に聞こえる言葉（None は「だれも話さなかった」）"""
        self.now = [0.0]
        c = cfg()
        c["listen"] = {"enabled": True, "idle_minutes": 10, "name": name}
        b, s, hub = FakeBrain(answers), FakeSpeaker(), StateHub()
        a = Assistant(c, b, s, hub, log=lambda *x, **k: None, clock=lambda: self.now[0])
        texts = list(heard)
        self.done = threading.Event()
        self.waits = []

        def listen_fn(wait, stop):
            self.waits.append(wait)
            if not texts:
                self.now[0] += 11 * 60  # だれも話さないまま 10 分たった
                return b""
            t = texts.pop(0)
            self.now[0] += 100  # 1つ目と最後の間は 300 秒（conversation_timeout）をこえる
            if t is None:
                return b""
            a.transcribe = lambda wav, cfg, t=t: t
            return VOICE

        a.listen_fn = listen_fn
        a.transcribe = lambda wav, cfg: ""
        a.follow = lambda stop: self.fail("聞き取りモードの間は、続きの聞き取りを使わない")
        return a, b, s, hub

    def test_work_answer_keeps_talk_longer(self):
        # 2026-12-26：Codex の答えの13分あとの「他のプロンプトは？」が、新しい話になった
        for by, gap, kept in (("codex_cmd", 13 * 60, True), ("claude", 13 * 60, True), ("codex_cmd", 31 * 60, False),
                              ("groq", 13 * 60, False), ("groq", 4 * 60, True)):
            a, b, s, hub = self.make(["三つあります", "ほかにもあります"], [])
            a.follow = None
            ask = b.ask

            def named(*x, by=by, ask=ask, **k):
                res = ask(*x, **k)
                res.by = by
                return res

            b.ask = named
            a.handle_text("渡してないプロンプトって何がある")
            self.now[0] += gap
            a.handle_text("他のプロンプトは？")
            self.assertEqual(b.calls[1]["session_id"], "sess" if kept else None, (by, gap))

    def wait_off(self, a):
        for _ in range(200):
            if not a.listen_on:
                return
            time.sleep(0.05)
        self.fail("聞き取りモードが終わりませんでした")

    def test_conversation(self):
        a, b, s, hub = self.make(["晴れです", "明日も晴れです"], ["今日の天気は？", "うん", None, "明日は？"])
        a.handle_text("ずっと聞いて")
        self.assertEqual(hub.state["listen"]["on"], True)
        self.assertIn("聞き取りモードにします", s.said[0])
        self.wait_off(a)
        # あいづちは聞き流す。時間があいても同じ話の続き
        self.assertEqual([c["text"] for c in b.calls], ["今日の天気は？", "明日は？"])
        self.assertEqual([c["session_id"] for c in b.calls], [None, "sess"])
        self.assertEqual(hub.state["listen"], {"on": False, "id": 1, "reason": "idle"})
        self.assertIn("しばらく話がなかったので", s.said[-1])
        self.assertNotIn("聞き取れませんでした", s.said)

    def test_stop_by_voice(self):
        a, b, s, hub = self.make([], ["聞き取り終わり", "これは聞かない"])
        a.handle_text("ずっと聞いて")
        self.wait_off(a)
        self.assertEqual(b.calls, [])
        self.assertEqual(s.said[-1], "聞き取りモードを終えます")
        self.assertEqual(hub.state["listen"]["on"], False)

    def test_name_required(self):
        a, b, s, hub = self.make(["はい、何でしょう"], ["テレビの音です", "レイ、今何時？"], name="レイ")
        a.handle_text("ずっと聞いて")
        self.assertIn("レイ、と呼んでから", s.said[0])
        self.wait_off(a)
        self.assertEqual([c["text"] for c in b.calls], ["レイ、今何時？"])

    def test_not_available(self):
        hub, s = StateHub(), FakeSpeaker()
        a = Assistant(cfg(), FakeBrain([]), s, hub, log=lambda *x, **k: None)
        a.handle_text("ずっと聞いて")
        self.assertIn("使えません", s.said[-1])
        self.assertFalse(a.listen_on)
        a.handle_text("聞き取り終わり")
        self.assertIn("入っていません", s.said[-1])


class ShareTest(unittest.TestCase):
    def brain(self, share=True):
        d = tempfile.mkdtemp()
        return SimpleNamespace(cfg={"cmd_dir": d, "share_answers": share})

    def ok(self, b, q, a, by):
        return local.HybridBrain._share_ok(b, q, a, by)

    def test_claude_answer_carries_over(self):
        b = self.brain()
        self.assertTrue(self.ok(b, "量子コンピュータって何？", "量子ビットを使う計算機です。", "claude"))
        self.assertTrue(self.ok(b, "Python の内包表記は？", "[x for x in xs] の形です。", "codex_cmd"))
        self.assertTrue(self.ok(b, "東京の人口は？", "約1400万人です。", "groq"))

    def test_owner_data_stays(self):
        b = self.brain()
        self.assertFalse(self.ok(b, "今日の予定は？", "10時に会議です。", "claude"))
        self.assertFalse(self.ok(b, "おすすめの本は？", "家計を見ると、今月は残高が少ないので図書館がよいです。", "claude"))
        self.assertFalse(self.ok(b, "頭が痛い", "休んでください。", "groq"))

    def test_off(self):
        b = self.brain(share=False)
        self.assertFalse(self.ok(b, "量子コンピュータって何？", "量子ビットを使う計算機です。", "claude"))
        self.assertTrue(self.ok(b, "量子コンピュータって何？", "量子ビットを使う計算機です。", "groq"))


if __name__ == "__main__":
    unittest.main()
