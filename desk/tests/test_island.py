"""RayIsland（右の端の小さな窓）：画面の記録の入り切りの受け口と、起動"""

import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ray import screenlog
from ray.__main__ import screen_switch, start_island
from ray.ui import StateHub, serve


class SwitchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = StateHub()
        self.sl = screenlog.ScreenLog({"screen": {"dir": self.tmp.name}}, self.hub, run=lambda *a, **k: None)

    def tearDown(self):
        self.tmp.cleanup()

    def test_on_off_and_toggle(self):
        self.assertEqual(screen_switch(self.sl, {"on": False}), {"ok": True, "on": False})
        self.assertTrue(self.sl.paused)
        self.assertEqual(screen_switch(self.sl, {"on": True})["on"], True)
        self.assertEqual(screen_switch(self.sl, {})["on"], False)

    def test_http_needs_the_local_mark(self):
        srv = serve(self.hub, 0, local={"ask": lambda t: None, "stop": lambda: None, "screen": lambda d: screen_switch(self.sl, d)})
        try:
            def post(body, headers):
                r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/screen",
                                           data=json.dumps(body).encode(), headers=headers, method="POST")
                try:
                    with urllib.request.urlopen(r, timeout=3) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as e:
                    return e.code, None
            self.assertEqual(post({"on": False}, {})[0], 403)  # ほかのサイトからは使えない
            self.assertFalse(self.sl.paused)
            code, d = post({"on": False}, {"X-Ray": "1"})
            self.assertEqual((code, d["on"]), (200, False))
            self.assertEqual(self.hub.state["screen"]["state"], "paused")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_without_screenlog_is_404(self):
        srv = serve(self.hub, 0, local={"ask": lambda t: None, "stop": lambda: None})
        try:
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/screen", data=b"{}",
                                       headers={"X-Ray": "1"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r, timeout=3)
            self.assertIn(e.exception.code, (403, 404))
        finally:
            srv.shutdown()
            srv.server_close()


class LaunchTest(unittest.TestCase):
    def test_opens_only_when_built(self):
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / "RayIsland.app"
            cfg = {"ui": {"port": 8765, "island_app": str(app)}}
            calls = []
            self.assertFalse(start_island(cfg, run=lambda a, **k: calls.append(a)))
            (app / "Contents/MacOS").mkdir(parents=True)
            (app / "Contents/MacOS/RayIsland").write_text("")
            self.assertTrue(start_island(cfg, run=lambda a, **k: calls.append(a)))
            self.assertEqual(calls, [["open", "-g", str(app), "--args", "--port", "8765"]])


if __name__ == "__main__":
    unittest.main()
