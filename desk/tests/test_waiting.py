"""待ち時間の埋め方：「クロードに接続します」と言い、長く黙ったら、いま何をしているかを言う（2026-12-15）"""
import time
import unittest

from ray import brain, local, waiting
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_ray import FakeSpeaker, cfg


class SpokenTest(unittest.TestCase):
    def test_progress_lines_become_short_speech(self):
        self.assertEqual(waiting.spoken("ウェブで調べています：「天気」"), "ウェブで調べています。")
        self.assertEqual(waiting.spoken("読んでいます：desk／local.py"), "ファイルを読んでいます。")
        self.assertEqual(waiting.spoken("探しています：「foo」（rayの中）"), "ファイルの中を探しています。")
        self.assertEqual(waiting.spoken("ファイルを探しています"), "ファイルを探しています。")
        self.assertEqual(waiting.spoken("ページを読んでいます：example.com"), "ウェブのページを読んでいます。")
        self.assertEqual(waiting.spoken("手順 1/3：bを直しています"), "3つの手順のうち、1つ終わりました。")

    def test_unknown_lines_say_nothing(self):
        for s in ("Claude に頼みました", "Codex に頼みました（ファイルを見て作業します）", "Mystery を使っています", ""):
            self.assertEqual(waiting.spoken(s), "", s)

    def test_no_alphabet_in_speech(self):
        for _, line in waiting._SPOKEN:
            self.assertNotRegex(line, r"[A-Za-z]")

    def test_connecting_echoes_the_request(self):
        # AI を起こすときは、頼みを言い返して、中身に合ったひとことを言う。どの AI かは言わない（2026-12-15）
        cases = {"明日の予定を教えて": "明日の予定ですね。確認します。",
                 "レイ、今月の家計は？": "今月の家計ですね。確認します。",
                 "東京の天気は？": "東京の天気ですね。調べてみます。",
                 "ブラックホールって何": "ブラックホールですね。少々お待ちください。",
                 "量子コンピューターの仕組みを説明して": "量子コンピューターの仕組みですね。少々お待ちください。",
                 "テストが落ちる原因を直して": "テストが落ちる原因ですね。見てみます。"}
        for q, want in cases.items():
            self.assertEqual(waiting.connecting(q), waiting.MARK + want, q)

    def test_hard_to_echo_says_only_the_line(self):
        cases = {"それを直して": "見てみます。",  # 指す言葉だけ
                 "なんでレイの声が出ないのか調べて": "調べてみます。",  # 名詞で終わらない
                 "このパイソンのコードをレビューして": "見てみます。",
                 "家計を集計するときに使っている表の列の並びを全部見直して": "確認します。",  # 長い
                 "最新のニュースを調べて": "最新のニュースですね。調べてみます。",
                 "rayを再起動": "少々お待ちください。",  # 英字は言い返さない
                 "10秒のタイムを設定": "少々お待ちください。",  # 「〜を〜する」の形は言い返さない
                 "はい": "わかりました。", "2": "わかりました。",  # 返事は言い返さない
                 "ピンチズームできないようにして": "やってみます。"}
        for q, want in cases.items():
            self.assertTrue(waiting.connecting(q).endswith(want), q)
            if "ですね" not in want:
                self.assertEqual(waiting.connecting(q), waiting.MARK + want, q)

    def test_name_rides_on_the_mark(self):
        t = waiting.connecting("明日の予定を教えて", "claude")
        self.assertEqual(waiting.split(t), ("クロード", "明日の予定ですね。確認します。"))
        self.assertEqual(waiting.split(waiting.MARK), ("", ""))
        self.assertIsNone(waiting.split("クロードの答えです。"))

    def test_lines_have_no_ai_names(self):
        for _, line in waiting.CONNECTING_RULES:
            self.assertNotRegex(line, r"[A-Za-z]|クロード|コーデックス|接続")


def waiter(**kw):
    log = []
    w = waiting.Waiting(lambda t: log.append(("say", t)), lambda: log.append("on"), lambda: log.append("off"),
                        show=lambda on: log.append(("show", on)), tick=0.01, **kw)
    return w, log


def until(cond, sec=2.0):
    end = time.monotonic() + sec
    while time.monotonic() < end and not cond():
        time.sleep(0.01)
    return cond()


class WaitingTest(unittest.TestCase):
    def test_sound_runs_until_first_voice(self):
        w, log = waiter()
        w.begin()
        w.begin()  # 2回目は何もしない
        self.assertEqual(log, ["on", ("show", True)])
        w.heard()
        w.heard()  # 止めるのも1回だけ
        w.end()
        self.assertEqual(log, ["on", ("show", True), "off", ("show", False)])

    def test_nothing_before_begin(self):
        w, log = waiter()
        w.heard()
        w.end()
        self.assertEqual(log, [])

    def test_long_silence_says_what_it_is_doing(self):
        w, log = waiter(first=0.05, again=0.05)
        w.begin()
        w.step("ウェブで調べています：「天気」")
        self.assertTrue(until(lambda: sum(1 for x in log if x[0] == "say") == 2))
        w.end()
        says = [x[1] for x in log if x[0] == "say"]
        self.assertEqual(says, ["ウェブで調べています。", "もう少しかかります。"])  # 同じことは2度言わない
        self.assertLess(log.index("off"), log.index(("say", "ウェブで調べています。")))  # 処理音を止めてから言う
        time.sleep(0.1)
        self.assertEqual(len([x for x in log if x[0] == "say"]), 2)  # 2回まで

    def test_new_work_is_mentioned_the_second_time(self):
        w, log = waiter(first=0.05, again=0.1)
        w.begin()
        self.assertTrue(until(lambda: ("say", waiting.STILL) in log))
        w.step("読んでいます：x／Inbox.md")
        self.assertTrue(until(lambda: ("say", "もう少しかかります。ファイルを読んでいます。") in log))
        w.end()

    def test_long_wait_names_the_ai(self):
        # 長く待たせたときは、どの AI に頼んだかも言ってよい（2026-12-15）
        w, log = waiter(first=0.05, again=10)
        w.begin("クロード")
        w.step("ウェブで調べています：「天気」")
        self.assertTrue(until(lambda: ("say", "クロードに接続しています。ウェブで調べています。") in log), log)
        w.end()

    def test_name_follows_the_handoff(self):
        w, log = waiter(first=0.1, again=10)
        w.begin("クロード")
        w.begin("コーデックス")  # 上限などで別の AI に回った
        self.assertTrue(until(lambda: ("say", "コーデックスに接続しています。まだ調べています。") in log), log)
        w.end()

    def test_voice_resets_the_silence(self):
        w, log = waiter(first=0.15)
        w.begin()
        for _ in range(4):
            time.sleep(0.06)
            w.heard()  # AI が話し続けている間は、待ちのひとことは言わない
        w.end()
        time.sleep(0.2)
        self.assertFalse(any(x[0] == "say" for x in log if isinstance(x, tuple)))


class SlowBrain:
    """「接続します」と言い、黙ったまま少し待ってから答える頭"""

    def __init__(self, first, mark=waiting.MARK + waiting.CONNECTING_ELSE, sleep=0.3):
        self.first, self.mark, self.sleep = first, mark, sleep

    def ask(self, text, on_text, session_id=None, confirmed=False):
        on_text(self.mark)
        time.sleep(self.sleep)
        on_text("答えです。")
        return brain.Result(answer="答えです。", session_id="s", spoken=["答えです。"])

    def cancel(self):
        pass


class AssistantWaitTest(unittest.TestCase):
    def setUp(self):
        self.orig = waiting.FIRST, waiting.AGAIN
        waiting.FIRST = waiting.AGAIN = 0.1

    def tearDown(self):
        waiting.FIRST, waiting.AGAIN = self.orig

    def run_ask(self, mark, chat=False):
        sp = FakeSpeaker()
        a = Assistant(cfg(), SlowBrain(None, mark), sp, StateHub(), log=lambda *x, **k: None)
        local.STYLE.chat = chat
        try:
            a.handle_text("量子コンピューターの仕組み")
        finally:
            local.STYLE.chat = False
        return sp.said

    def test_connecting_is_spoken_then_filler(self):
        said = self.run_ask(waiting.MARK + waiting.CONNECTING_ELSE)
        self.assertEqual(said[0], "少々お待ちください。")
        self.assertIn(waiting.STILL, said)
        self.assertEqual(said[-1], "答えです。")

    def test_mark_is_silent_but_still_counts(self):
        said = self.run_ask(waiting.MARK)
        self.assertNotIn(waiting.MARK, said)
        self.assertIn(waiting.STILL, said)

    def test_chat_says_nothing_extra(self):
        said = self.run_ask(waiting.MARK + waiting.CONNECTING_ELSE, chat=True)
        self.assertNotIn("少々お待ちください。", said)
        self.assertNotIn(waiting.STILL, said)
