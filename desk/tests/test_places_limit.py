import json
from datetime import datetime
import tempfile
import unittest
from pathlib import Path

from ray import diary

PID = "ChIJabcdefghijklmn"


class PlacesFreeLimitTest(unittest.TestCase):
    # Google の場所は、毎月の無料の回数の内だけ使う（2026-12-07）

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / diary.USAGE_FILE
        self.calls = []
        self.now = datetime(2026, 12, 10, 12, tzinfo=diary.JST).timestamp()

        def http(method, url, headers, body=None):
            self.calls.append(url)
            if "searchNearby" in url:
                return 200, {"places": [{"id": PID, "displayName": {"text": "駅"}}]}
            if url.endswith("/media?maxWidthPx=800&skipHttpRedirect=true"):
                return 200, {"photoUri": "https://lh3.example/p.jpg"}
            return 200, {"photos": [{"name": f"places/{PID}/photos/x"}]}
        self.http = http

    def tearDown(self):
        self.tmp.cleanup()

    def places(self, **limits):
        return diary.Places("k", http=self.http, clock=lambda: self.now, usage=self.file, limits=limits)

    def test_counts_are_saved_and_shared(self):
        self.places().nearby(35.0, 139.0)
        self.assertEqual(self.places().used(), {"nearby": 1})  # 別の Ray（新しく作ったもの）からも同じ数が見える
        self.assertEqual(json.loads(self.file.read_text())["month"], "2026-12")

    def test_stops_at_the_limit(self):
        p = self.places(nearby=2)
        self.assertIsNotNone(p.nearby(35.0, 139.0))
        self.assertIsNotNone(p.nearby(36.0, 139.0))
        self.assertIsNone(p.nearby(37.0, 139.0))
        self.assertEqual(len(self.calls), 2)

    def test_photo_limit_also_skips_details(self):
        p = self.places(photo=1)
        self.assertIsNotNone(p.photo(PID))
        p.photos.clear()
        self.assertIsNone(p.photo(PID))
        self.assertEqual(len(self.calls), 2)  # 2回目は Google に何も頼まない

    def test_new_month_starts_from_zero(self):
        p = self.places(nearby=1)
        p.nearby(35.0, 139.0)
        self.now += 40 * 86400  # 翌月
        self.assertEqual(p.used(), {})
        self.assertIsNotNone(p.nearby(36.0, 139.0))

    def test_default_limits_are_below_free_caps(self):
        self.assertLess(diary.FREE_LIMITS["nearby"], 5000)
        self.assertLess(diary.FREE_LIMITS["details"], 5000)
        self.assertLess(diary.FREE_LIMITS["photo"], 1000)


if __name__ == "__main__":
    unittest.main()
