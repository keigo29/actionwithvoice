"""Ray からの知らせ（調べもの・Kaggle など）と、外した受け口（/notify）が閉じていること"""

import json
import time
import unittest
import urllib.error
import urllib.request

from ray import app as app_mod
from ray.app import Assistant
from ray.ui import StateHub, serve
from tests.test_ray import FakeBrain, FakeSpeaker, cfg


class ClosedTest(unittest.TestCase):
    def test_outside_cannot_make_ray_talk(self):
        """2026-12-27：外からの知らせの受け口は外した。合言葉をつけても受けない"""
        server = serve(StateHub(), 0)
        self.addCleanup(server.shutdown)
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/notify", method="POST",
                                     data=json.dumps({"text": "外から"}).encode(),
                                     headers={"Content-Type": "application/json", "X-Ray-Token": "t" * 24})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 404)


class AnnounceTest(unittest.TestCase):
    def make(self):
        self.logged = []
        s, hub = FakeSpeaker(), StateHub()
        a = Assistant(cfg(), FakeBrain([]), s, hub, log=lambda c, q, ans, **kw: self.logged.append((q, ans, kw)))
        return a, s, hub

    def test_plain_text(self):
        a, s, hub = self.make()
        a.announce("明日は雨です。傘を持ってください。", "天気")
        self.assertEqual(s.said, ["明日は雨です。傘を持ってください。"])
        self.assertEqual(hub.state["state"], "idle")
        self.assertEqual(hub.state["question"], "Ray：天気")
        self.assertEqual(self.logged[0][0], "Ray：天気")
        self.assertEqual(self.logged[0][2]["extra"]["brain"], "ray")

    def test_with_screen(self):
        a, s, hub = self.make()
        a.announce('@画面 steps {"title": "今日", "steps": ["会議", "ジム"]}\n今日の予定は2つです。')
        self.assertEqual(len(a.deck), 1)
        self.assertEqual(s.said, ["今日の予定は2つです。"])
        self.assertIsNotNone(hub.state["scene"])

    def test_keeps_waiting_for_confirm(self):
        a, s, hub = self.make()
        a.awaiting_confirm = True
        hub.set(state="confirm", answer="確認です。消してよいですか？")
        a.announce("メールが1件届きました。")
        self.assertTrue(a.awaiting_confirm)
        self.assertEqual(hub.state["state"], "confirm")
        self.assertEqual(hub.state["scene"]["kind"], "confirm")

    def test_waits_until_conversation_ends(self):
        a, s, hub = self.make()
        old = app_mod.NOTICE_POLL
        app_mod.NOTICE_POLL = 0.01
        self.addCleanup(setattr, app_mod, "NOTICE_POLL", old)
        hub.set(state="speaking")
        a.notify("お知らせです。")
        time.sleep(0.1)
        self.assertEqual(s.said, [])  # 話している途中は割り込まない
        hub.set(state="idle")
        for _ in range(100):
            if s.said:
                break
            time.sleep(0.01)
        self.assertEqual(s.said, ["お知らせです。"])


if __name__ == "__main__":
    unittest.main()
