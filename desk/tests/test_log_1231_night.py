"""2026-12-31 夜の会話ログで見つけた6つの直し：気分の答え・していない「しました」・ヒントのくり返し・Ray 自身・アラーム・雨"""
import datetime as dt
import sys
import types
import unittest
from unittest import mock

from ray import bodylog, guard, reminders, route, routine, stt, templates
from ray.brain import Result
from tests.test_bodylog import Free, rec
from tests.test_routine import Base

NOW = dt.datetime(2026, 11, 27, 21, 36, tzinfo=templates.JST)


class MoodTest(Base):
    def setUp(self):
        super().setUp()
        self.r.state.mark("2026-11-27", "morning")
        self.at(22, 5)

    def moods(self):
        return [l for l in self.daily.read_text(encoding="utf-8").split("\n") if "気分" in l]

    def test_misheard_yes_is_written(self):
        self.b.free = Free({**rec(mood=4), "sure": False})
        self.r.tick()
        self.a.handle_text("2です2ですか嘘4ギャンギャン")
        self.a.handle_text("気分は読んでよいですか?読んでいいです読んでよいですか?")
        self.assertEqual((self.moods(), self.b.calls), (["- 気分 4/5"], []))

    def test_agrees(self):
        for t in ("4でいいです", "4でいいよ", "読んでいいです"):
            self.assertTrue(bodylog.agrees(t, {"mood": 4}), t)
        for t in ("5でいいです", "4でよいですか?", "4じゃなくて5でいいです", "読んで"):
            self.assertFalse(bodylog.agrees(t, {"mood": 4}), t)
        self.assertFalse(bodylog.agrees("読んでいいです", {"mood": 3}))

    def test_overheard_talk_is_asked_once_then_ignored(self):
        self.b.free = Free()
        self.r.tick()
        talk = "本当にサイコピニスなんだよね、あいつ"
        self.a.handle_text(talk)
        self.assertEqual(self.s.said[-1], bodylog.AGAIN)
        n = len(self.s.said)
        self.a.handle_text(talk)
        self.assertEqual((len(self.s.said), self.b.calls), (n, []))

    def test_answer_after_asking_again(self):
        self.b.free = Free()
        self.r.tick()
        self.a.handle_text("本当にサイコピニスなんだよね、あいつ")
        self.a.handle_text("4です")
        self.assertEqual(self.moods(), ["- 気分 4/5"])

    def test_requests_still_go_through(self):
        for t in ("富士山の高さは?", "フライドチキンの作り方を教えて", "コントローラーオフ", "ノートを開いて"):
            self.assertFalse(bodylog.aside(t), t)


class DidTest(Base):
    def ask(self, q, a, **kw):
        res = Result(answer=a, **kw)

        def fake(prompt, on_text, **k):
            on_text(a)
            return res
        self.b.ask = fake
        self.a.handle_text(q)
        return res.answer, self.s.said

    def test_read_only_codex_cannot_have_done_it(self):
        ans, said = self.ask("コントローラーオフ", "コントローラーをオフにしました。", by="codex_cmd", usage={"read_only": True})
        self.assertEqual(ans, guard.NOT_DONE)
        self.assertFalse(any("オフにしました" in s for s in said))

    def test_worker_that_can_work_is_believed(self):
        ans, _ = self.ask("コントローラーオフ", "コントローラーをオフにしました。", by="codex_cmd", usage={})
        self.assertEqual(ans, "コントローラーをオフにしました。")

    def test_questions_are_not_touched(self):
        self.assertFalse(guard.claims_did("昨日ジムで何した?", "昨日は重さを上げました。"))


class HintTest(unittest.TestCase):
    PROMPT = "クロード、クロードコード、レイ、ジェミニ、ソースコード、コミット、プッシュ、筋トレ、家計、横浜"
    BAD = {"text": "クロード、" * 40, "segments": [{"avg_logprob": -0.1, "no_speech_prob": 0.0, "compression_ratio": 20.0}]}

    def hear(self, *outs):
        fake = types.SimpleNamespace(transcribe=mock.Mock(side_effect=list(outs)))
        cfg = {"stt": {"engine": "mlx", "mlx_model": "m", "language": "ja", "prompt": self.PROMPT}}
        with mock.patch.dict(sys.modules, {"mlx_whisper": fake}):
            return stt.transcribe("x.wav", cfg), [c.kwargs["initial_prompt"] for c in fake.transcribe.call_args_list]

    def test_heard_again_without_hint(self):
        good = {"text": "起きて", "segments": [{"avg_logprob": -0.3, "compression_ratio": 1.0}]}
        self.assertEqual(self.hear(self.BAD, good), ("起きて", [self.PROMPT, None]))

    def test_noise_is_still_dropped(self):
        noise = {"text": "撃烈", "segments": [{"avg_logprob": -2.0, "compression_ratio": 1.0}]}
        self.assertEqual(self.hear(self.BAD, noise)[0], "")

    def test_good_voice_is_heard_once(self):
        ok = {"text": "クロードコードで筋トレ", "segments": [{"avg_logprob": -0.2, "compression_ratio": 1.0}]}
        self.assertEqual(self.hear(ok), ("クロードコードで筋トレ", [self.PROMPT]))


class SelfTest(unittest.TestCase):
    def test_brain_questions(self):
        for t in ("Rayの頭脳は？", "あなたの頭脳は？", "レイは何のAIなの", "あなたのモデルは？"):
            self.assertTrue(route.RAY_SELF_RE.search(t), t)
        for t in ("プレイの中身を教えて", "Blu-rayの中身は", "君の名は。のモデルの場所", "あなたの名前は？", "人間の頭脳は？"):
            self.assertFalse(route.RAY_SELF_RE.search(t), t)


class AlarmTest(Base):
    def setUp(self):
        super().setUp()
        self.at(21, 36)
        self.store = reminders.Reminders(self.root / "reminders.json")

    def clocks(self):
        return [i["at"][:16] for i in self.store.upcoming(self.t[0], "timer")]

    def test_set_and_cancel_in_one_sentence(self):
        self.a.handle_text("9時50分にアラーム")
        self.assertEqual(self.clocks(), ["2026-11-28T09:50"])
        self.a.handle_text("21時50分にアラーム、明日のアラームはキャンセル")
        self.assertEqual((self.clocks(), self.b.calls), (["2026-11-27T21:50"], []))

    def test_digits_only_clock(self):
        for t in ("2150分にアラーム", "21:50にアラーム", "2150にアラームをかけて"):
            got = reminders.parse_timer(t)
            self.assertEqual((got["op"], got["hour"], got["minute"]), ("clock", 21, 50), t)
        self.assertIsNone(reminders.parse_clock_alarm("50分にアラーム"))

    def test_cancel_leaves_timers_and_asks_when_many(self):
        self.a.handle_text("3分タイマー")
        self.a.handle_text("22時にアラーム")
        self.a.handle_text("23時にアラーム")
        self.a.handle_text("アラームをキャンセル")
        self.assertEqual(len(self.clocks()), 3)
        self.a.handle_text("23時のアラームをキャンセル")
        self.a.handle_text("アラームを全部消して")
        self.assertEqual(len(self.clocks()), 1)      # 3分のタイマーは残る

    def test_other_words_are_not_cancels(self):
        for t in ("アラームというカタカナを消して", "アラームの表示を消して", "アラームは消してある?",
                  "7時にアラームかけて6時のはキャンセル"):
            self.assertIsNone(reminders.parse_alarm_cancel(t), t)
        self.assertEqual(reminders.parse_timer("3分タイマー、アラームなしで")["op"], "set")


class RainTest(Base):
    def say(self, text, pops):
        self.at(16, 56)
        hours = [{"time": f"{h:02d}:00", "temp": 6, "pop": p, "sky": s} for h, p, s in pops]
        with mock.patch("ray.visuals.weather", return_value={"place": "横浜", "max": 8, "min": 3, "pop": 97, "hours": hours}):
            self.a.handle_text(text)
        return " ".join(self.s.said)

    def test_until_when(self):
        said = self.say("いつまで雨降る・", [(9, 0, "晴れ"), (12, 0, "晴れ"), (15, 60, "雨"), (18, 97, "雨"), (21, 10, "くもり")])
        self.assertIn("21時ごろ", said)
        self.assertNotIn("晴れ", said)


if __name__ == "__main__":
    unittest.main()
