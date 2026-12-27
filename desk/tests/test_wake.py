"""ウェイクワードの空耳対策：前のひと息（quiet_before）と Whisper の聞き直し（heard_name・confirm）"""

import array
import threading
import time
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

    def test_cue_first_then_cancel(self):  # 確かめてからだと遅い。すぐ鳴らし、違えば取り消す（2026-12-21）
        before, chunks = self.talk()
        for first, said, want in ((True, "オーケーレイ", ["cue", "wake", "audio"]), (True, "冷蔵庫", ["cue", "cancel"]),
                                  (False, "オーケーレイ", ["cue", "wake", "audio"]), (False, "冷蔵庫", [])):
            w = listener(confirm=True, said=said, fire_at=len(before))
            w.cfg["cue_first"] = first
            w.on_cue = lambda w=w: w.calls.append("cue")
            w.on_cancel = lambda w=w: w.calls.append("cancel")
            run(w, chunks)
            self.assertEqual([c if isinstance(c, str) else c[0] for c in w.calls], want, (first, said))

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

    def checked_frames(self, scores_after):
        """反応したあとの点数を決めて、聞き直しに渡った音のコマ数を返す"""
        before, chunks = self.talk()
        w = listener(confirm=True, said="レイ", fire_at=len(before))
        n = {"i": 0}
        fire = len(before)

        def score(data):
            n["i"] += 1
            k = n["i"] - fire
            return 1.0 if k == 0 else (scores_after[k - 1] if 0 < k <= len(scores_after) else 0.0)

        got = []

        def transcribe(path, cfg):
            import wave
            with wave.open(str(path)) as f:
                got.append(f.getnframes() // wake.FRAME)
            return "レイ"

        w._score, w.transcribe = score, transcribe
        run(w, chunks)
        return got[0]

    def test_check_waits_for_end_of_call(self):  # 「オーケー」で反応しても、「レイ」まで入れて聞き直す（2026-12-21）
        need = round(0.3 / wake.FRAME_SEC)
        quick = self.checked_frames([0.0] * 20)
        slow = self.checked_frames([0.9] * (need + 2) + [0.1] * 20)  # 点数が高いあいだは、言い終えていない
        self.assertEqual(slow - quick, 3)  # 高い2コマのあと、下がったコマまで入れる
        capped = self.checked_frames([0.9] * 30)
        self.assertEqual(capped - quick, wake.END_WAIT)

    def test_hint_rescues_fast_call(self):  # 早口の「オケレイ」は、ヒント無しだと「お気に入りください」になる（2026-12-17）
        w, seen = self.hinted("お気に入りください", "オーケーレイ。")
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])
        self.assertEqual(seen, ["オーケーレイ。レイ、起きて。"])  # ヒントつきの1回だけ（2回だと、合図が3秒遅れた）

    def test_repeated_call_is_ok(self):
        w, _ = self.hinted("", "オーケーレイ。オーケーレイ。")
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])

    def test_noise_copying_hint_is_not_call(self):  # 雑音は、ヒントの全部をそのまま書き写す
        w, _ = self.hinted("", "オーケーレイ。レイ、起きて。")
        self.assertEqual(w.calls, [])

    def test_loose_check(self):  # 反応をゆるめた（2026-12-21）：「オーケー」で始まる短い声・呼び名が1語で入っている声も通す
        for said in ("オーケー、アカリ。", "OKで。", "レイ、天気は？"):
            w, _ = self.hinted("", said)
            self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"], said)

    def test_hint_needs_call(self):
        for said in ("ちょっと待って。", "お気に入りの方がいいです。", "オーケー、それで明日の会議の件だけど。", ""):
            w, _ = self.hinted("", said)
            self.assertEqual(w.calls, [], said)

    def test_no_hint_plain_check(self):
        w, seen = self.hinted("お気に入りください", "オーケーレイ。", hint="")
        self.assertEqual(w.calls, [])
        self.assertEqual(seen, [""])

    def slow_check(self, said, limit, tap=None):
        """聞き取りより遅く終わる聞き直し（0.3秒かかる）"""
        before, chunks = self.talk()
        w = listener(confirm=True, fire_at=len(before))
        w.cfg["cue_first"] = True
        w.on_cancel = lambda: w.calls.append("cancel")
        w.on_cue = lambda: w.calls.append("cue")
        w._keep = lambda hit, kind, *a: w.calls.append(kind)

        def slow(path, cfg):
            if tap is not None:
                tap.recording = True
            time.sleep(0.3)
            return said

        w.tap, w.transcribe = tap, slow
        with mock.patch.object(wake, "CHECK_WAIT", limit):
            run(w, chunks)
        return [c if isinstance(c, str) else c[0] for c in w.calls]

    def test_false_wake_makes_no_sound(self):  # 空耳で何度も鳴った（2026-12-27）。画面だけ先に出し、音は確かめてから
        for said, want in (("おめでとうございます。", ["hint", "cancel"]), ("オーケーレイ", ["hint", "cue", "wake", "audio"])):
            before, chunks = self.talk()
            w = listener(confirm=True, said=said, fire_at=len(before))
            for name in ("hint", "cue", "cancel"):
                setattr(w, f"on_{name}", lambda w=w, name=name: w.calls.append(name))
            run(w, chunks)
            self.assertEqual([c if isinstance(c, str) else c[0] for c in w.calls], want, said)

    def test_slow_check_is_waited(self):  # 遅くても、答えが出てから決める（2026-12-26）
        self.assertEqual(self.slow_check("オーケーレイ", 10), ["cue", "wake", "pos", "audio"])
        self.assertEqual(self.slow_check("本回るやつだべ", 10), ["cue", "neg", "cancel"])

    def test_check_never_ends_is_not_called(self):  # 確かめられない声には答えない。空耳としてもためない
        self.assertEqual(self.slow_check("オーケーレイ", 0.1), ["cue", "cancel"])

    def test_key_during_slow_check(self):  # 待っているあいだにキーを押したら、キーのほうを使う
        self.assertEqual(self.slow_check("オーケーレイ", 10, mock.Mock(recording=False)), ["cue"])

    def test_whisper_fails_counts_as_called(self):
        before, chunks = self.talk()
        w = listener(confirm=True, fire_at=len(before))

        def broken(path, cfg):
            raise RuntimeError("no engine")

        w.transcribe = broken
        run(w, chunks)
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])


class CameraModeTest(unittest.TestCase):
    """カメラモードの間は、呼び名を聞かない（空耳でカメラモードが終わった。2026-12-26）"""

    def test_wake_is_off_during_camera_mode(self):
        import threading
        import types
        from ray.app import Assistant
        a = types.SimpleNamespace(busy=threading.Event(), live=None)
        self.assertFalse(Assistant.wake_off(a))                    # カメラモードを使わない設定
        a.live = types.SimpleNamespace(active=True)
        self.assertTrue(Assistant.wake_off(a))
        a.live.active = False                                      # 終わったら、また呼べる
        self.assertFalse(Assistant.wake_off(a))
        a.driver = types.SimpleNamespace(on=True)                  # 操作モードの間も、呼び名を聞かない
        self.assertTrue(Assistant.wake_off(a))
        a.driver.on = False
        a.busy.set()
        self.assertTrue(Assistant.wake_off(a))


if __name__ == "__main__":
    unittest.main()
