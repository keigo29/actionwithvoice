"""カメラモードの見つける枠：MediaPipe を1回だけ取ってきて、/vision/ で画面に渡す"""

import io
import tarfile
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ray import vision
from ray.ui import StateHub, serve


def npm_tgz() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for member in vision.FROM_NPM.values():
            data = f"// {member}".encode()
            info = tarfile.TarInfo(member)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeNet:
    def __init__(self, fail=False):
        self.urls, self.fail = [], fail

    def __call__(self, url, timeout=None):
        self.urls.append(url)
        if self.fail:
            raise urllib.error.URLError("つながりません")
        return io.BytesIO(npm_tgz() if url == vision.NPM else b"model:" + url.encode())


class EnsureTest(unittest.TestCase):
    def test_downloads_once(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            net = FakeNet()
            self.assertTrue(vision.ensure(d, urlopen=net))
            self.assertEqual(sorted(p.name for p in d.iterdir()), sorted(vision.needed("lite2")))  # 選んだ見分け役（既定 lite2）の分だけ
            self.assertIn("efficientdet_lite2.tflite", vision.needed("lite2"))
            self.assertEqual((d / "vision_bundle.mjs").read_text(), "// package/vision_bundle.mjs")
            self.assertEqual(net.urls[0], f"https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-{vision.VERSION}.tgz")
            self.assertTrue(all(u.startswith("https://storage.googleapis.com/mediapipe-models/") for u in net.urls[1:]))
            n = len(net.urls)
            vision.ensure(d, urlopen=net)
            self.assertEqual(len(net.urls), n)  # 2回目は取らない

    def test_lite0_when_chosen(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            self.assertTrue(vision.ensure(d, urlopen=FakeNet(), model="lite0"))
            self.assertTrue((d / "efficientdet_lite0.tflite").exists())
            self.assertFalse((d / "efficientdet_lite2.tflite").exists())
            v = vision.Vision(d, model="lite0")
            self.assertEqual((v.status, v.object_model), ("ready", "efficientdet_lite0.tflite"))
            self.assertEqual(vision.Vision(d).status, "missing")  # lite2 はまだ無い

    def test_failure_leaves_no_half_files(self):
        with tempfile.TemporaryDirectory() as d:
            v = vision.Vision(Path(d), urlopen=FakeNet(fail=True))
            v._work()
            self.assertEqual(v.status, "failed")
            self.assertEqual(list(Path(d).iterdir()), [])
            self.assertIsNone(v.file("vision_bundle.mjs"))


class ServeTest(unittest.TestCase):
    def test_only_known_files_when_ready(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            vision.ensure(d, urlopen=FakeNet())
            v = vision.Vision(d)
            self.assertEqual(v.status, "ready")
            srv = serve(StateHub(), 0, local={"ask": lambda t: None, "stop": lambda: None}, vision=v)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with urllib.request.urlopen(base + "/vision/vision_wasm_internal.wasm", timeout=3) as r:
                    self.assertEqual(r.headers["Content-Type"], "application/wasm")
                with urllib.request.urlopen(base + "/vision/vision_bundle.mjs", timeout=3) as r:
                    self.assertTrue(r.headers["Content-Type"].startswith("text/javascript"))
                for bad in ("/vision/../config.py", "/vision/other.js", "/vision/"):
                    with self.assertRaises(urllib.error.HTTPError) as e:
                        urllib.request.urlopen(base + bad, timeout=3)
                    self.assertEqual(e.exception.code, 404)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
