"""カメラモード：Gemini の枠と Mac の枠のずれを測る記録（boxes.py）"""

import tempfile
import unittest
from pathlib import Path

import io
import json
import urllib.error

from ray import boxes, live


def row(g, t, cls="cup", name="cup"):
    return {"label": "コップ", "cls": cls, "gemini": g, "video": [1280, 720], "sent": [768, 432],
            "mirror": True, "age_ms": 1200, "snapped": False, "at_send": [{"name": name, "box": t}], "now": []}


class BoxesTest(unittest.TestCase):
    def test_save_and_load(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "b.jsonl"
            self.assertTrue(boxes.save(row([100, 100, 200, 200], [90, 100, 190, 200]), p)["ok"])
            self.assertFalse(boxes.save({"gemini": [1, 2]}, p)["ok"])
            self.assertEqual(len(boxes.load(p)), 1)

    def test_pair_by_name_then_overlap(self):
        p = boxes.pair(row([150, 100, 250, 200], [100, 100, 200, 200]))
        self.assertEqual((p["how"], p["dy"], p["dx"]), ("名前", 50, 0))
        self.assertEqual(boxes.pair(row([150, 100, 250, 200], [100, 100, 200, 200], cls="", name="bowl"))["how"], "重なり")
        self.assertIsNone(boxes.pair(row([800, 800, 900, 900], [0, 0, 50, 50], cls="", name="bowl")))

    def test_report_constant_shift(self):
        rows = [row([y + 40, 100, y + 140, 200], [y, 100, y + 100, 200]) for y in (50, 300, 450, 700, 850)]
        out = boxes.report(rows)
        self.assertIn("縦 +40", out)
        self.assertIn("+0.00×", out)

    def test_report_toward_center(self):
        # 上の物ほど下に、下の物ほど上に（真ん中へ寄る）：傾きが負
        rows = [row([y + (500 - y) * .3, 100, y + 100 + (500 - y) * .3, 200], [y, 100, y + 100, 200]) for y in (50, 300, 700, 850)]
        self.assertIn("-0.30×", boxes.report(rows))

    def test_report_counts_repeats(self):
        rows = [row([100, 100, 200, 200], [500, 500, 600, 600], cls="", name="bowl")] * 3
        self.assertIn("くり返した回数：2", boxes.report(rows))

    def test_report_all_splits_sources(self):
        live = row([140, 100, 240, 200], [100, 100, 200, 200])
        loc = dict(row([100, 100, 200, 200], [0, 0, 1, 1]), source="locate", now=[{"name": "cup", "box": [100, 100, 200, 200]}])
        out = boxes.report_all([live, loc])
        self.assertIn("■ Gemini Live の枠", out)
        self.assertIn("■ 取り直した枠", out)
        self.assertIn("縦 +40", out)
        self.assertIn("縦 +0", out)

    def test_report_empty(self):
        self.assertIn("まだありません", boxes.report([]))


class LocateTest(unittest.TestCase):
    def reply(self, text):
        def urlopen(req, timeout=0):
            self.sent = json.loads(req.data)
            body = {"candidates": [{"content": {"parts": [{"text": text}]}}]}
            return io.BytesIO(json.dumps(body).encode())
        return urlopen

    def test_locate_reads_box(self):
        b = live.locate("k", "aW1n", "コップ", [1, 2, 3, 4], urlopen=self.reply('{"box_2d": [100, 200, 300, 400]}'))
        self.assertEqual(b, [100, 200, 300, 400])
        prompt = self.sent["contents"][0]["parts"][1]["text"]
        self.assertIn("コップ", prompt)
        self.assertNotIn("[1, 2, 3, 4]", prompt)  # Live の枠は渡さない（写して返すことがあった）

    def test_locate_picks_nearest_to_hint(self):
        reply = self.reply('[{"box_2d": [0, 0, 100, 100]}, {"box_2d": [800, 800, 900, 900]}]')
        self.assertEqual(live.locate("k", "x", "a", [780, 780, 880, 880], urlopen=reply), [800, 800, 900, 900])
        self.assertEqual(live.locate("k", "x", "a", None, urlopen=reply), [0, 0, 100, 100])

    def test_locate_list_and_clamp(self):
        self.assertEqual(live.locate("k", "x", "a", urlopen=self.reply('[{"box_2d": [-5, 0, 1200, 500]}]')), [0, 0, 1000, 500])

    def test_locate_bare_lists(self):
        self.assertEqual(live.locate("k", "x", "a", urlopen=self.reply('[[100, 200, 300, 400]]')), [100, 200, 300, 400])

    def test_locate_keeps_raw_answer(self):
        raw = []
        live.locate("k", "x", "a", urlopen=self.reply('[]'), raw=raw)
        self.assertEqual(raw, ["[]"])

    def test_locate_not_found(self):
        self.assertEqual(live.locate("k", "x", "a", urlopen=self.reply('[]')), [])
        self.assertEqual(live.locate("k", "x", "a", urlopen=self.reply('{"box_2d": [300, 0, 100, 10]}')), [])


class FakeGemini:
    """ふつうの Ray の GeminiBrain の代わり（spend・hit_limit だけ）"""

    def __init__(self, left=2, model="gemini-flash-lite-latest"):
        self.left, self.c, self.spent, self.limited = left, {"model": model}, [], False

    def spend(self, model=""):
        self.spent.append(model)
        if self.left <= 0:
            return False
        self.left -= 1
        return True

    def hit_limit(self):
        self.limited = True


class DeskLocateTest(unittest.TestCase):
    def setUp(self):
        from ray.ui import StateHub
        from tests.test_live import FakeSpeaker, live_cfg
        self.tmp = tempfile.TemporaryDirectory()
        self.code = None

        def urlopen(req, timeout=0):
            if self.code:
                raise urllib.error.HTTPError(req.full_url, self.code, "err", {}, None)
            body = {"candidates": [{"content": {"parts": [{"text": '[{"box_2d": [100, 200, 300, 400]}]'}]}}]}
            return io.BytesIO(json.dumps(body).encode())

        self.desk = live.LiveDesk(live_cfg(self.tmp.name), StateHub(), FakeSpeaker(), urlopen=urlopen, env={})
        self.desk.active = True
        self.gem = FakeGemini(left=1)
        self.desk.gemini = self.gem

    def tearDown(self):
        self.tmp.cleanup()

    def ask(self):
        return self.desk.handle("locate", {"label": "コップ", "image": "aW1n"})

    def test_counts_on_gemini_quota_and_stops_when_used_up(self):
        self.assertEqual(self.ask(), {"ok": True, "box": [100, 200, 300, 400]})
        self.assertEqual(self.gem.spent, ["gemini-flash-lite-latest"])
        d = self.ask()
        self.assertFalse(d["ok"])
        self.assertIn("使い切りました", d["error"])

    def test_429_marks_gemini_limit(self):
        self.code = 429
        self.assertFalse(self.ask()["ok"])
        self.assertTrue(self.gem.limited)


class GeminiSpendTest(unittest.TestCase):
    def test_spend_counts_and_skips_other_models(self):
        from tests.test_local import gemini
        g = gemini()
        g.c["daily_limit"] = 1
        self.assertTrue(g.spend("some-other-model"))
        self.assertEqual(g.count, 0)
        self.assertTrue(g.spend(g.c["model"]))
        self.assertEqual(g.count, 1)
        self.assertFalse(g.spend(g.c["model"]))
        g.hit_limit()
        self.assertFalse(g.available())


if __name__ == "__main__":
    unittest.main()
