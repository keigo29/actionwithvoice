import datetime as dt
import tempfile
import unittest
from pathlib import Path

from ray import meals, templates
from ray.actions import Actions
from tests.test_ray import cfg

LOG = """# 食事ログ

## 運用ルール

- 目安（2026-12-14〜筋肥大期）：1日約2,150kcal、たんぱく質130〜150g、脂質50〜70g、炭水化物約260g
- ~~旧目安（減量期）：通常日 約1,460kcal、たんぱく質110g以上~~

## 2026-12-14週（12/14〜12/20）

| 日付 | 合計kcal | たんぱく質 | 重い食事 | メモ |
|---|---|---|---|---|
| 12/14（月） | | | | 筋肥大期開始。朝：なし（予定：昼・夜は胸肉中心） |
| 12/15（火） | 約1,800 | 約120g | 0 | 朝：謎の定食 |

## 2026-12-21週（12/21〜12/27）

| 日付 | 合計kcal | たんぱく質 | 重い食事 | メモ |
|---|---|---|---|---|
| 2026-12-21（月） | | | | 胸肉300g、レトルトカレー1食分、ご飯300g、謎のスープ。昼のご飯300gは仮定として申告 |
"""
NOW = dt.datetime(2026, 12, 21, 21, 0, tzinfo=templates.JST)


class MealsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "Notes").mkdir()
        (self.root / "Notes" / "食事ログ.md").write_text(LOG, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_target_skips_old_rule(self):
        self.assertEqual(meals.target(LOG), {"kcal": 2150, "protein": (130, 150), "fat": (50, 70), "carbs": (260, 260)})

    def test_counts_today_from_memo(self):
        said, log = meals.answer(self.root, NOW.date(), NOW.date())
        self.assertEqual(log["items"], ["胸肉300g", "レトルトカレー1食分", "ご飯300g"])  # 仮定の文は数えない
        self.assertEqual(log["unknown"], ["謎のスープ"])
        self.assertEqual(log["kcal"], 945)  # 胸肉 315 ＋ カレー 162 ＋ ご飯 468
        self.assertIn("今日の残りは、約1,200キロカロリーです。", said)
        self.assertIn("胸肉300グラム", said)
        self.assertIn("謎のスープは、量やカロリーが分からないので数えていません。", said)
        self.assertTrue(said.startswith("@画面 table "))

    def test_uses_written_total(self):
        said, log = meals.answer(self.root, dt.date(2026, 12, 15), NOW.date())
        self.assertTrue(log["from_table"])
        self.assertIn("12月15日は約1,800キロカロリーでした。目安より約350キロカロリー少なめです。", said)
        self.assertNotIn("謎の定食", said)

    def test_empty_day(self):
        said, _ = meals.answer(self.root, dt.date(2026, 12, 14), NOW.date())
        self.assertEqual(said, "12月14日の食事は、まだ食事ログに記録されていません。目安は1日約2,150キロカロリーです。")

    def test_amounts(self):
        got, _ = meals.items("朝：卵3個・納豆1パック、夜：ご飯一膳＋サラダチキン")
        self.assertEqual([(i.name, i.grams) for i in got],
                         [("卵3個", 150), ("納豆1パック", 45), ("ご飯一膳", 150), ("サラダチキン", 110)])

    def test_no_log_goes_to_ai(self):
        (self.root / "Notes" / "食事ログ.md").unlink()
        self.assertIsNone(meals.answer(self.root, NOW.date(), NOW.date()))

    def test_ray_answers_by_itself(self):
        c = cfg()
        c["cmd_dir"] = str(self.root)
        c["actions"]["enabled"] = True
        a = Actions(c, now=lambda: NOW, pull=lambda r: None, push=lambda *x: None)
        done = a.run("俺が今摂取できる残りの摂取カロリーはお疲れやっほー")
        self.assertEqual(done.log["name"], "meals")
        self.assertIn("約1,200キロカロリー", done.text)


class MealTemplateTest(unittest.TestCase):
    def name(self, text):
        t = templates.match(text, "/nonexistent", NOW)
        return t.name if t else None

    def test_report_is_not_question(self):
        self.assertEqual(self.name("すでに胸肉300g食べた"), "meal_log")  # 食べた報告は記録へ（残りも一緒に答える）

    def test_asks(self):
        for q in ("今日摂取していい残りのカロリーと栄養素は", "あと何カロリー食べられる？", "たんぱく質足りてる？", "昨日のカロリーは？"):
            self.assertEqual(self.name(q), "meals", q)

    def test_not_asks(self):
        for q in ("今日すでにレトルトカレー1食分とご飯300g、昼に300g食べたとして、残りご飯どのくらい食べていい?",
                  "カロリー計算の方法を教えて", "今週のカロリーは？", "明日のカロリーは？"):
            self.assertIsNone(self.name(q), q)


if __name__ == "__main__":
    unittest.main()


class MealReportTest(unittest.TestCase):
    def rep(self, text):
        r = meals.report(text, NOW.date())
        return (r.day.day, r.meal, r.items) if r else None

    def test_reports(self):
        self.assertEqual(self.rep("朝のご飯200gも記録しといて"), (21, "朝", ["ご飯200g"]))
        self.assertEqual(self.rep("すでに胸肉300g食べた"), (21, "", ["胸肉300g"]))
        self.assertEqual(self.rep("昼にラーメンと餃子食べた"), (21, "昼", ["ラーメン", "餃子"]))
        self.assertEqual(self.rep("朝ごはんに卵2個と納豆食べました"), (21, "朝", ["卵2個", "納豆"]))
        self.assertEqual(self.rep("昨日の夜はカレー食べた"), (20, "夜", ["カレー"]))
        self.assertEqual(self.rep("ご飯300グラム記録して"), (21, "", ["ご飯300g"]))
        self.assertEqual(self.rep("プロテイン飲んだ"), (21, "", ["プロテイン"]))

    def test_not_reports(self):
        for q in ("この食事記録を記録できる?", "朝のご飯200gを記録しておいた?", "薬飲んだ", "体重を記録して", "ラーメン食べたい",
                  "食べたけど", "胸肉食べた方がいい？", "今日すでにご飯300g食べたとして、残りどのくらい"):
            self.assertIsNone(meals.report(q, NOW.date()), q)

    def test_counts_only_plain_items(self):
        got, unknown = meals.items("ご飯茶碗1杯、とんかつとご飯、胸肉皮なし200g、朝：なし")
        self.assertEqual([(i.name, i.grams) for i in got], [("ご飯茶碗1杯", 150), ("胸肉皮なし200g", 200)])
        self.assertEqual(unknown, ["とんかつとご飯"])  # ご飯だけ数えると少なく出る


class MealWriteTest(unittest.TestCase):
    def test_fills_total_when_all_counted(self):
        new, line, old = meals.write(LOG, meals.Report(NOW.date(), "朝", ["ご飯200g"]))
        self.assertTrue(old.startswith("| 2026-12-21（月） | | | |"))
        self.assertEqual(line, "| 2026-12-21（月） |  |  |  | 胸肉300g、レトルトカレー1食分、ご飯300g、謎のスープ。昼のご飯300gは仮定として申告。朝：ご飯200g |")
        self.assertIn(line, new)  # 謎のスープがあるので、合計は空のまま

    def test_adds_to_written_total(self):
        new, line, _ = meals.write(LOG, meals.Report(dt.date(2026, 12, 15), "夜", ["卵2個", "ラーメン"]))
        self.assertEqual(line, "| 12/15（火） | 約1,942（ラーメンは含まない） | 約132g | 0 | 朝：謎の定食。夜：卵2個・ラーメン |")

    def test_new_row_and_week(self):
        new, line, old = meals.write(LOG, meals.Report(dt.date(2026, 12, 23), "", ["卵1個"]))
        self.assertIsNone(old)
        self.assertEqual(line, "| 12/23（水） | 約71 | 約6g |  | 卵1個 |")
        self.assertLess(new.index("2026-12-21（月）"), new.index(line))
        new, block, old = meals.write(LOG, meals.Report(dt.date(2026, 12, 29), "朝", ["卵1個"]))
        self.assertIsNone(old)
        self.assertIn("## 2026-12-28週（12/28〜01/03）", block)
        self.assertIn("| 12/29（火） | 約71 | 約6g |  | 朝：卵1個 |", block)
        self.assertTrue(new.endswith("| 01/03（日） | | | | |\n"))


class MealActionTest(MealsTest):
    def actions(self):
        c = cfg()
        c["cmd_dir"] = str(self.root)
        c["actions"]["enabled"] = True
        self.pushed = []
        return Actions(c, now=lambda: NOW, pull=lambda r: None, push=lambda c, p, m: self.pushed.append(m))

    def test_record_then_undo(self):
        a = self.actions()
        before = (self.root / "Notes" / "食事ログ.md").read_text(encoding="utf-8")
        done = a.run("朝のご飯200gも記録しといて")
        self.assertEqual(done.log["name"], "meal_log")
        self.assertIn("食事ログに、朝のご飯200グラムを書きました。今日の残りは", done.text)
        self.assertIn("朝：ご飯200g", (self.root / "Notes" / "食事ログ.md").read_text(encoding="utf-8"))
        self.assertEqual(self.pushed, ["Ray：食事ログ 2026-12-21 ご飯200g"])
        self.assertEqual(a.run("取り消して").text, "さっき書いたところを元に戻しました。")
        self.assertEqual((self.root / "Notes" / "食事ログ.md").read_text(encoding="utf-8"), before)

    def test_already_written(self):
        a = self.actions()
        done = a.run("すでに胸肉300g食べた")
        self.assertEqual(done.log["skipped"], "already")
        self.assertIn("胸肉300グラムは、もう食事ログに書いてあります", done.text)
        self.assertEqual(a.run("また胸肉300g食べた").log["name"], "meal_log")
