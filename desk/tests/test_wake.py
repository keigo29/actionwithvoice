"""ウェイクワードの空耳対策：前のひと息（quiet_before）と Whisper の聞き直し（heard_name・confirm）"""

import array
import threading
import unittest
from unittest import mock

from ray import wake
from ray.config import DEFAULTS

LOUD, QUIET, TV = 3000, 50, 1000


def frame(level: int) -> bytes:
    return array.array("h", [level] * wake.FRAME).tobytes()


def frames(level: int, sec: float) -> list[bytes]:
    return [frame(level)] * round(sec / wake.FRAME_SEC)


class QuietBeforeTest(unittest.TestCase):
    def levels(self, *parts):
        out = []
        for level, sec in parts:
            out += [float(level)] * round(sec / wake.FRAME_SEC)
        return out

    def test_pause_then_name_passes(self):
        self.assertTrue(wake.quiet_before(self.levels((LOUD, 2), (QUIET, 0.5), (LOUD, 0.6)), 0.3, 1.2))

    def test_name_in_the_middle_of_talk_is_stopped(self):
        self.assertFalse(wake.quiet_before(self.levels((LOUD, 3)), 0.3, 1.2))

    def test_short_breath_is_not_enough(self):
        self.assertFalse(wake.quiet_before(self.levels((LOUD, 2), (QUIET, 0.16), (LOUD, 0.6)), 0.3, 1.2))

    def test_voice_louder_than_tv_passes(self):
        self.assertTrue(wake.quiet_before(self.levels((TV, 3), (LOUD * 2, 0.6)), 0.3, 1.2))

    def test_off_and_just_opened(self):
        self.assertTrue(wake.quiet_before(self.levels((LOUD, 3)), 0, 1.2))
        self.assertTrue(wake.quiet_before(self.levels((LOUD, 0.5)), 0.3, 1.2))  # 足りない分は静かだったとみなす


class HeardNameTest(unittest.TestCase):
    names = DEFAULTS["wake"]["names"]

    def test_calls(self):
        for t in ["レイ", "レイ。", "ヘイ、レイ", "ヘイレイ", "ねえレイ", "Hey, Ray.", "ray", "レイ、明日の天気は",
                  "Rayに聞きたい", "礼", "零。", "れい",
                  # 長い呼び名（2026-12-16）：オーケーレイ・レイ起きて
                  "オーケーレイ", "オッケーレイ、天気", "OK Ray", "オーケーれい", "レイ起きて", "れい起きて", "零、起きて",
                  "OK らえ", "オーケーレー"]:
            self.assertTrue(wake.heard_name(t, self.names), t)

    def test_not_calls(self):
        for t in ["", "冷蔵庫", "きれい", "きれいだね", "プレイ", "レイアウト", "array", "rays", "例えば", "お礼を言う",
                  "整理しよう", "ご視聴ありがとうございました", "オーケー例えば", "れいぞうこ", "礼儀正しい", "オーケー",
                  "オーケーです", "OK らえない", "OK ラーメン", "で起きて"]:
            self.assertFalse(wake.heard_name(t, self.names), t)


class FakeStream:
    def __init__(self, chunks):
        self.chunks = list(chunks)

    def read(self, n):
        if not self.chunks:
            raise StopIteration
        return self.chunks.pop(0), False


def listener(confirm=False, said="レイ", fire_at=None):
    """マイクを開かずに作る。fire_at コマ目で openWakeWord が反応したことにする"""
    w = wake.WakeListener.__new__(wake.WakeListener)
    w.stop_flag = threading.Event()
    w.cfg = dict(DEFAULTS["wake"], threshold=0.5)
    w.full_cfg = {"stt": {"prompt": "Cmd"}, "wake": w.cfg}
    w.confirm = confirm
    w.is_busy = lambda: False
    w.tap = None
    w.model = mock.Mock()
    w.calls = []
    w.on_wake = lambda: w.calls.append("wake")
    w.on_audio = lambda audio: w.calls.append(("audio", len(audio)))
    w.seen_cfg = []

    def transcribe(path, cfg):
        w.seen_cfg.append(cfg)
        return said

    w.transcribe = transcribe
    count = {"n": 0}

    def score(data):
        count["n"] += 1
        return 1.0 if count["n"] == fire_at else 0.0

    w._score = score
    return w


def run(w, chunks):
    with mock.patch("builtins.print"):
        with unittest.TestCase().assertRaises(StopIteration):
            w._loop(FakeStream(chunks))


class LoopTest(unittest.TestCase):
    # 1.5秒しゃべる → 0.5秒の間 → 「レイ」0.6秒（ここで反応）→ 用件1秒 → 1.5秒黙る
    def talk(self):
        before = frames(LOUD, 1.5) + frames(QUIET, 0.5) + frames(LOUD, 0.6)
        return before, before + frames(LOUD, 1) + frames(QUIET, 1.5)

    def test_called_after_a_breath(self):
        before, chunks = self.talk()
        w = listener(fire_at=len(before))
        run(w, chunks)
        self.assertEqual(w.calls[0], "wake")
        self.assertEqual(w.calls[1][0], "audio")

    def test_no_breath_no_wake(self):
        chunks = frames(LOUD, 4) + frames(QUIET, 1.5)
        w = listener(fire_at=30)
        run(w, chunks)
        self.assertEqual(w.calls, [])
        w.model.reset.assert_called()

    def test_whisper_says_name(self):
        before, chunks = self.talk()
        w = listener(confirm=True, said="ヘイ、レイ", fire_at=len(before))
        run(w, chunks)
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])
        self.assertEqual(w.seen_cfg[0]["stt"]["prompt"], "")  # ヒントの言葉は渡さない

    def test_cue_comes_before_check_and_is_cancelled(self):  # 合図はすぐ・違ったら取り消す（2026-12-21）
        before, chunks = self.talk()
        for said, want in (("オーケーレイ", ["cue", "wake", "audio"]), ("冷蔵庫", ["cue", "cancel"])):
            w = listener(confirm=True, said=said, fire_at=len(before))
            w.on_cue = lambda w=w: w.calls.append("cue")
            w.on_cancel = lambda w=w: w.calls.append("cancel")
            run(w, chunks)
            self.assertEqual([c if isinstance(c, str) else c[0] for c in w.calls], want, said)

    def test_whisper_says_something_else(self):
        before, chunks = self.talk()
        w = listener(confirm=True, said="冷蔵庫", fire_at=len(before))
        run(w, chunks)
        self.assertEqual(w.calls, [])

    def hinted(self, first, second, hint="オーケーレイ。レイ、起きて。"):
        before, chunks = self.talk()
        w = listener(confirm=True, fire_at=len(before))
        w.cfg["confirm_hint"] = hint
        seen = []

        def transcribe(path, cfg):
            seen.append(cfg["stt"]["prompt"])
            return second if cfg["stt"]["prompt"] else first

        w.transcribe = transcribe
        run(w, chunks)
        return w, seen

    def test_hint_rescues_fast_call(self):  # 早口の「オケレイ」が「お気に入りください」になった（2026-12-17）
        w, seen = self.hinted("お気に入りください", "オーケーレイ。")
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])
        self.assertEqual(seen, ["", "オーケーレイ。レイ、起きて。"])

    def test_hint_not_used_for_noise(self):  # 雑音はヒントがあると「レイ、起きて」に化けるので、1回目が空なら聞かない
        w, seen = self.hinted("", "レイ、起きて。")
        self.assertEqual(w.calls, [])
        self.assertEqual(seen, [""])

    def test_hint_needs_whole_phrase(self):
        w, _ = self.hinted("例を挙げて", "レイを挙げて。")
        self.assertEqual(w.calls, [])

    def test_no_hint_no_second_try(self):
        w, seen = self.hinted("お気に入りください", "オーケーレイ。", hint="")
        self.assertEqual(w.calls, [])
        self.assertEqual(seen, [""])

    def test_whisper_fails_counts_as_called(self):
        before, chunks = self.talk()
        w = listener(confirm=True, fire_at=len(before))

        def broken(path, cfg):
            raise RuntimeError("no engine")

        w.transcribe = broken
        run(w, chunks)
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])


if __name__ == "__main__":
    unittest.main()
