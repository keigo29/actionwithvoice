"""ウェイクワードで呼んだあと：合図はすぐ・違ったら取り消す、呼び名だけの言い直しには答えない（2026-12-21）"""

import threading
import unittest

from ray.app import Assistant
from ray.ui import StateHub
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

VOICE = b"\x10\x00" * 16000


class WakeCallTest(unittest.TestCase):
    def make(self, heard):
        c = cfg()
        c["wake"] = {**c["wake"], "enabled": True, "confirm_hint": "オーケーレイ。レイ、起きて。"}
        b, s, hub = FakeBrain(["はい"]), FakeSpeaker(), StateHub()
        a = Assistant(c, b, s, hub, log=lambda *x, **k: None)
        a.transcribe = lambda wav, cfg: heard
        self.followed = threading.Event()

        def follow(stop):
            self.followed.set()
            return b""
        a.follow = follow
        return a, b, hub

    def test_call_only_listens_again(self):
        for heard in ["オーケーリー", "オフケレイ", "レイ、起きて", "OKレイ"]:
            a, b, hub = self.make(heard)
            a.handle_audio(VOICE)
            self.assertEqual(b.calls, [], heard)
            self.assertTrue(self.followed.wait(2), heard)

    def test_request_is_answered(self):
        for heard in ["今週の予定は？", "オーケーレイ、天気は"]:
            a, b, hub = self.make(heard)
            a.handle_audio(VOICE)
            self.assertEqual(len(b.calls), 1, heard)

    def test_ok_while_confirming_is_an_answer(self):
        a, b, hub = self.make("OK")
        a.awaiting_confirm = True
        a.handle_audio(VOICE)
        self.assertEqual(len(b.calls), 1)

    def test_cue_and_cancel(self):
        a, b, hub = self.make("")
        a.wake_cue()
        self.assertEqual(hub.state["state"], "listening")
        a.wake_cancel()
        self.assertEqual(hub.state["state"], "idle")
        a.wake_cue()
        a.busy.set()  # もう答え始めている：取り消さない
        a.wake_cancel()
        self.assertEqual(hub.state["state"], "listening")


if __name__ == "__main__":
    unittest.main()
