"""今日の服の提案（outfit.py）：台帳と 👍/👎 と天気から選ぶ。Mac の中だけで、Claude は呼ばない"""

import copy
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from ray import actions, config, outfit

LEDGER = """# クローゼット

## アウター
| 番号 | 名前 | 色 | 季節 |
|---|---|---|---|
| outer-001 | ダウン | 黒 | 冬 |
| outer-002 | トレンチ | ベージュ | 春秋 |

## トップス
| 番号 | 名前 | 色 | 季節 |
|---|---|---|---|
| top-001 | ニット | 白 | 秋冬 |
| top-002 | パーカー | 灰 | 通年 |
| top-003 | Tシャツ | 白 | 夏 |

## ボトムス
| 番号 | 名前 | 色 | 季節 |
|---|---|---|---|
| bottom-001 | デニム | 青 | |
| bottom-002 | スラックス | 黒 | |

## 自分の写真
| me-001 | 正面 | | |
"""


def write(root: Path, revs: list[dict]) -> None:
    (root / "Notes").mkdir(parents=True, exist_ok=True)
    (root / "Notes" / "クローゼット.md").write_text(LEDGER, encoding="utf-8")
    (root / "Data" / "closet").mkdir(parents=True, exist_ok=True)
    (root / "Data" / "closet" / "reviews.json").write_text(json.dumps({"reviews": revs}), encoding="utf-8")


def rev(d, items, vote):
    return {"id": f"r-{d}-{'-'.join(items)}", "date": d, "source": "today", "items": items, "vote": vote}


WINTER = dt.date(2026, 12, 14)


class SuggestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_ledger_skips_photos_and_reads_slots(self):
        write(self.root, [])
        items = outfit.ledger(self.root)
        self.assertEqual(items["outer-002"]["season"], "春秋")
        self.assertEqual(items["top-002"]["slot"], "top")
        self.assertNotIn("me-001", items)

    def test_liked_pair_wins_and_season_and_outer(self):
        write(self.root, [rev("2026-12-01", ["outer-001", "top-001", "bottom-002"], 1),
                          rev("2026-12-02", ["top-002", "bottom-001"], -1),
                          rev("2026-07-01", ["top-003", "bottom-001"], 1)])
        got = outfit.suggest(self.root, WINTER, max_temp=9)
        self.assertEqual(got["items"], ["outer-001", "top-001", "bottom-002"])
        self.assertTrue(got["liked_pair"])
        self.assertNotIn("top-003", got["items"])  # 夏の服は冬に選ばない

    def test_no_outer_when_warm(self):
        write(self.root, [rev("2026-12-01", ["outer-001", "top-001", "bottom-002"], 1)])
        got = outfit.suggest(self.root, WINTER, max_temp=22)
        self.assertFalse(got["outer"])
        self.assertEqual(got["items"], ["top-001", "bottom-002"])

    def test_recently_worn_steps_back(self):
        write(self.root, [rev("2026-11-20", ["top-001", "bottom-002"], 1),
                          rev("2026-11-21", ["top-002", "bottom-002"], 1),
                          rev("2026-12-13", ["top-001", "bottom-001"], 1)])  # きのう着た
        got = outfit.suggest(self.root, WINTER, max_temp=22)
        self.assertEqual(got["items"], ["top-002", "bottom-002"])

    def test_nothing_without_likes_or_ledger(self):
        self.assertIsNone(outfit.suggest(self.root, WINTER, 10))
        write(self.root, [rev("2026-12-01", ["top-001", "bottom-001"], -1)])
        self.assertIsNone(outfit.suggest(self.root, WINTER, 10))

    def test_broken_reviews_are_skipped(self):
        write(self.root, [])
        (self.root / "Data" / "closet" / "reviews.json").write_text(json.dumps({"reviews": [
            {"date": "昨日", "items": ["top-001"], "vote": 1}, {"date": "2026-12-01", "items": "top-001", "vote": 1},
            {"date": "2026-12-01", "items": ["top-001", "bottom-001"], "vote": 5},
            rev("2026-12-01", ["top-002", "bottom-001"], 1)]}), encoding="utf-8")
        self.assertEqual(len(outfit.reviews(self.root)), 1)
        (self.root / "Data" / "closet" / "reviews.json").write_text("{壊れた", encoding="utf-8")
        self.assertEqual(outfit.reviews(self.root), [])


class VoiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = copy.deepcopy(config.load("/nonexistent.toml"))
        self.cfg["cmd_dir"] = str(self.root)
        self.pulled = []
        self.a = actions.Actions(self.cfg, now=lambda: dt.datetime(2026, 12, 14, 8, 0, tzinfo=dt.timezone.utc),
                                 pull=self.pulled.append, push=lambda *a: None)

    def test_words(self):
        for t in ["今日何着よう？", "明日何着ていけばいい", "服選んで", "コーデ考えて", "今日の服どうしよう"]:
            self.assertTrue(outfit.wanted(t), t)
        for t in ["服の洗い方は？", "コーデュロイって何", "着物の歴史"]:
            self.assertFalse(outfit.wanted(t), t)

    def test_answers_without_claude_and_shows_a_table(self):
        write(self.root, [rev("2026-12-01", ["outer-001", "top-001", "bottom-002"], 1)])
        weather = lambda cfg, p: {"max": 8, "min": 2}  # noqa: E731
        text = outfit.spoken(self.cfg, WINTER, weather=weather)
        self.assertTrue(text.startswith("@画面 table "))
        self.assertIn("今日は最高8度なので、黒のダウンに、白のニットに、黒のスラックスがおすすめです。", text)
        self.assertIn("前にいいねを付けた組み合わせです", text)
        self.assertNotIn("👍", text.split("\n", 1)[1])  # 読み上げに絵文字を入れない

    def test_actions_route(self):
        self.assertIsNone(self.a.run("今日何着よう？"))  # 台帳が無ければ、ほかの頼みと同じ
        write(self.root, [rev("2026-12-01", ["top-001", "bottom-002"], 1)])
        import unittest.mock as m
        with m.patch("ray.outfit.max_temp_today", return_value=20.0):
            done = self.a.run("明日何着よう？")
        self.assertEqual(done.log, {"name": "outfit"})
        self.assertIn("明日は最高20度", done.text)
        self.assertEqual(self.pulled, [self.root])
        self.cfg["outfit"]["enabled"] = False
        self.assertIsNone(self.a.run("今日何着よう？"))

    def test_no_likes_yet(self):
        write(self.root, [])
        self.assertIn("いいねがいります", outfit.spoken(self.cfg, WINTER, weather=lambda c, p: {}))


if __name__ == "__main__":
    unittest.main()
