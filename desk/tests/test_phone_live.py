"""iPhone のカメラモード（2026-12-09）：iPhone 用の Ray（サーバー）でも、iPhone のカメラで Gemini Live につなぐ"""

import json
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ray.ui import StateHub, serve, session_value

TOKEN = "t" * 24
PAGE = Path(__file__).resolve().parent.parent / "ray" / "ui" / "index.html"


class PhoneRouteTest(unittest.TestCase):
    def setUp(self):
        self.got = []
        live = lambda what, body: self.got.append((what, body)) or {"ok": True, "url": "wss://x"}  # noqa: E731
        self.srv = serve(StateHub(), 0, remote={"token": TOKEN, "ask": lambda *a, **k: None, "stop": lambda: None,
                                                "live": live, "live_say": lambda t: ("audio/wav", b"RIFF") if t else None})
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, path, body, login=True, ray=True):
        h = {"Content-Type": "application/json"}
        if login:
            h["Cookie"] = f"ray_session={session_value(TOKEN)}"
        if ray:
            h["X-Ray"] = "1"
        r = urllib.request.Request(self.base + path, data=json.dumps(body).encode(), headers=h, method="POST")
        try:
            with urllib.request.urlopen(r, timeout=3) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, b""

    def test_logged_in_phone_gets_token_and_voice(self):
        code, body = self.post("/api/live/token", {"handle": "h"})
        self.assertEqual((code, json.loads(body)["url"]), (200, "wss://x"))
        self.assertEqual(self.post("/api/live/memo", {"text": "ねじ"})[0], 200)
        self.assertEqual(self.post("/api/live/say", {"text": "回して。"}), (200, b"RIFF"))
        self.assertEqual(self.got, [("token", {"handle": "h"}), ("memo", {"text": "ねじ"})])

    def test_needs_login_and_header(self):
        self.assertEqual(self.post("/api/live/token", {}, login=False)[0], 401)
        self.assertEqual(self.post("/api/live/token", {}, ray=False)[0], 401)
        self.assertEqual(self.got, [])

    def test_off_when_server_has_no_live(self):
        srv = serve(StateHub(), 0, remote={"token": TOKEN, "ask": lambda *a, **k: None, "stop": lambda: None})
        try:
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/live/token", data=b"{}", method="POST",
                                       headers={"X-Ray": "1", "Cookie": f"ray_session={session_value(TOKEN)}"})
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r, timeout=3)
            self.assertEqual(e.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


class WiringTest(unittest.TestCase):
    class Vision:
        status, object_model = "ready", "efficientdet_lite2.tflite"

        def __init__(self, model):
            self.started = False

        def start(self):
            self.started = True

    class A:
        speaker = object()
        live = None

    def cfg(self, **live):
        return {"live": {"enabled": True, "vision": True, **live}, "gemini": {}}

    def test_server_ray_gets_camera_mode(self):
        from ray.server import live_for_phone
        a = self.A()
        extra, vision = live_for_phone(self.cfg(), StateHub(), a, None, vision_cls=self.Vision)
        self.assertIsNotNone(a.live)
        self.assertIs(a.live.speaker, a.speaker)
        self.assertEqual(set(extra), {"live", "live_say"})
        self.assertTrue(vision.started)

    def test_off_in_config(self):
        from ray.server import live_for_phone
        a = self.A()
        self.assertEqual(live_for_phone(self.cfg(enabled=False), StateHub(), a, None, vision_cls=self.Vision), ({}, None))
        self.assertIsNone(a.live)


class PageTest(unittest.TestCase):
    """画面：iPhone でも live の合図で始める。外向きのカメラ・鏡にしない・カメラのボタン・終わるボタン"""

    def test_page(self):
        s = PAGE.read_text(encoding="utf-8")
        self.assertNotIn("if (!L || REMOTE) return;", s)
        self.assertIn('ideal: front ? "user" : "environment"', s)  # 外向きが初期、切替でインカメラ
        self.assertIn('id="liveflip"', s)
        self.assertIn("LIVE.mirror = !REMOTE &&", s)
        self.assertIn('id="camerabtn"', s)
        self.assertIn('id="liveend"', s)
        self.assertIn('text: "カメラで見て"', s)
        self.assertIn("body.remote #annot { display: none !important; }", s)  # iPad の幅で、机の札と状態が二重に出ない


if __name__ == "__main__":
    unittest.main()
