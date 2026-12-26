"""その日の筋トレの記録：Ray が自分で読んで、表とグラフをつけて答える（2026-12-15）

前は Codex が答えていて、画面がつかず、種目も抜けていた（4種目のうち2つだけ言った）。"""
import json
import unittest

from ray import scenes, templates, visuals
from tests.test_actions import NOW, Base

CSV = """date,start,session_id,effort,exercise,muscle_group,bodyweight,set_no,kind,weight_kg,reps,rir,assisted,e1rm_kg,volume_kg,note
2026-11-20,19:00,a,,スクワット,下半身,0,1,normal,60,8,,0,76,480,
2026-11-27,19:00,b,,スクワット,下半身,0,1,warmup,40,10,,0,53,400,
2026-11-27,19:00,b,,スクワット,下半身,0,1,normal,70,6,,0,84,420,
2026-11-27,19:00,b,,スクワット,下半身,0,2,normal,70,6,,0,84,420,
2026-11-27,19:10,b,,レッグプレス,下半身,0,1,normal,42.5,7,,0,52.4,297.5,
2026-11-27,19:20,b,,懸垂,背中,0,1,normal,0,8,,0,0,0,
"""


class MatchTest(unittest.TestCase):
    def test_asks_about_one_day(self):
        for q, day in [("今日の筋トレのログは?", "2026-11-27"), ("昨日の筋トレは？", "2026-11-26"),
                       ("今日の筋トレ", "2026-11-27"), ("今日のジムで何やった？", "2026-11-27")]:
            t = templates.match(q, "/tmp", NOW)
            self.assertEqual((t.name, t.slots["date"]) if t else None, ("workout", day), q)

    def test_advice_and_writing_go_to_the_ai(self):
        for q in ["11月の筋トレの報告とアドバイスをして", "筋トレを記録して", "今月の筋トレの推移", "筋トレのメニューを考えて",
                  "筋トレの記録をグラフで詳しく見せて"]:
            t = templates.match(q, "/tmp", NOW)
            self.assertNotEqual(t and t.name, "workout", q)


class WorkoutTest(Base):
    def setUp(self):
        super().setUp()
        (self.root / "Data" / "kintore").mkdir(parents=True)
        (self.root / "Data" / "kintore" / "sets.csv").write_text(CSV, encoding="utf-8")

    def test_today_has_table_and_chart(self):
        d = self.a.run("今日の筋トレのログは?")
        self.assertEqual(d.log["name"], "workout")
        sc = scenes.parse(d.text)
        self.assertEqual([s.kind for s in sc], ["table", "workout"])
        rows = sc[0].params["rows"]
        self.assertEqual([r[0] for r in rows], ["スクワット", "レッグプレス", "懸垂"])  # 全部の種目。ウォームアップは数えない
        self.assertEqual(rows[0][1], "70×6・70×6")
        self.assertIn("3つの種目、4セット", sc[0].speech)
        self.assertIn("レッグプレスは42.5キロ", sc[0].speech)
        self.assertIn("懸垂は自重", sc[0].speech)
        self.assertEqual(sc[1].params["exercises"], ["スクワット", "レッグプレス", "懸垂"])

    def test_chart_shows_only_that_days_exercises(self):
        v = visuals.workout(self.root, {"exercises": ["レッグプレス"], "days": 3650})
        self.assertEqual([s["name"] for s in v["series"]], ["レッグプレス"])

    def test_no_record_says_the_one_before(self):
        d = self.a.run("昨日の筋トレは？")
        self.assertEqual(d.text, "昨日の筋トレの記録はありません。その前の記録は11月20日（金）です。")


if __name__ == "__main__":
    unittest.main()


class DataAnswerTest(Base):
    """天気・家計・やことも、Ray が自分で答える（2026-12-15）"""

    def test_phrases(self):
        cases = {"明日の天気は？": "weather", "今日何時に雨がやむの?": "weather", "11月の収支報告を詳しく": "money",
                 "今月の家計はどう？": "money", "今日やることは": "todolist", "今週のやることリストを教えて": "todolist"}
        for q, name in cases.items():
            t = templates.match(q, "/tmp", NOW)
            self.assertEqual(t and t.name, name, q)
        self.assertEqual(templates.match("今週の天気は", "/tmp", NOW).slots["days"], 7)
        self.assertEqual(templates.match("週刊天気予報を出して", "/tmp", NOW).slots["days"], 7)
        for q in ["来週の天気は", "今日の予定と天気は?", "この天気オフを読み上げられるようにするにはどうすればいいの",
                  "収支報告の質が落ちている理由を説明して", "支出を記録して", "それを実現するための残タスクは？", "節約のアドバイスをして"]:
            t = templates.match(q, "/tmp", NOW)
            self.assertNotIn(t and t.name, ("weather", "money", "todolist", "schedule"), q)
        self.assertEqual(templates.match("11月の収支報告をして", "/tmp", NOW).slots["month"], "2026-11")
        self.assertEqual(templates.match("先月の家計は？", "/tmp", NOW).slots["month"], "2026-10")

    def test_weather_answer(self):
        from unittest import mock
        hours = [{"time": f"{h:02d}:00", "temp": 5 + h // 3, "pop": 80 if 9 <= h <= 13 else 10, "sky": "雨" if 9 <= h <= 13 else "くもり"}
                 for h in range(24)]
        w = {"place": "横浜", "date": "2026-11-27", "hours": hours, "max": 12, "min": 5, "pop": 80}
        with mock.patch("ray.visuals.weather", return_value=w):
            d = self.a.run("今日何時に雨がやむの?")
        self.assertTrue(d.text.startswith("@画面 weather"))
        self.assertIn("雨の確率が下がるのは14時ごろです。", d.text)
        week = {"place": "横浜", "date": "2026-11-27", "days": [
            {"date": f"2026-11-{27 + i}", "dow": "金土日月"[i], "sky": "雨" if i == 1 else "晴れ", "max": 10 + i, "min": 3, "pop": 70 if i == 1 else 0}
            for i in range(3)]}
        with mock.patch("ray.visuals.weather", return_value=week):
            d = self.a.run("今週の天気は")
        self.assertIn("最高は10度から12度です。雨の確率が高いのは明日です。", d.text)
        with mock.patch("ray.visuals.weather", return_value={"error": "ネットなし"}):
            self.assertIsNone(self.a.run("明日の天気は？"))  # 取れなければ AI に任せる

    def test_money_answer(self):
        (self.root / "Data").mkdir(exist_ok=True)
        (self.root / "Data" / "kakei.json").write_text(json.dumps({"txs": [
            {"date": "2026-11-03", "type": "expense", "amount": 3000, "category": "food"},
            {"date": "2026-11-05", "type": "expense", "amount": 1000, "category": "daily"},
            {"date": "2026-11-25", "type": "income", "amount": 200000, "category": "salary"},
            {"date": "2026-10-03", "type": "expense", "amount": 1000, "category": "food"}]}), encoding="utf-8")
        d = self.a.run("今月の収支報告を詳しく")
        sc = scenes.parse(d.text)
        self.assertEqual([s.kind for s in sc], ["kakei"])
        self.assertTrue(sc[0].params.get("compare"))
        self.assertIn("支出が4000円、収入が200000円", sc[0].speech)
        self.assertIn("10月より3000円多い", sc[0].speech)
        k = visuals.kakei(self.root, {"month": "2026-11", "compare": True})
        self.assertEqual(k["prev"]["expense"], 1000)

    def test_todolist_answer(self):
        import datetime as dt
        from ray import visuals
        t = visuals.today()  # やることの期限は、本当の今日から数える
        d = lambda n: (t + dt.timedelta(days=n)).isoformat()  # noqa: E731
        (self.root / "Inbox.md").write_text(f"- [ ] 古い 📅 {d(-7)}\n- [ ] 今日の 📅 {d(0)}\n- [ ] 来週の 📅 {d(5)}\n- [ ] 期限なし\n",
                                            encoding="utf-8")
        d = self.a.run("今日やることは")
        self.assertIn("今日までのやることは2つです。そのうち1つは期限を過ぎています。古い、今日のです。", d.text)
        d = self.a.run("今週のやることリストを教えて")
        self.assertIn("3つ", d.text)
