import tempfile
import unittest
from pathlib import Path

from ray import diary


class StreetViewTest(unittest.TestCase):
    # Google の写真が無い場所は、ストリートビューで代わりにする（2026-12-07・案A）

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.calls, self.raws = [], []
        self.meta = {"status": "OK", "pano_id": "PANO1", "location": {"lat": 35.0, "lng": 139.0}}

        def http(method, url, headers, body=None):
            self.calls.append(url)
            return 200, self.meta

        def raw(url):
            self.raws.append(url)
            return 200, b"\xff\xd8jpg", "image/jpeg"
        self.p = diary.Places("KEY", http=http, raw=raw, usage=Path(self.tmp.name) / "u.json")

    def tearDown(self):
        self.tmp.cleanup()

    def test_metadata_then_image_through_ray(self):
        got = self.p.street(35.0005, 139.0)
        self.assertRegex(got["url"], r"^/api/street/[A-Za-z0-9_-]{16}\.jpg$")
        self.assertNotIn("KEY", got["url"])  # 鍵は画面に出さない
        sid = got["url"].split("/")[-1][:-4]
        self.assertEqual(self.p.streets[sid]["heading"], 0)  # 道（南）から北のお店を向く
        self.assertEqual(self.p.street_image(sid), b"\xff\xd8jpg")
        self.assertEqual(self.p.street_image(sid), b"\xff\xd8jpg")
        self.assertEqual(len(self.raws), 1)  # 読み直しでは Google に頼まない
        self.assertIn("pano=PANO1", self.raws[0])
        self.assertEqual(self.p.used(), {"street": 1})  # 数えるのは画像だけ（メタデータは無料）
        self.p.street(35.0005, 139.0)
        self.assertEqual(len(self.calls), 1)  # 同じ所は、しばらく調べ直さない

    def test_no_street_view_here(self):
        self.meta = {"status": "ZERO_RESULTS"}
        self.assertIsNone(self.p.street(35.0, 139.0))
        self.assertIsNone(self.p.street_image("../../etc/passwd"))
        self.assertIsNone(self.p.street_image("A" * 16))

    def test_limit(self):
        self.p.limits["street"] = 0
        sid = self.p.street(35.0005, 139.0)["url"].split("/")[-1][:-4]
        self.assertIsNone(self.p.street_image(sid))
        self.assertEqual(self.raws, [])

    def test_bearing(self):
        self.assertAlmostEqual(diary.bearing((35.0, 139.0), (35.0, 139.001)), 90, delta=1)
        self.assertAlmostEqual(diary.bearing((35.0, 139.0), (34.999, 139.0)), 180, delta=1)


if __name__ == "__main__":
    unittest.main()
