"""Kaggle の新しいコンペを朝のまとめで知らせる（kagglenews.py）"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import kagglenews, kagglerun, kagglevoice
from tests.test_intent import make_cfg


def listing(*slugs, token=True):
    rows = [{"ref": f"https://www.kaggle.com/competitions/{s}", "deadline": "2027-03-01T23:59:00",
             "category": "Featured", "reward": "$50,000", "teamCount": 3, "userHasEntered": False} for s in slugs]
    return ("Next Page Token = abc\n" if token else "") + json.dumps(rows)


class NewsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_cfg(Path(tmp.name))
        self.cfg["kaggle"] = {"username": "me", "compe_words": ["speech"]}
        self.out = listing("old-asr")
        self.calls = []

        def kaggle(args, run=None, timeout=300):
            self.calls.append(args)
            if isinstance(self.out, Exception):
                raise self.out
            return self.out
        p = mock.patch("ray.kagglerun.kaggle", side_effect=kaggle)
        p.start()
        self.addCleanup(p.stop)

    def test_parse_is_strict(self):
        got = kagglenews.parse_list(listing("abc-def", token=True))
        self.assertEqual(got[0]["slug"], "abc-def")
        self.assertEqual(got[0]["deadline"], "2027-03-01")
        bad = json.dumps([{"ref": "https://evil.example/<script>"}, {"ref": "../../etc"}, "x", {"ref": "ok-one"}])
        self.assertEqual([c["slug"] for c in kagglenews.parse_list(bad)], ["ok-one"])
        self.assertEqual(kagglenews.parse_list("No competitions found"), [])
        self.assertEqual(kagglenews.parse_list("[壊れた"), [])

    def test_first_day_is_quiet_then_only_new_once_a_day(self):
        self.assertEqual(kagglenews.check(self.cfg, "2026-12-14"), [])  # はじめては黙って覚える
        self.assertEqual(self.calls[0][:4], ["competitions", "list", "-s", "speech"])
        self.out = listing("new-wake-word", "old-asr")
        self.assertEqual(kagglenews.check(self.cfg, "2026-12-14"), [])  # 同じ日は探さない
        got = kagglenews.check(self.cfg, "2026-12-15")
        self.assertEqual([c["slug"] for c in got], ["new-wake-word"])
        self.assertEqual(kagglenews.check(self.cfg, "2026-12-16"), [])  # 1回知らせたら言わない
        text = kagglenews.spoken(got)
        self.assertIn("新しいコンペが1件", text)
        self.assertIn("new wake word", text)
        self.assertIn("締め切りは3月1日", text)

    def test_failure_does_not_mark_the_day(self):
        kagglenews.check(self.cfg, "2026-12-14")
        self.out = kagglerun.KaggleError("ネットにつながりません")
        self.assertEqual(kagglenews.check(self.cfg, "2026-12-15"), [])
        self.out = listing("later-one", "old-asr")
        self.assertEqual([c["slug"] for c in kagglenews.check(self.cfg, "2026-12-15")], ["later-one"])

    def test_off(self):
        self.cfg["kaggle"]["compe"] = False
        self.assertEqual(kagglenews.check(self.cfg, "2026-12-14"), [])
        self.assertEqual(self.calls, [])

    def test_many_are_shortened(self):
        text = kagglenews.spoken([{"slug": f"c-{i}", "deadline": ""} for i in range(4)])
        self.assertIn("4件", text)
        self.assertIn("ほか2件", text)
        self.assertNotIn("c 3", text)

    def test_voice_and_brief(self):
        v = kagglevoice.KaggleVoice(self.cfg, start=lambda fn: None)
        self.assertIn("old asr", v.handle("Kaggleの新しいコンペある？"))
        self.assertIsNone(v.handle("会社のコンペの資料を作って"))
        self.assertEqual(v.compe_news("2026-12-14"), "")
        self.out = listing("brand-new", "old-asr")
        self.assertIn("brand new", v.compe_news("2026-12-15"))
        self.out = RuntimeError("壊れた")
        self.assertEqual(v.compe_news("2026-12-16"), "")  # まとめは止めない


if __name__ == "__main__":
    unittest.main()
