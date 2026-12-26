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
            self.assertEqual([c for c in calls if c[0] != "ps"], [["open", "-g", str(app), "--args", "--port", "8765"]])

    def test_old_island_is_replaced_after_a_rebuild(self):
        import types
        from ray.screenlog import _age_sec
        self.assertEqual([_age_sec(x) for x in ("00:05", "01:02:03", "2-01:00:00")], [5, 3723, 176400])
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / "RayIsland.app"
            exe = app / "Contents/MacOS/RayIsland"
            exe.parent.mkdir(parents=True)
            exe.write_text("")
            for age, killed in (("01:00", True), ("00:00", False)):  # 作り直す前から動いている窓だけを閉じる
                calls = []
                out = f"  42 {age} {exe} --port 8765\n  43 05:00 /usr/bin/other {exe}\n"
                start_island({"ui": {"port": 8765, "island_app": str(app)}}, run=lambda a, **k: calls.append(a) or types.SimpleNamespace(stdout=out))
                self.assertEqual([c for c in calls if c[0] == "kill"], [["kill", "42"]] if killed else [])


class ScreenHelperTest(unittest.TestCase):
    def test_running_but_old_screen_app_is_replaced(self):
        import time
        import types
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "RayScreen.app/Contents/MacOS/RayScreen"
            exe.parent.mkdir(parents=True)
            exe.write_text("")
            for age, opened in (("05:00", True), ("00:00", False)):  # 動いていても、作り直す前のものなら開き直す
                calls = []
                out = f"  42 {age} {exe} --dir x\n"
                sl = screenlog.ScreenLog({"screen": {"dir": d + "/s", "app": d + "/RayScreen.app"}}, None,
                                         run=lambda a, **k: calls.append(a) or types.SimpleNamespace(stdout=out))
                (Path(d) / "s/status.json").write_text(json.dumps({"ts": time.time(), "state": "rec"}))
                sl.launch()
                self.assertEqual([c[0] for c in calls if c[0] != "ps"], ["kill", "open"] if opened else [])


class PhotoTest(unittest.TestCase):
    swift = (Path(__file__).resolve().parents[1] / "island/RayIsland.swift").read_text(encoding="utf-8")

    def test_island_sends_what_ray_reads(self):
        """窓に落とした写真の頼みの文を、Ray の写真の係が読める形で送る"""
        import re
        from ray.local import _PHOTO_RE
        m = re.search(r'ask\("(添付画像.+?)\\\((?:p)\)(.+?)\\\(t\.isEmpty', self.swift)
        self.assertIsNotNone(m)
        got = _PHOTO_RE.match(f"{m[1]}/tmp/a.jpg{m[2]}これは何？")
        self.assertEqual((got["paths"], got["q"]), ("/tmp/a.jpg", "これは何？"))

    def test_option_tab_is_registered(self):
        self.assertIn("RegisterEventHotKey(UInt32(kVK_Tab), UInt32(optionKey)", self.swift)


if __name__ == "__main__":
    unittest.main()
