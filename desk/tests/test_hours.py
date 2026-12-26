"""店探しを、時刻からみて答える（hours.py）"""

import unittest
from datetime import datetime

from ray import hours, local, route
from tests.test_search import Base, FakeNet

SAT16 = datetime(2026, 12, 26, 16, 7, tzinfo=local.JST)  # 土曜
SAT1 = datetime(2026, 12, 26, 1, 10, tzinfo=local.JST)   # 金曜の夜の続き
ASK = "上星川　夜遅くまでやってる飲食店"


class AskTest(unittest.TestCase):
    def test_asks_open(self):
        for q in (ASK, "今から行ける居酒屋ある？", "この辺でまだ開いてるラーメン屋", "2時までやってる焼肉", "上星川のカフェって何時まで"):
            self.assertTrue(hours.asks_open(q), q)
            self.assertTrue(route.needs_search(q), q)
        for q in ("今からラーメンを食べる", "ラーメンのレシピ", "サーバーは今開いてる？", "今何時", "近くの家系ラーメン教えて"):
            self.assertFalse(hours.asks_open(q), q)
        self.assertTrue(hours.finds_shop("近くの家系ラーメン教えて"))
        self.assertFalse(hours.finds_shop("横浜駅のジムの料金"))

    def test_place_and_queries(self):
        for q, want in (("上星川 夜遅くまでやってる飲食店", "上星川"), ("西谷で2時までやってる居酒屋", "西谷"), ("上星川駅周辺で 焼肉", "上星川")):
            self.assertEqual(hours.place_of(q), want)
        self.assertEqual(hours.queries("西谷で2時までやってる居酒屋")[1], "西谷 居酒屋 深夜営業 営業時間 定休日")

    def test_unknown(self):
        self.assertTrue(hours.UNKNOWN_RE.match("けいごさん、調べた範囲では分かりませんでした。"))
        self.assertFalse(hours.UNKNOWN_RE.match("調べた範囲では分かりませんでした。ただ、新月は23時までです。"))

    def test_when(self):
        def at(q, now=SAT16):
            w = hours.when(q, now)
            return w.at.strftime("%d %H:%M"), w.now, w.timed, hours.WEEKDAYS[w.day.weekday()]
        self.assertEqual(at(ASK), ("26 16:07", True, True, "土"))
        self.assertEqual(at(ASK, SAT1), ("26 01:10", True, True, "金"))
        self.assertEqual(at("8時に行ける店"), ("26 20:00", False, True, "土"))
        self.assertEqual(at("2時までやってる店"), ("27 02:00", False, True, "土"))
        self.assertEqual(at("明日の夜9時に開いてる店"), ("27 21:00", False, True, "日"))
        self.assertEqual(at("2時間後に開いてる店"), ("26 18:07", False, True, "土"))
        self.assertEqual(at("24時間営業のジム"), ("26 16:07", True, True, "土"))
        self.assertEqual(at("明日やってる店")[1:], (False, False, "日"))


class AnnotateTest(unittest.TestCase):
    def note(self, text, now, q=ASK):
        return hours.annotate(text, hours.when(q, now))

    def test_over_midnight(self):
        self.assertIn("1時10分は時間内・閉まるのは深夜2時・閉まるまで50分・もうすぐ閉まる", self.note("金 17:00〜翌2:00", SAT1))
        self.assertIn("時間内・閉まるのは深夜2時・閉まるまで50分", self.note("20:00～26:00", SAT1))
        self.assertIn("もう閉まっている", self.note("11：00～24：00", SAT1))
        self.assertIn("まだ開いていない・あと3時間53分で開く", self.note("20:00〜25:00", SAT16))
        self.assertIn("16時07分は時間内・閉まるのは21時・閉まるまで4時間53分", self.note("11時～21時", SAT16))

    def test_latest_first_with_shop_names(self):
        raw = "味山河\n駅から78m\n12:00〜14:30 20:00〜25:00\n\nどさん子\n駅から890m\n15:00〜27:30\n\n昼の店\n11:00〜15:00"
        text = hours.latest([{"title": "一覧", "content": "", "raw": raw}], hours.when(ASK, SAT16))
        lines = text.split("\n")
        self.assertEqual(len(lines), 3)  # もう閉まった昼の時間帯は入れない
        self.assertIn("閉まるのは深夜3時30分", lines[1])
        self.assertIn("どさん子", lines[1])
        self.assertIn("閉まるのは深夜1時", lines[2])
        self.assertIn("味山河", lines[2])

    def test_near_shops_come_first(self):
        raw = "どさん子\n上星川駅から890m （徒歩12分）\n15:00〜27:30\n味山河\n上星川駅から78m （徒歩1分）\n20:00〜25:00\n和田の店\n和田町駅 徒歩1分\n17:00〜24:00"
        near, far = hours.latest([{"title": "一覧", "content": "", "raw": raw}], hours.when(ASK, SAT16), place="上星川").split("〔それより遠い")
        self.assertIn("閉まるのは深夜1時・20時に開く", near)
        self.assertNotIn("深夜3時30分", near)
        self.assertIn("深夜3時30分", far)
        self.assertIn("深夜0時", far)  # ほかの駅からの近さは数えない

    def test_clean(self):
        self.assertEqual(hours.clean("20:00〜25:00《23時は時間内》です。27時30分まで。24時間営業。"), "20:00〜深夜1時です。深夜3時30分まで。24時間営業。")

    def test_menu_does_not_push_out_hours(self):
        r = {"title": "ナビ", "url": "u", "site": "s", "content": "", "raw": "メニュー\n" * 900 + "旺福楼\n11:00-22:30"}
        text = hours.results_text([r], hours.when(ASK, SAT16))
        self.assertIn("旺福楼", text.split("【もとのページ】")[1])

    def test_until(self):
        self.assertIn("2時まで開いている", self.note("17:00〜翌2:00", SAT16, "2時までやってる店"))
        self.assertIn("もう閉まっている", self.note("17:00〜24:00", SAT16, "2時までやってる店"))

    def test_leaves_others(self):
        for t in ("045-744-9629", "12/31〜1/1定休", "1,000〜2,000円", "徒歩8分"):
            self.assertEqual(self.note(t, SAT16), t)
        self.assertNotIn("《", hours.annotate("11:00〜21:00", hours.when("明日やってる店", SAT16)))


class SearchTest(Base):
    LIST = {"title": "上星川の店", "url": "https://list.example/a", "content": "上星川の飲食店",
            "raw_content": "味山河\n上星川駅から78m\n12:00〜14:30 20:00〜25:00"}
    PLAIN = {"title": "上星川のまとめ", "url": "https://list.example/b", "content": "人気の店"}

    def ask(self, net):
        h, claude = self.hybrid(net)
        h.search.now = lambda: SAT16
        said = []
        return h.ask(ASK, said.append), claude, said

    def test_hours_are_judged_and_given(self):
        net = FakeNet(tavily=[[self.PLAIN], [self.PLAIN, self.LIST]], gemini=[["味山河が第一候補です。"]])
        res, claude, said = self.ask(net)
        self.assertIn("味山河", res.answer)
        self.assertEqual(claude.calls, [])
        self.assertEqual(len(net.urls("tavily")), 2)
        system = net.urls("generativelanguage")[0][1]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("20:00〜深夜1時《16時07分はまだ開いていない", system)
        self.assertIn("12月26日（土曜）の営業時間", system)
        self.assertLess(system.index("味山河"), system.index("人気の店"))  # 営業時間のあるページが先
        self.assertIn("味山河が第一候補です。", said)
        self.assertTrue(said[-1].startswith("@画面 sources"))

    def test_unknown_goes_to_claude_without_saying_it(self):
        net = FakeNet(tavily=[[self.PLAIN], [self.PLAIN]], gemini=[["調べた範囲では分かりませんでした。"]])
        res, claude, said = self.ask(net)
        self.assertEqual(len(claude.calls), 1)
        self.assertNotIn("調べた範囲では分かりませんでした。", said)

    def test_one_search_failing_still_answers(self):
        net = FakeNet(tavily=[500, [self.LIST]], gemini=[["味山河が第一候補です。"]])
        res, claude, _ = self.ask(net)
        self.assertIn("味山河", res.answer)
        self.assertEqual(claude.calls, [])

    def test_can_be_turned_off(self):
        self.cfg["search"].update(hours=False, verify=False)
        net = FakeNet(tavily=[[self.LIST]], gemini=[["味山河です。"]])
        self.ask(net)
        self.assertEqual(len(net.urls("tavily")), 1)


if __name__ == "__main__":
    unittest.main()
