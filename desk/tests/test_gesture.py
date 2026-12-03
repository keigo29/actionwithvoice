"""手で操作するモード（ジェスチャー）：言葉で入り切り・画面からの入り切り"""

import json
import unittest
import urllib.request

from ray import app as app_mod
from ray.app import Assistant
from ray.ui import StateHub, serve
from tests.test_ray import FakeBrain, FakeSpeaker, cfg


class FakeVision:
    def __init__(self, status="ready"):
        self.status, self.started = status, 0

    def start(self):
        self.started += 1


def make(vision=FakeVision()):
    hub, sp, b = StateHub(), FakeSpeaker(), FakeBrain(["使わない"])
    a = Assistant(cfg(), b, sp, hub, log=lambda *x, **k: None)
    a.vision = vision
    return a, hub, sp, b


class PhraseTest(unittest.TestCase):
    def test_on_off_phrases(self):
        for q in ["手で操作して", "ジェスチャーモード", "ハンドモードにして", "手で操作する。", "ジェスチャーを使って"]:
            self.assertTrue(app_mod.GESTURE_ON_RE.match(q), q)
        for q in ["手の操作をやめて", "ジェスチャー終わり", "ハンドモードをオフ", "手の操作は終わり"]:
            self.assertTrue(app_mod.GESTURE_OFF_RE.match(q), q)
        for q in ["手で操作する方法を調べて", "ジェスチャーって何？"]:
            self.assertFalse(app_mod.GESTURE_ON_RE.match(q), q)


class AssistantTest(unittest.TestCase):
    def test_voice_turns_on_and_off_without_brain(self):
        a, hub, sp, b = make()
        a.handle_text("手で操作して")
        self.assertEqual(hub.state["gesture"], {"on": True, "id": 1, "idle_min": 10})
        self.assertIn("親指を上げるとはい", sp.said[-1])
        a.handle_text("手の操作をやめて")
        self.assertEqual(hub.state["gesture"]["on"], False)
        self.assertEqual(b.calls, [])  # 頭脳（Claude など）は呼ばない

    def test_needs_screen(self):
        a, hub, sp, b = make(vision=None)
        a.handle_text("手で操作して")
        self.assertNotIn("gesture", hub.state)
        self.assertIn("画面を出しているときだけ", sp.said[-1])

    def test_waits_for_models(self):
        v = FakeVision(status="downloading")
        a, hub, sp, b = make(vision=v)
        a.handle_text("ジェスチャーモード")
        self.assertNotIn("gesture", hub.state)
        self.assertEqual(v.started, 1)
        self.assertIn("準備をしています", sp.said[-1])

    def test_can_turn_off_in_config(self):
        a, hub, sp, b = make()
        a.cfg["gesture"]["enabled"] = False
        a.handle_text("手で操作して")
        self.assertNotIn("gesture", hub.state)


class HttpTest(unittest.TestCase):
    def test_page_can_toggle(self):
        a, hub, sp, b = make()
        srv = serve(hub, 0, local={"ask": lambda t: None, "stop": lambda: None,
                                   "gesture": lambda on: a.set_gesture(on, quiet=True)})
        try:
            def post(body, headers):
                r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/gesture",
                                           data=json.dumps(body).encode(), headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(r, timeout=3) as resp:
                        return resp.status
                except urllib.error.HTTPError as e:
                    return e.code
            self.assertEqual(post({"on": True}, {"X-Ray": "1"}), 200)
            self.assertTrue(hub.state["gesture"]["on"])
            self.assertEqual(sp.said, [])  # 画面からの入り切りは黙って
            self.assertEqual(post({"on": False}, {}), 403)  # この Mac の画面からだけ
            self.assertEqual(post({"on": False}, {"X-Ray": "1"}), 200)
            self.assertFalse(hub.state["gesture"]["on"])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
