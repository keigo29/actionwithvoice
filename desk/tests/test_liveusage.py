"""Gemini Live（カメラモード）の今日の使用量（liveusage.py）"""

import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from ray.liveusage import JST, LiveUsage, day_of, is_quota, live_usage


class LiveUsageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.t = datetime(2026, 12, 9, 20, 0, tzinfo=JST)
        self.store = LiveUsage(Path(self.dir.name) / "u.json", now=lambda: self.t)

    def tearDown(self):
        self.dir.cleanup()

    def test_day_switches_at_reset_hour(self):
        self.assertEqual(day_of(datetime(2026, 12, 9, 16, 59, tzinfo=JST)), "2026-12-08")
        self.assertEqual(day_of(datetime(2026, 12, 9, 17, 0, tzinfo=JST)), "2026-12-09")

    def test_add_and_reset_next_day(self):
        self.store.add(sessions=1)
        self.store.add(seconds=90, tokens=1200)
        self.store.add(locate=1)
        d = self.store.today()
        self.assertEqual((d["sessions"], d["seconds"], d["tokens"], d["locate"]), (1, 90, 1200, 1))
        self.t = datetime(2026, 12, 10, 17, 30, tzinfo=JST)
        self.assertEqual(self.store.today()["sessions"], 0)
        self.assertEqual(self.store.add(sessions=1)["sessions"], 1)

    def test_quota_error_is_kept(self):
        self.store.add(error="1011 You exceeded your current quota")
        self.assertEqual(self.store.today()["quota_at"], "20:00")
        self.store.add(error="切れました")
        self.assertEqual(self.store.today()["quota_at"], "20:00")
        self.assertFalse(is_quota("切れました"))

    def test_peak_tpm_keeps_max(self):
        self.store.add(peak_tpm=18000)
        self.store.add(peak_tpm=9000, tokens=100)
        self.assertEqual(self.store.today()["peak_tpm"], 18000)

    def test_keep_raw(self):
        for i in range(55):
            self.store.keep_raw([{"s": i, "p": 1, "r": 2, "t": 3}])
        lines = (Path(self.dir.name) / "live-usage-raw.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 50)

    def test_live_usage_view(self):
        self.store.add(sessions=2, seconds=150, tokens=50000)
        cfg = {"live": {"enabled": True, "daily_minutes": 30}, "gemini": {"reset_hour": 17}}
        v = live_usage(cfg, self.store)
        self.assertEqual((v["sessions"], v["minutes"], v["tokens"], v["limit_minutes"]), (2, 2.5, 50000, 30))
        self.assertEqual(v["limit_tpm"], 65000)
        self.assertIsNone(live_usage({"live": {"enabled": False}}, self.store))
        self.assertIsNone(live_usage({"live": {"enabled": True, "engine": "ray"}}, self.store))


if __name__ == "__main__":
    unittest.main()
