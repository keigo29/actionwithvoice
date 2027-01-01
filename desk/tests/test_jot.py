"""予定・その日のメモを足す頼み（ray/jot.py）：AI は分けるだけ、確かめて書くのは Ray"""
import datetime as dt
import json
import unittest

from ray import jot
from ray.templates import JST
from tests.test_bodylog import Free
from tests.test_routine import Base

NOW = dt.datetime(2026, 11, 27, 12, 0, tzinfo=JST)  # 金曜


def ev(date, time, text, **kw):
    return {"do": "event", "date": date, "time": time, "text": text, **kw}


def memo(text, date=None):
    return {"do": "memo", "date": date, "text": text}


class WantedTest(unittest.TestCase):
    def test_takes(self):
        for t in ("あしたの午後3時に歯医者の予定を入れて", "28日の18時からジムって入れといて", "鍵は引き出しの中ってメモしといて",
                  "メモして、駐輪場は月2400円", "散歩したら頭がすっきりした。観察としてデイリーに書いて", "予定に追加して、あした10時に会議"):
            self.assertTrue(jot.wanted(t), t)

    def test_leaves(self):
        for t in ("今日の予定は？", "メモして", "これをメモしておいて", "さっきの話をメモしといて", "あしたの予定を16時に変更して", "予定を消して",
                  "やることに牛乳を追加して", "3時に起こして、アラームを入れて", "18時にレストランの予約を入れて", "気分は4って記録して",
                  "メモを見せて", "作ってマークダウンに入れてメモっといて", "観察の3行をデイリーに書いて", "3時寝て9時に起きたわって記録して", "引っ越しプロジェクトに予定を追加して", "レイのコードに予定の機能を追加して", "あ" * 190 + "ってメモしておいてください"):
            self.assertFalse(jot.wanted(t), t)

    def test_secrets_are_never_sent(self):
        for t in ("ワイファイのパスワードは abc123 ってメモして", "電話は 090-1234-5678 ってメモして", "taro@example.com ってメモして",
                  "心拍は72だったってメモして"):
            self.assertFalse(jot.wanted(t), t)


class CheckTest(unittest.TestCase):
    def check(self, text, *items, now=NOW):
        return jot.check(list(items), text, now)

    def sure(self, text, *items, now=NOW):
        got = self.check(text, *items, now=now)
        self.assertEqual(got["type"], "write", got)
        return got["sure"]

    def test_said_is_sure(self):
        self.assertTrue(self.sure("あしたの午後3時に歯医者を入れて", ev("2026-11-28", "15:00", "歯医者")))
        self.assertTrue(self.sure("あしたの3時に歯医者を入れて", ev("2026-11-28", "15:00", "歯医者")))
        self.assertTrue(self.sure("来週の水曜の10時半に面談を入れて", ev("2026-12-02", "10:30", "面談")))
        self.assertTrue(self.sure("3日後の10時に面談を入れて", ev("2026-11-30", "10:00", "面談")))
        self.assertTrue(self.sure("30日の10時に面談を入れて", ev("2026-11-30", "10:00", "面談")))
        self.assertTrue(self.sure("今夜8時から2時間、勉強会を入れて", ev("2026-11-27", "20:00", "勉強会", end="22:00")))

    def test_not_said_is_asked_before_writing(self):
        for text, item in (
                ("あしたの午後3時に歯医者を入れて", ev("2026-11-28", "16:00", "歯医者")),      # 時刻
                ("あしたの午後3時に歯医者を入れて", ev("2026-11-28", "03:00", "歯医者")),      # 午前と午後
                ("あしたの3時に歯医者を入れて", ev("2026-11-28", "03:00", "歯医者")),          # 夜中と読んだ
                ("あしたの午後3時に歯医者を入れて", ev("2026-11-29", "15:00", "歯医者")),      # 日にち
                ("あしたの午後3時に歯医者を入れて", ev("2026-11-28", "15:00", "歯医者の検診")),  # 中身
                ("今日の10時に会議を入れて", ev("2026-11-27", "10:00", "会議")),               # もう過ぎた
                ("来週の10時に会議を入れて", ev("2026-12-04", "10:00", "会議")),               # 何曜か言っていない
                ("牛乳は飲まないってメモして", memo("牛乳は飲む")),                            # 打ち消しが落ちた
                ("駐輪場は月2400円ってメモして", memo("駐輪場は月額"))):                       # 数が落ちた
            self.assertFalse(self.sure(text, item), (text, item))

    def test_missing_things_are_asked(self):
        for text, item, q in (
                ("10時に会議を入れて", ev("2026-11-27", "10:00", "会議"), "何日"),
                ("あした会議の予定を入れて", ev("2026-11-28", "09:00", "会議"), "何時"),
                ("あしたの10時に予定を入れて", ev("2026-11-28", "10:00", ""), "内容"),
                ("2月30日の10時に面接を入れて", ev("2027-03-02", "10:00", "面接"), "2月30日は、ありません"),
                ("来週のどこかで会議を入れて", {"do": "ask", "text": "何日の何時ですか"}, "何日の何時ですか？")):
            got = self.check(text, item)
            self.assertEqual(got["type"], "ask", text)
            self.assertIn(q, got["text"])

    def test_next_year(self):
        now = NOW.replace(month=12, day=28)
        for d in ("2027-01-07", "2026-01-07"):  # AI が今年と答えても、来年にする
            got = self.check("1月7日の10時に新年会を入れて", ev(d, "10:00", "新年会"), now=now)
            self.assertEqual((got["items"][0]["date"], got["sure"]), ("2027-01-07", True))

    def test_bad_answers_are_passed(self):
        for raw in ("だめ", '{"items": []}', '{"items": ["x"]}', '[]', '{"items": {}}'):
            self.assertIsNone(jot.parse(raw), raw)
        self.assertEqual(self.check("x", {"do": "rm"})["type"], "pass")
        self.assertEqual(self.check("メモして、# 見出し", memo("# 見出し"))["type"], "pass")  # ノートの形が変わる字で始まる
        self.assertEqual(self.check("x", memo("x"), {"do": "pass"})["type"], "pass")


class FlowTest(Base):
    def setUp(self):
        super().setUp()
        self.at(12)

    def use(self, *items):
        self.b.free = Free(*[None if i is None else {"items": i} for i in items])
        return self.b.free

    def text(self, day="27"):
        p = self.root / "2026" / "11" / day / "デイリー.md"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    def template(self):
        (self.root / "Templates").mkdir()
        (self.root / "Templates" / "デイリー.md").write_text("## 予定\n\n## メモ\n- 観察：\n", encoding="utf-8")

    def test_writes_says_and_undoes_all(self):
        self.template()
        before = self.text()
        self.use([ev("2026-11-28", "16:00", "面談"), memo("資料を印刷する")])
        self.a.handle_text("あしたの16時に面談を入れて、今日のメモに資料を印刷するって書いといて")
        self.assertIn("## 予定\n- 16:00 面談\n", self.text("28"))
        self.assertIn("## メモ\n- 資料を印刷する", self.text())
        self.assertEqual(self.b.calls, [])
        said = " ".join(self.s.said)
        self.assertIn("明日の16時に面談、今日のメモに資料を印刷するを足しました", said)
        self.assertEqual(self.logs[-1][2]["action"]["name"], "jot")
        self.a.handle_text("取り消して")
        self.assertEqual(self.text(), before)
        self.assertNotIn("面談", self.text("28"))

    def test_asks_then_writes_with_the_answer(self):
        free = self.use([{"do": "ask", "text": "何時からですか？"}], [ev("2026-11-27", "15:00", "歯医者")])
        self.a.handle_text("気分は5って記録して")  # このあとの「3時」を、気分の言い直しと取り違えない
        self.a.handle_text("今日、歯医者の予定を入れて")
        self.assertEqual(self.s.said[-1], "何時からですか？")
        self.assertNotIn("歯医者", self.text())
        self.a.handle_text("3時")
        self.assertIn("- 15:00 歯医者", self.text())
        self.assertIn("- 気分 5/5", self.text())
        self.assertIn("今日、歯医者の予定を入れて", free.prompts[1])
        self.assertEqual(self.b.calls, [])

    def test_unsure_is_confirmed(self):
        for answer, wrote in (("いいえ", False), ("はい", True)):
            self.use([ev("2026-11-27", "15:00", "歯科検診")])
            self.a.handle_text("今日の午後3時に歯医者の予定を入れて")
            self.assertEqual(self.s.said[-1], "今日の15時に「歯科検診」でよいですか？")
            self.a.handle_text(answer)
            self.assertEqual("歯科検診" in self.text(), wrote)
        self.assertEqual(self.b.calls, [])

    def test_new_request_while_waiting(self):
        self.use([{"do": "ask", "text": "何時からですか？"}], [memo("鍵は棚の上")])
        self.a.handle_text("今日、歯医者の予定を入れて")
        self.a.handle_text("鍵は棚の上ってメモして")
        self.assertIn("- 鍵は棚の上", self.text())
        self.assertNotIn("歯医者", self.text())

    def test_gives_up_after_asking_twice(self):
        ask = [{"do": "ask", "text": "何時からですか？"}]
        self.use(ask, ask, ask)
        for t in ("今日、歯医者の予定を入れて", "えっと", "どうだろう"):
            self.a.handle_text(t)
        self.assertEqual(self.s.said[-1], jot.SORRY)
        self.assertIsNone(self.a.jotting)

    def test_goes_to_the_usual_brain(self):
        for items, text in (([None], "鍵は棚の上ってメモして"), ([[{"do": "pass"}]], "3時に暖房を入れて"), ([], "やることリストを整理して追加して")):
            self.b.calls.clear()
            self.b.answers = ["Codex の答え"]
            self.use(*items)
            before = self.text()
            self.a.handle_text(text)
            self.assertEqual(len(self.b.calls), 1, text)
            self.assertEqual(self.text(), before)

    def test_switch_off(self):
        self.a.cfg["actions"]["jot"] = False
        free = self.use([memo("鍵は棚の上")])
        self.a.handle_text("鍵は棚の上ってメモして")
        self.assertEqual((free.prompts, len(self.b.calls)), ([], 1))

    def test_missing_part_in_a_work_talk_goes_on_with_it(self):
        self.use([{"do": "ask", "text": "何日ですか？"}])
        self.a.last, self.a.last_by = self.clock[0], "codex_cmd"
        self.a.handle_text("18時に打ち上げを入れて")
        self.assertEqual(len(self.b.calls), 1)

    def test_already_and_no_heading(self):
        self.use([ev("2026-11-27", "19:00", "飲み会")], [memo("鍵は棚の上"), ev("2026-11-27", "20:00", "電話")])
        self.a.handle_text("今日の19時に飲み会を入れて")
        self.assertIn("もう書いてあります", self.s.said[-1])
        self.daily.write_text("## 予定\n", encoding="utf-8")  # メモの見出しが無い：半分だけ書かずに、いつもの流れへ
        self.a.handle_text("鍵は棚の上ってメモして、今日の20時に電話を入れて")
        self.assertEqual(self.text(), "## 予定\n")
        self.assertEqual(len(self.b.calls), 1)


if __name__ == "__main__":
    unittest.main()
