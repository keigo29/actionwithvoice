"""要る記録を AI に選ばせて Ray が数える・「見当たりません」をそのまま答えにしない（2026-12-31）"""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import records
from tests.test_freetier import FakeGeminiHttp, FakeHttp, cfg, hybrid

TODAY = dt.date(2026, 12, 31)
Q = "今月のお金の使い方は前と比べてどうだった？"


def picked(*need):
    return json.dumps({"about": "x", "need": list(need)}, ensure_ascii=False)


class Plain:
    def __init__(self, out):
        self.out, self.prompts = out, []

    def plain(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.out


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "Data").mkdir()
        (self.root / "Notes").mkdir()
        tx = lambda d, a, c: {"date": d, "amount": a, "type": "expense", "category": c, "memo": "店"}
        (self.root / "Data" / "kakei.json").write_text(json.dumps({"txs": [
            tx("2026-11-05", 1000, "食費"), tx("2026-11-29", 5000, "趣味"), tx("2026-12-05", 3000, "食費")]}), encoding="utf-8")
        for n in ("行きたい場所", "健康診断", "家の鍵とパスワード"):
            (self.root / "Notes" / f"{n}.md").write_text(f"{n}の中身", encoding="utf-8")
        self.c = cfg()
        self.c["cmd_dir"] = str(self.root)
        p = mock.patch("ray.visuals.today", return_value=TODAY)
        p.start()
        self.addCleanup(p.stop)


class GatherTest(Base):
    def test_ray_counts_the_difference(self):
        names, body = records.gather(self.c, [{"kind": "money", "months": ["2026-12", "2026-11"]}], TODAY)
        self.assertEqual(names, ["11月と12月の家計"])
        self.assertIn("11月 1000円、12月 3000円、12月は2000円多い", body)  # 12月の記録がある5日までで比べる
        self.assertIn("趣味 -5000円", body)

    def test_hidden_notes_are_neither_listed_nor_read(self):
        free = Plain(picked())
        records.choose(free, "健康診断どうだった？", self.root, TODAY)
        listed = free.prompts[0].split("ノートの名前：")[1].split("\n")[0]
        self.assertEqual(listed, "行きたい場所")
        for name in ("健康診断", "家の鍵とパスワード", "../Data/kakei"):
            self.assertEqual(records.gather(self.c, [{"kind": "note", "name": name}], TODAY), ([], ""), name)

    def test_broken_choice_is_ignored(self):
        for out in ("", "わかりません", '{"need": "money"}', "{こわれ}"):
            self.assertEqual(records.choose(Plain(out), Q, self.root, TODAY), [], out)
        self.assertEqual(records.gather(self.c, [{"kind": "face"}, {"kind": "money", "months": ["x"]}, {}], TODAY), ([], ""))


class GateTest(unittest.TestCase):
    def test_missing_is_not_spoken(self):
        said = []
        g = records.Gate(said.append, "家計を見ました。")
        g("記録には見当たりません。")
        g("ほかに知りたいことはありますか。")
        self.assertEqual((said, g.missing), ([], True))

    def test_partly_missing_answer_goes_through(self):
        said = []
        g = records.Gate(said.append, "体重を見ました。")
        g("体重は70キロです。")
        g("筋トレの記録は見当たりません。")
        self.assertEqual((said[0], len(said), g.missing), ("体重を見ました。", 3, False))


class RouteTest(Base):
    def make(self, *cloudflare, groq=()):
        self.http = FakeHttp({"cloudflare": [[x] if isinstance(x, str) else x for x in cloudflare], "groq": [[x] for x in groq]})
        h, claude = hybrid(FakeGeminiHttp([]), self.http, c=self.c)
        # 選ぶ頼みは、流さない形で返る
        self.chosen = []

        def choose(prompt, **kw):
            self.chosen.append(prompt)
            return self.pick
        h.free.plain = choose
        return h, claude

    def test_question_the_words_miss_gets_the_right_record(self):
        h, _ = self.make("12月は多めです。")
        self.pick = picked({"kind": "money", "months": ["2026-11", "2026-12"]})
        said = []
        res = h.ask(Q, said.append)
        self.assertEqual((res.by, said), ("cloudflare", ["11月と12月の家計を見ました。", "12月は多めです。"]))
        self.assertIn("12月は2000円多い", str(self.http.calls[0][1]["messages"]))

    def test_owner_question_found_only_by_the_free_tier(self):
        """言葉では持ち主の話と分からない「今月ピンチかな？」：無料枠が「@クロード」と返したら、記録を当たる"""
        h, _ = self.make("すこし多めです。", groq=["@クロード"])
        self.pick = picked({"kind": "money", "months": ["2026-12"]})
        self.assertEqual(h.ask("今月ピンチかな？", lambda t: None).by, "cloudflare")
        self.assertNotIn("3000", str([c for c in self.http.calls if c[0] == "groq"]))  # 学習しうる段に、記録は渡さない

    def test_not_found_is_not_the_answer(self):
        h, claude = self.make("記録には見当たりません。")
        self.pick = picked({"kind": "money", "months": ["2026-12"]})
        said = []
        res = h.ask(Q, said.append)
        self.assertEqual(res.by, "claude")              # Codex の無いテストでは、Claude まで進む
        self.assertNotIn("見当たりません", "".join(said))

    def test_personal_numbers_are_not_sent_even_to_choose(self):
        h, _ = self.make()
        self.pick = picked()
        for q in ("母の電話番号 090-1234-5678 を覚えて", "彼女と行くレストランを探して"):
            h.ask(q, lambda t: None)
        self.assertEqual((self.chosen, self.http.calls), ([], []))


if __name__ == "__main__":
    unittest.main()
