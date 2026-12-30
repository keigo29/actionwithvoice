"""体の記録の読み取りと言い直し・書いていないのに「記録しました」と言わない（2026-12-31）"""
import datetime as dt
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from ray import bodylog, brain, guard, routine, templates
from tests.test_routine import Base

DAY = dt.date(2026, 11, 27)


class Free:
    """値だけを返す AI の代わり。answers は返す JSON（None なら使えない）"""
    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def plain(self, prompt, **kw):
        self.prompts.append(prompt)
        a = self.answers.pop(0) if self.answers else None
        return "" if a is None else "```json\n" + json.dumps(a) + "\n```"

    def tiers(self):
        return [{"name": "cloudflare"}]


def rec(type="record", **kw):
    return {"type": type, "date": DAY.isoformat(), "sure": True, **kw}


class CheckTest(unittest.TestCase):
    def test_only_numbers_really_said_are_sure(self):
        self.assertTrue(bodylog.check(rec(mood=4), "5段階で4", DAY)["sure"])
        self.assertTrue(bodylog.check(rec(mood=3), "まあ三で", DAY)["sure"])
        self.assertFalse(bodylog.check(rec(mood=2), "まあまあ、4かな", DAY)["sure"])       # 言っていない数
        self.assertFalse(bodylog.check(rec(weight=71), "体重70.5って記録して", DAY)["sure"])
        self.assertTrue(bodylog.check(rec(bed="23:00", wake="6:30"), "11時に寝て6時半に起きた", DAY)["sure"])

    def test_out_of_range_and_other_talk(self):
        self.assertIsNone(bodylog.check(rec(mood=10), "10", DAY))
        self.assertIsNone(bodylog.check(rec(weight=7), "体重7キロ", DAY))
        self.assertIsNone(bodylog.check(rec("none", mood=4), "4時に起こして", DAY))
        self.assertIsNone(bodylog.check(rec("fix", mood=4), "4ね", DAY))                    # 直す記録が無い
        self.assertFalse(bodylog.check({**rec(mood=4), "date": "2027-01-05"}, "4", DAY)["sure"])

    def test_half_corrected_sleep_keeps_the_rest(self):
        last = {"bed": "3:00", "wake": "9:00", "hours": "6", "date": "2026-11-26"}
        got = bodylog.check(rec("fix", wake="08:00"), "起きたのは8時", DAY, last)
        self.assertEqual(got["slots"], {"bed": "3:00", "wake": "8:00", "hours": "5", "date": "2026-11-26"})

    def test_rule_writes_only_when_no_number_is_left_over(self):
        now = dt.datetime(2026, 11, 27, 22, 0, tzinfo=templates.JST)
        self.assertEqual(templates.match("気分は3って記録して", "/tmp", now).slots["mood"], 3)
        self.assertEqual(templates.match("11月26日の体重70キロって記録して", "/tmp", now).slots["date"], "2026-11-26")
        for t in ("今日の気分は5段階で4って記録して", "気分は3、いや4か5って記録して"):
            self.assertIsNone(templates.match(t, "/tmp", now), t)


class FlowTest(Base):
    def setUp(self):
        super().setUp()
        self.r.state.mark("2026-11-27", "morning")
        self.at(22, 5)

    def use(self, *answers):
        self.b.free = Free(*answers)
        return self.b.free

    def moods(self):
        return [l for l in self.daily.read_text(encoding="utf-8").split("\n") if "気分" in l or "体重" in l]

    def test_ambiguous_answer_is_read_by_ai_and_written_by_ray(self):
        free = self.use(rec(mood=4))
        self.r.tick()
        self.a.handle_text("今日の気分は5段階で4")
        self.assertEqual(self.moods(), ["- 気分 4/5"])
        self.assertIn(routine.MOOD_Q, free.prompts[0])
        self.assertEqual(self.b.calls, [])

    def test_ambiguous_without_being_asked(self):
        self.use(rec(mood=4))
        self.a.handle_text("今日の気分は5段階で4って記録して")
        self.assertEqual(self.moods(), ["- 気分 4/5"])

    def test_correction_replaces_the_line_and_undo_restores(self):
        free = self.use(rec("fix", mood=4))
        self.a.handle_text("気分は5って記録して")
        self.assertEqual(free.prompts, [])            # はっきりした文は AI に聞かない
        self.a.handle_text("4ね")
        self.assertEqual(self.moods(), ["- 気分 4/5"])
        self.assertEqual(self.s.said[-1], "気分は4に直しました。")
        self.a.handle_text("取り消して")
        self.assertEqual(self.moods(), ["- 気分 5/5"])

    def test_clear_correction_needs_no_ai(self):
        free = self.use()
        self.a.handle_text("体重70キロって記録して")
        self.a.handle_text("違う、体重71.5キロって記録して")
        self.assertEqual(self.moods(), ["- 体重 71.5kg"])
        self.assertEqual(free.prompts, [])

    def test_unsure_is_asked_first(self):
        self.use({**rec(mood=3), "sure": False}, {**rec(mood=3), "sure": False})
        self.r.tick()
        self.a.handle_text("3かな?3点、2.5!2.5、今日")
        self.assertEqual((self.moods(), self.s.said[-1]), ([], "気分は3でよいですか？"))
        self.a.handle_text("はい")
        self.assertEqual(self.moods(), ["- 気分 3/5"])
        self.a.handle_text("気分は5段階でたぶん3って記録して")
        self.a.handle_text("いいえ")
        self.assertEqual(self.s.said[-1], "やめておきますね")

    def test_ai_down_guesses_but_always_asks(self):
        self.use()
        self.r.tick()
        self.a.handle_text("5段階で4")
        self.assertEqual((self.moods(), self.s.said[-1]), ([], "気分は4でよいですか？"))

    def test_other_talk_goes_on_normally(self):
        free = self.use(rec("none"))
        self.a.handle_text("気分は5って記録して")
        self.a.handle_text("5かける4は")
        self.assertEqual((self.moods(), len(self.b.calls)), (["- 気分 5/5"], 1))
        self.a.actions.body["at"] -= bodylog.FIX_SEC + 1
        self.b.answers = ["はい。"]
        self.a.handle_text("4ね")                      # 時間がたったら、言い直しとして読まない
        self.assertEqual((len(free.prompts), len(self.b.calls)), (1, 2))


class NotSavedTest(Base):
    def ask(self, by, answer, question, write=None):
        def reply(text, on_text, session_id=None, confirmed=False):
            if write:
                write.write_text("x", encoding="utf-8")
            on_text(answer)
            return brain.Result(answer=answer, spoken=[answer], by=by)
        self.b.ask, self.b.free = reply, Free()
        self.s.said.clear()
        out = self.a.handle_text(question)
        return out, " ".join(self.s.said)

    def test_brain_that_cannot_write_never_says_saved(self):
        for q in ("ベンチプレスの記録をつけて", "今日も疲れた"):
            out, said = self.ask("cloudflare", "オペレーター、記録しました。無理しないでください。", q)
            self.assertNotIn("記録しました", out + said)
            self.assertIn("まだ記録できていません", said)
            self.assertIn("無理しないで", said)

    def test_reading_back_old_records_is_fine(self):
        out, _ = self.ask("cloudflare", "昨日、体重を記録しました。", "最後に体重を測ったのはいつ？")
        self.assertIn("記録しました", out)

    def test_worker_is_checked_against_files(self):
        out, said = self.ask("codex_cmd", "ノートに追記しました。", "その方針をメモして")
        self.assertIn("まだ記録できていません", said)
        out, said = self.ask("codex_cmd", "ノートに追記しました。", "その方針をメモして", write=self.root / "方針.md")
        self.assertIn("追記しました", said)

    def test_changed_since_ignores_logs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "Data" / "ray").mkdir(parents=True)
            (root / "a.md").write_text("a")
            old = time.time() - 100
            for p in (root / "a.md", root / "Data" / "ray", root / "Data", root):
                os.utime(p, (old, old))
            began = time.time() - 50
            (root / "Data" / "ray" / "log.json").write_text("{}")
            self.assertFalse(guard.changed_since([root], began, skip=[root / "Data" / "ray"]))
            (root / "a.md").write_text("b")
            self.assertTrue(guard.changed_since([root], began, skip=[root / "Data" / "ray"]))

    def test_drop_claims_keeps_screens(self):
        t = '@画面 table {"title": "記録しました"}\n気分を記録しました。よく休んでください。'
        self.assertEqual(guard.drop_claims(t), '@画面 table {"title": "記録しました"}\n' + guard.NOT_SAVED + "よく休んでください。")


if __name__ == "__main__":
    unittest.main()
