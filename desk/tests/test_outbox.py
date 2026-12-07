import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from ray import actions, outbox, templates
from tests.test_ray import cfg


class OutboxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def test_capture_returns_name_and_runs_screencapture(self):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            Path(cmd[-1]).write_bytes(b"\x89PNG" + b"0" * 2000)
            return SimpleNamespace(returncode=0)
        name = outbox.capture_screen(run=fake, directory=self.dir)
        self.assertTrue(outbox.NAME_RE.fullmatch(name))
        self.assertEqual(calls[0][:2], ["screencapture", "-x"])
        self.assertTrue((self.dir / name).is_file())

    def test_capture_fails_without_permission(self):
        def fake(cmd, **kw):
            Path(cmd[-1]).write_bytes(b"")          # 許可が無いと、空の画像になる
            return SimpleNamespace(returncode=0)
        self.assertIsNone(outbox.capture_screen(run=fake, directory=self.dir))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_tidy_drops_old_and_extra(self):
        old = self.dir / "old.png"
        old.write_bytes(b"x")
        past = time.time() - 8 * 86400
        import os
        os.utime(old, (past, past))
        for i in range(52):
            (self.dir / f"n{i:02d}.png").write_bytes(b"x")
        outbox.tidy(directory=self.dir)
        names = {f.name for f in self.dir.iterdir()}
        self.assertNotIn("old.png", names)
        self.assertEqual(len(names), outbox.KEEP_MAX)

    def test_name_rule_blocks_paths(self):
        for bad in ("../a.png", "a/b.png", ".hidden.png", "a.svg", "a.png.exe"):
            self.assertIsNone(outbox.NAME_RE.fullmatch(bad), bad)

    def test_template_matches_only_short_screen_requests(self):
        for ok in ("画面キャプチャこっちに送って", "画面キャプチャこっちに送れる？", "画面を撮って", "スクショ撮って", "スクリーンショットを見せて"):
            self.assertIsNotNone(templates.screenshot(ok, self.dir, None), ok)
        for no in ("ウェブページのスクショを撮って", "画面の見せ方を教えて", "今日の予定を教えて", "スクショはどうやって撮るの？"):
            self.assertIsNone(templates.screenshot(no, self.dir, None), no)

    def test_action_sends_markdown_image_or_explains_failure(self):
        c = cfg(cmd_dir=str(self.dir))
        c["actions"] = {"enabled": True, "push": False}
        a = actions.Actions(c, pull=lambda r: None, push=lambda *x: None)
        a.capture = lambda: "screen-1.png"
        done = a.run("画面を撮って")
        self.assertIn("![Mac の画面](/api/out/screen-1.png)", done.text)
        a.capture = lambda: None
        self.assertIn("画面収録", a.run("画面を撮って").text)


class ServeImagesTest(unittest.TestCase):
    """<img> は X-Ray ヘッダーを付けられない。ログイン（クッキー）と同じ送信元だけで読めること"""

    def test_out_and_uploaded_images_load_like_an_img_tag(self):
        import urllib.error
        import urllib.request
        from ray import ui
        from ray.ui import StateHub, serve, session_value
        token = "t" * 20
        with tempfile.TemporaryDirectory() as tmp:
            out, up = Path(tmp) / "outbox", Path(tmp) / "uploads"
            out.mkdir()
            up.mkdir()
            (out / "screen-1.png").write_bytes(b"\x89PNGOUT")
            (up / ("a" * 32 + ".png")).write_bytes(b"\x89PNGUP")
            old = (outbox.OUT_DIR, ui.IMAGE_DIR)
            outbox.OUT_DIR, ui.IMAGE_DIR = out, up
            srv = serve(StateHub(), 0, remote={"token": token, "ask": None, "stop": None, "log": lambda *a: ([], 0)})
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            cookie = {"Cookie": f"ray_session={session_value(token)}"}

            def get(path, headers=None):
                try:
                    with urllib.request.urlopen(urllib.request.Request(base + path, headers=headers or {}), timeout=3) as r:
                        return r.status, r.read()
                except urllib.error.HTTPError as e:
                    return e.code, b""
            try:
                self.assertEqual(get("/api/out/screen-1.png"), (401, b""))                       # ログインなし
                self.assertEqual(get("/api/out/screen-1.png", cookie), (200, b"\x89PNGOUT"))      # <img> と同じ（X-Ray なし）
                self.assertEqual(get("/api/image/" + "a" * 32 + ".png", cookie), (200, b"\x89PNGUP"))  # 送った画像も同じ
                self.assertEqual(get("/api/out/screen-1.png", {**cookie, "Sec-Fetch-Site": "cross-site"})[0], 403)  # 別のサイトから
                self.assertEqual(get("/api/out/nothing.png", cookie)[0], 404)
                self.assertEqual(get("/api/out/..%2Fconfig.toml", cookie)[0], 404)
            finally:
                outbox.OUT_DIR, ui.IMAGE_DIR = old
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
