"""説明のプレゼンの使い回し（replay.py）と、時刻をいちばん後ろに置く指示"""
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from ray import brain, replay
from tests.test_freetier import NOON, FakeGeminiHttp, FakeHttp, cfg, free, hybrid

DECK = ('@画面 text {"title":"結論","body":"豆の飲み物"}\nコーヒーは豆から作る飲み物です。\n'
        '@画面 steps {"title":"流れ","steps":["ひく","注ぐ"],"current":0}\n豆をひいて、お湯を注ぎます。')
ONE = '@画面 text {"title":"結論","body":"豆"}\n豆の飲み物です。'
Q = "コーヒーについて教えて"


class TopicTest(unittest.TestCase):
    def test_same_topic(self):
        self.assertEqual({replay.topic(q) for q in (Q, "コーヒーとは？", "コーヒーについて説明してください", "コーヒーって何？")}, {"コーヒー"})
        self.assertNotEqual(replay.topic("コーヒーについて詳しく教えて"), replay.topic(Q))
        self.assertEqual(len({replay.topic(f"{x}について教えて") for x in ("C++", "C#", "C言語")}), 3)
        self.assertTrue(replay.topic("冷蔵庫の仕組みを教えて"))

    def test_not_kept(self):
        for q in ("今日の予定を教えて", "明日の天気は？", "最新のニュースについて教えて", "私の体重について教えて", "今月の家計を教えて", "それについて教えて",
                  "円の相場について教えて", "コーヒーについて手短に教えて", "おすすめの店を教えて", "さっきの話を教えて", "こんにちは", "3番も教えて", "続きを話して", "3の方法を説明して", "もっと詳しく教えて", "自己紹介して", "10分測って", "コーヒーをメモに追加して"):
            self.assertEqual(replay.topic(q), "", q)
        self.assertEqual(replay.topic("減量について教えて", private=True), "")

    def test_redo_words(self):
        for q in ("作り直して", "もう一度作り直してください。", "プレゼンを作り直して", "新しく作って"):
            self.assertTrue(replay.redo(q), q)
        for q in ("予定を作り直して", "作って", "表を新しく作って"):
            self.assertFalse(replay.redo(q), q)


class ReuseTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.file = Path(d.name) / "ray" / "decks.json"

    def make(self, *answers):
        c = cfg()
        c["present"] = {"enabled": True, "reuse_days": 30, "file": str(self.file)}
        http = FakeHttp({"groq": [[a] for a in answers]})
        h, claude = hybrid(FakeGeminiHttp([]), http, c=c)
        return h, http, claude

    def ask(self, h, q, sid=None):
        got = []
        return h.ask(q, got.append, session_id=sid), got

    def test_second_time_uses_no_ai(self):
        h, http, claude = self.make(DECK)
        first, a = self.ask(h, Q)
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        h2, http2, claude2 = self.make()  # 起動し直しても、別の言い方でも
        again, b = self.ask(h2, "コーヒーとは？")
        self.assertEqual((http2.calls, claude2.calls), ([], []))
        self.assertEqual((b, again.answer, again.by), (a, first.answer, "groq"))
        self.assertEqual(again.usage["why"], "replay")

    def test_redo_makes_a_new_one(self):
        h, http, _ = self.make(DECK, DECK.replace("豆の飲み物", "新しい説明"))
        res, _ = self.ask(h, Q)
        res, got = self.ask(h, "作り直して", res.session_id)
        self.assertEqual(len(http.calls), 2)
        self.assertIn("コーヒー", http.calls[1][1]["messages"][-1]["content"])
        self.assertEqual(len(http.calls[1][1]["messages"]), 2)  # 前の答えは渡さない
        self.assertIn("新しい説明", "".join(self.ask(h, Q)[1]))

    def test_what_is_not_kept(self):
        h, *_ = self.make(ONE)
        self.ask(h, Q)  # 1枚だけ
        self.assertFalse(self.file.exists())
        h, *_ = self.make("こんにちは。", DECK)
        res, _ = self.ask(h, "こんにちは")
        self.ask(h, Q, res.session_id)  # 前の話がある
        self.assertFalse(self.file.exists())
        self.assertFalse(replay.keepable(['@画面 text {"title":"a"}\nあ。', '@画面 kakei {"month":"2026-12"}\nい。']))

    def test_claude_answers_only_without_tools(self):
        for tools, kept in (([], True), (["Read"], False)):
            h, _, claude = self.make("@クロード")

            def ask(text, on_text, session_id=None, confirmed=False, tools=tools):
                for p in DECK.split("\n@"):
                    on_text(p if p.startswith("@") else "@" + p)
                return brain.Result(answer=DECK, session_id="s", spoken=["x"], usage={"tools": tools})
            claude.ask = ask
            self.file.unlink(missing_ok=True)
            res, _ = self.ask(h, Q)
            self.assertEqual((res.by, self.file.exists()), ("claude", kept))

    def test_old_ones_are_made_again(self):
        t = [0.0]
        c = {"present": {"reuse_days": 30, "file": str(self.file)}}
        s = replay.Store(c, clock=lambda: t[0])
        t[0] = 100.0
        self.assertTrue(s.put("a", DECK, "groq", ["@待ち確認します。", DECK]))
        self.assertEqual(s.get("a")["pieces"], [DECK])
        t[0] += 31 * 86400
        self.assertIsNone(s.get("a"))


class TimeLastTest(unittest.TestCase):
    def test_rules_stay_the_same_every_minute(self):
        got = []
        for m in (0, 7):
            http = FakeHttp({"groq": [["はい。"]]})
            free(http, now=lambda: NOON + timedelta(minutes=m)).ask([], "フランスの首都は？", lambda t: None)
            got.append(http.calls[0][1]["messages"][0]["content"].rsplit("\n", 1))
        self.assertEqual(got[0][0], got[1][0])
        self.assertNotEqual(got[0][1], got[1][1])
        self.assertTrue(got[0][1].startswith("今は"))


if __name__ == "__main__":
    unittest.main()
