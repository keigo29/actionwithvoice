"""筋トレの予定：次の日とメニューを、計画・メニュー・記録から答える（2026-12-26）"""

import datetime as dt
import unittest

from ray import kintore, scenes, templates
from tests.test_actions import NOW, Base  # NOW は 2026-11-27（金）9:30

MENU = """# 筋トレメニュー
- 週3回。上半身・序 → 下半身・序 → 上半身・終 → 下半身・終 の順にまわす
- `- 種目名 2セット ／ 5回 60kg`

## 上半身 • 序
- ベンチプレス 2セット ／ 5回 67.5kg ／ 胸を重く
- 懸垂 2セット ／ 5〜8回 自重

## 上半身 • 終
- ベンチプレス 2セット ／ 5回 67.5kg
- ラットプルダウン 2セット ／ 6〜10回 60kg

## 下半身 • 序
- スクワット 2セット ／ 5〜8回 130kg
- 加重クランチ（体幹） 2セット ／ 8〜12回

## 下半身 • 終
- レッグプレス 2セット ／ 8〜12回 62.5kg

## 全身 • 100セット
- ベンチプレス 5セット ／ 10回 40kg
"""
PLAN = "# 計画\n## 週の形\n\n| 曜日 | 時間 |\n|---|---|\n| 水 | 18:45-19:45（仕事のあと） |\n| 金 | 18:45-19:45 |\n| 日 | 10:00-11:00 |\n\n## 調べたところ\n| 月 | 9:00 |\n"
HEAD = "date,start,session_id,effort,exercise,muscle_group,bodyweight,set_no,kind,weight_kg,reps\n"
OLD = "2026-11-20,19:00,a,,スクワット,下半身,0,1,normal,70,6\n2026-11-20,19:00,a,,スクワット,下半身,0,2,normal,90,5\n"
UPPER = "2026-11-25,19:00,b,,ベンチプレス,胸,0,1,normal,65,5\n2026-11-25,19:10,b,,懸垂,背中,0,1,normal,0,8\n"


class PlanMatchTest(unittest.TestCase):
    def test_phrases(self):
        for q, day in [("今日の筋トレ予定は?", "2026-11-27"), ("今日の筋トレ予定は", "2026-11-27"), ("明日の筋トレ予定は?", "2026-11-28"),
                       ("次の筋トレ予定は", ""), ("次の筋トレは？", ""), ("今日の筋トレメニューは？", "2026-11-27"), ("今日は筋トレするの?", "2026-11-27")]:
            t = templates.match(q, "/tmp", NOW)
            self.assertEqual((t.name, t.slots["date"]) if t else None, ("workout_plan", day), q)

    def test_others_are_left_alone(self):
        for q in ["今日の筋トレのログは?", "昨日の筋トレは？", "今日の予定は？", "今日のジムで何やった？", "筋トレのメニューを考えて", "筋トレの方針は？",
                  "筋トレの予定を入れて", "筋トレの予定は必要ない", "筋トレアプリのメニューは？", "今日の予定と筋トレは？"]:
            t = templates.match(q, "/tmp", NOW)
            self.assertNotEqual(t and t.name, "workout_plan", q)


class PlanTest(Base):
    def setUp(self):
        super().setUp()
        (self.root / "Data" / "kintore").mkdir(parents=True)
        (self.root / kintore.MENU).write_text(MENU, encoding="utf-8")
        (self.root / kintore.PLAN).write_text(PLAN, encoding="utf-8")
        self.sets(OLD + UPPER)

    def sets(self, rows):
        (self.root / kintore.SETS).write_text(HEAD + rows, encoding="utf-8")

    def test_today_is_a_gym_day(self):
        d = self.a.run("今日の筋トレ予定は?")
        sc = scenes.parse(d.text)
        self.assertEqual(sc[0].kind, "table")
        self.assertEqual(sc[0].params["rows"], [["スクワット", "2セット", "5〜8回 130kg", "90kg×5（11/20）"],
                                                ["加重クランチ（体幹）", "2セット", "8〜12回", "―"]])
        self.assertEqual(sc[0].speech, "今日の18時45分から、下半身の序です。種目は、スクワット、加重クランチです。")

    def test_rest_day_says_the_next_one(self):
        # 土曜。金曜（今日）もやるとして数えるので、日曜は、その次のメニュー
        self.assertIn("明日は筋トレの日ではありません。次は今日の18時45分からで、下半身の序です。", self.a.run("明日の筋トレ予定は?").text)
        self.assertIn("あさっての10時から、上半身の終です。", self.a.run("日曜の筋トレメニューは？").text)

    def test_next_after_done_today(self):
        self.sets(OLD + UPPER + "2026-11-27,8:00,c,,スクワット,下半身,0,1,normal,90,6\n")
        self.assertIn("今日の筋トレは、もう終わっています。次はあさっての10時からで、上半身の終です。", self.a.run("今日の筋トレ予定は?").text)
        self.assertIn("次の筋トレはあさっての10時からで、上半身の終です。", self.a.run("次の筋トレは？").text)

    def test_event_in_daily_comes_first(self):
        (self.root / "2026" / "11" / "28" / "デイリー.md").write_text("## 予定\n- 11:00 筋トレ\n", encoding="utf-8")
        self.assertIn("明日の11時から、上半身の終です。", self.a.run("明日の筋トレ予定は?").text)

    def test_bare_question_gives_plan_until_done_but_log_stays_log(self):
        self.assertIn("下半身の序です。", self.a.run("今日の筋トレは？").text)
        self.assertIn("記録はありません", self.a.run("今日の筋トレのログは？").text)

    def test_unknown_goes_to_ai(self):
        self.sets("2026-11-25,19:00,b,,水泳,その他,0,1,normal,0,5\n")
        self.assertIsNone(self.a.run("今日の筋トレ予定は?"))  # どのメニューか分からない
        (self.root / kintore.PLAN).unlink()
        self.assertIsNone(self.a.run("今日の筋トレ予定は?"))

    def test_no_day_repeats_menu_in_order(self):
        p = kintore.plan(self.root, dt.date(2026, 12, 2), NOW.date(), [])  # 金・日のあとの水曜
        self.assertEqual((p["menu"], p["between"]), ("下半身 • 終", 2))


if __name__ == "__main__":
    unittest.main()
