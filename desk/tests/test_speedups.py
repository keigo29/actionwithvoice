"""応答を速くする直し（2026-12-21）：雑談の振り分け・雑音の聞き取り・録音の終わり・Codex の指示・調べものを裏で"""

import threading
import unittest

from ray import codex, local, stt
from ray.app import Assistant
from ray.audio import SilenceDetector
from ray.ui import StateHub
from tests.test_ray import FakeSpeaker
from tests.test_search import RAMEN, Base, FakeNet

PROMPT = "クロード、クロードコード、レイ、ジェミニ、ソースコード、コミット、プッシュ、筋トレ、家計"


class ChatRouteTest(unittest.TestCase):
    def test_good_morning_inside_small_talk_is_not_work(self):
        self.assertFalse(local.needs_claude("お、起きたじゃん。おはようれ。"))
        # 「おはよう」だけは、これまでどおり朝のまとめ（画面つき）
        self.assertTrue(local.needs_claude("おはよう"))
        self.assertTrue(local.needs_claude("おはようございます。"))
        self.assertTrue(local.needs_claude("朝のまとめ"))


class SttTest(unittest.TestCase):
    def test_hint_words_in_a_row_are_an_echo(self):
        s = "ファンスコード、コミット、プッシュ、筋トレ、家計、横浜、東神奈川、桜木町。"
        self.assertTrue(stt.echoes_prompt(s, PROMPT))
        self.assertTrue(stt.echoes_prompt("お希望クロードを使ってレイジェミニ、ソースコード、プッシュ、筋トレ、家計、金メモ", PROMPT))

    def test_real_requests_with_hint_words_are_kept(self):
        for s in ["クロードでコミットしてプッシュして", "今日の筋トレのログは?", "家計を見せて", "レイ"]:
            self.assertFalse(stt.echoes_prompt(s, PROMPT), s)

    def test_unsure_only_when_every_segment_is_bad(self):
        bad = {"avg_logprob": -1.4, "no_speech_prob": 0.2, "compression_ratio": 1.1}
        noise = {"avg_logprob": -0.7, "no_speech_prob": 0.9, "compression_ratio": 1.0}
        good = {"avg_logprob": -0.3, "no_speech_prob": 0.1, "compression_ratio": 1.2}
        self.assertTrue(stt.unsure([bad], {}))
        self.assertTrue(stt.unsure([bad, noise], {}))
        self.assertFalse(stt.unsure([bad, good], {}))
        self.assertFalse(stt.unsure([], {}))
        self.assertFalse(stt.unsure([{"avg_logprob": -1.07, "compression_ratio": 0.8}], {}))  # 短い「OKで」は残す
        self.assertTrue(stt.unsure([{"avg_logprob": -0.06, "compression_ratio": 3.1}], {}))  # 「お気に入り、お気に入り、…」
        self.assertFalse(stt.unsure([bad], {"drop_unsure": False}))  # 呼び名の確かめでは捨てない


class NoisyRoomTest(unittest.TestCase):
    def test_steady_room_noise_counts_as_quiet(self):
        # 部屋の雑音（700）が threshold（500）を超えていても、15秒まで録り続けない
        d = SilenceDetector(0.1, threshold=500, silence_sec=0.5, max_sec=15, wait_sec=5)
        for _ in range(5):
            d.feed(4000)  # 話す
        n = 0
        while not d.feed(700):
            n += 1
            self.assertLess(n, 30)
        self.assertLess(d.elapsed, 2.0)

    def test_quiet_room_is_unchanged(self):
        d = SilenceDetector(0.1, threshold=500, silence_sec=0.3, max_sec=5, wait_sec=1)
        for lv in [50, 60, 1000, 900, 1200, 800]:
            self.assertFalse(d.feed(lv))
        self.assertTrue(d.spoke)
        self.assertEqual(d.level_bar(), 500)


class CodexCheatsheetTest(unittest.TestCase):
    def _prompt(self, files):
        import tempfile

        from ray import config

        got = {}

        class Proc:
            returncode = 0

            def communicate(self, prompt):
                got["prompt"] = prompt
                return "答えです。", ""

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            c = config.load("/nonexistent.toml")
            c["cmd_dir"] = d
            c["codex"]["enabled"] = True
            b = codex.CodexBrain(c, popen=lambda *a, **k: Proc(), run=lambda *a, **k: None, pull=lambda *_: None)
            b.ask("今日の筋トレのログは?", lambda t: None, where="cmd", files=files)
            sheet = codex.cheatsheet.text(c).strip()
        return got["prompt"], sheet

    def test_cheatsheet_only_when_codex_has_to_look_around(self):
        with_files, sheet = self._prompt({"Data/workout.md": "スクワット 3セット"})
        without, _ = self._prompt({})
        if not sheet:
            self.skipTest("早見表がない")
        head = sheet.splitlines()[0]  # 早見表の見出し（Cmd の場所は回ごとに違うので、見出しで見る）
        self.assertNotIn(head, with_files)  # Ray が先に読んで渡した：探さないので要らない
        self.assertIn(head, without)


class BackgroundSearchTest(Base):
    def test_voice_search_answers_now_and_reports_later(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, claude = self.hybrid(net)
        h.bg_brains = lambda: (h.search, h.gemini, None)
        got, done = [], threading.Event()
        h.on_report = lambda *a: (got.append(a), done.set())
        said = []
        res = h.ask("近くの家系ラーメン教えて", said.append)
        self.assertEqual(res.by, "search_later")
        self.assertEqual(said, [local.SEARCH_LATER])
        self.assertTrue(done.wait(5))
        q, report, answer, by = got[0]
        self.assertEqual(q, "近くの家系ラーメン教えて")
        self.assertIn("吉村家", answer)
        self.assertEqual(by, "gemini")
        self.assertIn("@画面 sources", report)  # 調べたページの一覧も、知らせるときに画面へ
        self.assertEqual(h.history[-1][2], "gemini")  # 「詳しく」の続きに使える
        self.assertFalse(claude.calls if hasattr(claude, "calls") else [])

    def test_chat_searches_right_away(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        h.on_report = lambda *a: self.fail("チャットは裏に回さない")
        local.STYLE.chat = True
        try:
            res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        finally:
            local.STYLE.chat = False
        self.assertEqual(res.by, "gemini")

    def test_switch_off(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        h.cfg["search"]["background"] = False
        h.on_report = lambda *a: self.fail("切ってあるときは裏に回さない")
        self.assertEqual(h.ask("近くの家系ラーメン教えて", lambda t: None).by, "gemini")

    def test_assistant_announces_report_and_pushes(self):
        net = FakeNet()
        h, _ = self.hybrid(net)
        a = Assistant(self.cfg, h, FakeSpeaker(), StateHub(), log=lambda *x, **k: None)
        self.assertEqual(h.on_report, a.report)
        notes, pushes = [], []
        a.notify = lambda text, title="", source="n8n": notes.append((text, title, source))

        class Push:
            def notify_later(self, *args, **kw):
                pushes.append((args, kw))
        a.push = Push()
        a.report("近くの家系ラーメン教えて", "@画面 sources {\"items\": []}\n横浜駅の吉村家があります。", "横浜駅の吉村家があります。", "gemini")
        text, title, source = notes[0]
        self.assertTrue(text.startswith("近くの家系ラーメン教えてについて、調べがつきました。"))
        self.assertIn("@画面 sources", text)
        self.assertEqual(source, "ray")
        self.assertEqual(pushes[0][0][0], "調べがつきました")
        a.report("何か", "", "", "")
        self.assertIn("調べきれませんでした", notes[1][0])


if __name__ == "__main__":
    unittest.main()
