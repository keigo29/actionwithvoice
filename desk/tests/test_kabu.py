"""株の予測のプレゼン（「株価予測を見せて」）。

invest_golden.json（DataStore の tests/unit/invest-golden.json と同じ）：架空の株価と、その答え。
want は元のアプリ（keigo29/kabuka）の答え（合図・重み・点数は今も同じ）、now は変えたあとの式の答え
"""
import json
import unittest
from pathlib import Path
from unittest import mock

from ray import deck, kabu, scenes, visuals
from tests.test_freetier import FakeGeminiHttp, FakeHttp
from tests.test_owner_gate import hybrid

GOLD = json.loads((Path(__file__).parent / "invest_golden.json").read_text(encoding="utf-8"))
NAMES = [("7203.T", "トヨタ自動車"), ("6758.T", "ソニーグループ"), ("^GSPC", "S&P500")]
INDEX = {"stocks": [{"code": c, "name": n, "file": f"{i}.json"} for i, (c, n) in enumerate(NAMES)]}


def fake_get(name):
    if name == "index.json":
        return INDEX
    i = int(name[0])
    return {**{k: v for k, v in GOLD[i].items() if k not in ("want", "now")}, "code": NAMES[i][0], "name": NAMES[i][1]}


class KabuTest(unittest.TestCase):
    def setUp(self):
        kabu._cache.clear()
        self.addCleanup(kabu._cache.clear)
        p = mock.patch.object(kabu, "_get", side_effect=fake_get)
        self.get = p.start()
        self.addCleanup(p.stop)

    def test_same_answers_as_md_workstation(self):
        for g in GOLD:
            s = kabu.Stock(g)
            for h in (1, 5):
                p, w, now = s.predict(h), g["want"][f"h{h}"], g["now"][f"h{h}"]
                self.assertEqual({k: p[k] for k in ("w", "score", "max", "sig")}, {k: w[k] for k in ("w", "score", "max", "sig")}, (g["name"], h))
                self.assertEqual([p["test"][k] for k in ("w", "total")], [w["test"][k] for k in ("w", "total")])
                self.assertEqual([p["judge"], p["test"]["taken"]], [now["judge"], now["taken"]])
                self.assertAlmostEqual(p["test"]["acc"], now["acc"])
                self.assertAlmostEqual(p["test"]["base"], now["base"])
            lt, now = s.long_term(), g["now"]["long"]
            self.assertEqual(lt["sig"], g["want"]["long"]["sig"])
            self.assertEqual([lt[k] for k in ("score", "max", "judge")], [now[k] for k in ("score", "max", "judge")])

    def test_weak_score_is_not_called(self):
        self.assertEqual([kabu._call(*x) for x in [(1, 5), (2, 5), (3, 5), (-3, 5), (2, 4), (-1, 4), (0, 3)]], [0, 0, 1, -1, 1, 0, 0])

    def test_index_only_tells_the_trend(self):
        first = kabu.scenes("S&P500の株は長期でどう？")[0]
        self.assertIn("流れは下向き", first[0])
        self.assertNotIn("候補", first[0])
        every = "".join(line for line, _ in kabu.scenes("株価予測を見せて"))
        self.assertIn("S&P500：下向き", every)

    def test_few_called_days_are_not_compared(self):
        self.assertIn("過去に予測を出せた日が少ない", "".join(kabu.scenes("トヨタの来週の株価予測")[0][1]))

    def picked(self, q):
        return [r["name"] for r in (kabu.wants(q) and kabu.pick(q, INDEX["stocks"])) or []]

    def test_ways_to_ask(self):
        every = [n for _, n in NAMES]
        for q in ["株価予測を見せて", "株の予測を教えて", "資産運用を見せて", "資産運用の画面を見せて", "明日の株価はどうなる？", "長く持つなら株の候補は？", "今日の株価の予想をプレゼンして"]:
            self.assertEqual(self.picked(q), every, q)
        for q in ["株価の予想してみて", "CMDを元に株価を予想して", "株価を予測してみて", "株価の予想をお願いします", "株価を予想してくれない？", "株価どうなると思う？", "過去のデータを使って株価を予想して", "株価の予想できる？"]:
            self.assertEqual(self.picked(q), every, q)
        self.assertEqual(self.picked("トヨタの株価を予想してみて"), ["トヨタ自動車"])
        for q in ["トヨタの株価予測を教えて", "トヨタ自動車の株価について教えて", "7203の株価予測", "トヨタの株は長期で持つ候補？", "トヨタの株価を手短に教えて"]:
            self.assertEqual(self.picked(q), ["トヨタ自動車"], q)
        self.assertEqual(self.picked("S&P500の見通しは？"), ["S&P500"])
        self.assertEqual(self.picked("トヨタとソニーの株価予測"), ["トヨタ自動車", "ソニーグループ"])

    def test_many_ways_to_ask(self):
        d = json.loads((Path(__file__).parent / "kabu_phrases.json").read_text(encoding="utf-8"))
        every = [r["name"] for r in d["stocks"]]
        got = lambda q: [r["name"] for r in (kabu.wants(q) and kabu.pick(q, d["stocks"])) or []]
        self.assertEqual([(x["q"], got(x["q"])) for x in d["yes"] if got(x["q"]) != x.get("names", every)], [])
        self.assertEqual([q for q in d["no"] if got(q)], [])

    def test_leaves_other_talk_alone(self):
        for q in ["任天堂の株価予測", "トヨタと任天堂の株価予測", "株価をノートに書いて", "株って何", "株式会社とは", "資産運用の始め方を教えて", "切り株の絵を見せて",
                  "株価を予想してCmdに保存して", "Cmdに株価の記録を書いて", "任天堂の株価を予想してみて", "株価を予測するアプリを作って", "株価のデータから記事を書いて", "株の勉強をしてみたい",
                  "トヨタの車を教えて", "資産はいくら？", "トヨタの株価予測をメールで送って", "こんにちは", ""]:
            self.assertEqual(self.picked(q), [], q)

    def test_every_scene_can_be_shown(self):
        for q, n in [("株価予測を見せて", 4), ("トヨタの株価予測を教えて", 4), ("トヨタの株価は？", 1), ("トヨタの株価予測を手短に教えて", 1),
                     ("トヨタの来週の株価予測", 4), ("S&P500の株は長期でどう？", 2), ("長く持つなら株の候補は？", 2)]:
            got = kabu.scenes(q)
            self.assertEqual(len(got), n, q)
            deck_ = scenes.parse("\n".join(line + "\n" + "".join(said) for line, said in got))
            for sc in deck_:
                sc.visual = visuals.build(sc.kind, sc.params, {"cmd_dir": "/nonexistent"})
                self.assertNotIn("error", sc.visual["data"])
                self.assertTrue(sc.speech)
            self.assertEqual([r["panel"]["type"] in deck.PANEL_TYPES for r in deck.build(deck_)], [True] * n)

    def test_long_term_scene_when_there_is_a_candidate(self):
        good = {"roe": .2, "roeHist": [{"end": "a", "roe": .1}, {"end": "b", "roe": .2}], "per": 10, "pbr": .9, "divYield": .04, "eqRatio": .6}
        self.get.side_effect = lambda n: {**fake_get(n), "fund": good} if n == "1.json" else fake_get(n)
        got = kabu.scenes("株価予測を見せて")
        self.assertEqual(len(got), 4)
        self.assertEqual(got[3][1], ["1年以上持つなら、候補に入るのはソニーグループです。"])

    def test_tells_where_the_prices_come_from_when_asked_for_cmd(self):
        said = "".join(kabu.scenes("CMDを元に株価を予想して")[0][1])
        self.assertIn("Cmd に株価の記録はない", said)
        self.assertNotIn("Cmd", "".join(kabu.scenes("株価の予想してみて")[0][1]))

    def test_says_it_may_be_wrong(self):
        for q in ["株価予測を見せて", "トヨタの株価予測を教えて", "長く持つなら株の候補は？", "トヨタの株は長期でどう？"]:
            self.assertIn("すすめるものではありません", kabu.scenes(q)[0][0], q)
        self.assertIn("いつも上がると答える方法", "".join(kabu.scenes("トヨタの株価予測を教えて")[0][1]))

    def test_cannot_read_prices(self):
        self.get.side_effect = OSError("つながらない")
        self.assertIn("取得できませんでした", kabu.scenes("株価予測を見せて")[0][1][0])
        self.assertEqual(kabu.scenes("任天堂の株価予測"), [])

    def test_one_missing_stock_is_told(self):
        self.get.side_effect = lambda n: fake_get(n) if n != "1.json" else (_ for _ in ()).throw(OSError("404"))
        got = kabu.scenes("株価予測を見せて")
        self.assertIn("2銘柄のうち", got[0][1][0])
        self.assertIn("1銘柄は、株価を取得できませんでした。", got[0][1])

    def test_plays_without_any_ai(self):
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http)
        said = []
        res = h.ask("株価予測を見せて", said.append)
        self.assertEqual((http.calls, claude.calls), ([], []))
        self.assertTrue(said[0].startswith("@画面 text"))
        self.assertEqual(res.usage["why"], "kabu")
        self.assertEqual({c.args[0] for c in self.get.call_args_list}, {"index.json", "0.json", "1.json", "2.json"})  # 聞かれた文は送らない
        self.get.reset_mock()
        h.ask("トヨタの株価予測を教えて", said.append)
        self.get.assert_not_called()  # 30分は使い回す


if __name__ == "__main__":
    unittest.main()
