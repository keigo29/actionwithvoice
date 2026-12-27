"""空耳から学び直す（段階1）：空耳・本物の呼びかけをためる・しきい値の提案・「呼んでないよ」・しきい値を変える/戻す"""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from ray import wake, wakelog
from tests.test_intent import make_cfg
from tests.test_wake import LOUD, QUIET, frames, listener, run

T0 = 1_765_700_000.0  # 2025-12-14 ごろ（時刻はなんでもよい）


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_cfg(Path(tmp.name))
        self.cfg["wake"]["enabled"] = True
        self.clock = Clock()
        self.s = wakelog.Samples(self.cfg, clock=self.clock)

    def fill(self, pos, neg):
        for i, p in enumerate(pos):
            self.s.add("pos", "whisper", 0.5, p, at=T0 + i * 100)
        for i, n in enumerate(neg):
            self.s.add("neg", "whisper", 0.5, n, text="冷蔵庫", at=T0 + 5000 + i * 100)


class SamplesTest(Base):
    def test_add_and_daily_cap(self):
        self.cfg["wake"]["daily_max"] = 2
        for _ in range(3):
            self.clock.t += 60
            self.s.add("neg", "whisper", 0.55, 0.6, text="きれい")
        rows = wakelog.load(self.cfg)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["text"], "きれい")
        self.assertEqual(rows[0]["features"], "")  # 特徴が無いときは空
        self.assertEqual(rows[0]["audio"], "")  # 生の音は残さない（既定）

    def test_recalled_right_after_marks_unsure(self):
        self.s.add("neg", "whisper", 0.6, 0.6, text="霊が", at=T0)
        self.s.add("pos", "whisper", 0.9, 0.9, at=T0 + 5)  # 5秒後に呼び直して通った
        self.s.add("neg", "whisper", 0.6, 0.6, at=T0 + 100)
        self.s.add("pos", "whisper", 0.9, 0.9, at=T0 + 130)  # 30秒後：別の話
        kinds = [r["kind"] for r in wakelog.load(self.cfg)]
        self.assertEqual(kinds, ["unsure", "pos", "neg", "pos"])

    def test_off(self):
        self.cfg["wake"]["collect"] = False
        self.assertIsNone(self.s.add("neg", "whisper", 0.6))
        self.assertEqual(wakelog.load(self.cfg), [])

    def test_audio_kept_only_when_asked_and_purged(self):
        self.cfg["wake"]["keep_audio"] = True
        row = self.s.add("neg", "whisper", 0.6, audio=b"\0\0" * 1600, at=T0)
        path = wakelog.home(self.cfg) / row["audio"]
        self.assertTrue(path.exists())
        self.s.add("neg", "whisper", 0.6, at=T0 + 8 * 86400)  # 8日後に足すと、7日を過ぎた音は消える
        self.assertFalse(path.exists())
        self.assertEqual(wakelog.load(self.cfg)[0]["audio"], "")

    def test_features_saved_without_pickle(self):
        try:
            import numpy as np
        except ImportError:
            self.skipTest("numpy が無い")
        row = self.s.add("neg", "whisper", 0.6, features=np.ones((1, 16, 96)), at=T0)
        arr = np.load(wakelog.home(self.cfg) / row["features"], allow_pickle=False)
        self.assertEqual(arr.shape, (16, 96))
        self.assertEqual(self.s.add("neg", "whisper", 0.6, features=np.ones((3, 5)), at=T0 + 1)["features"], "")

    def test_broken_lines_are_skipped(self):
        self.s.add("pos", "whisper", 0.9, at=T0)
        p = wakelog.home(self.cfg) / "samples.jsonl"
        p.write_text(p.read_text() + "{壊れた\n" + json.dumps({"at": "x", "kind": "pos"}) + "\n", encoding="utf-8")
        self.assertEqual(len(wakelog.load(self.cfg)), 1)

    def test_not_called(self):
        self.s.add("pos", "whisper", 0.8, at=T0)
        self.assertFalse(wakelog.not_called(self.cfg, T0 + 120))  # 時間がたちすぎ
        self.assertTrue(wakelog.not_called(self.cfg, T0 + 20))
        row = wakelog.load(self.cfg)[0]
        self.assertEqual((row["kind"], row["why"]), ("neg", "said_not_called"))


class SuggestTest(Base):
    def test_separated_scores_give_a_threshold(self):
        self.fill(pos=[0.8 + i * 0.015 for i in range(12)], neg=[0.5 + i * 0.015 for i in range(12)])
        s = wakelog.suggest(wakelog.load(self.cfg), 0.5)
        self.assertEqual((s["pos"], s["neg"]), (12, 12))
        self.assertLessEqual(s["threshold"], 0.8 - wakelog.MARGIN + 1e-9)  # 本物のいちばん低い点より下
        self.assertEqual(s["removed"], sum(1 for i in range(12) if 0.5 + i * 0.015 < s["threshold"]))
        report = wakelog.report(self.cfg, now=T0 + 10000)
        self.assertIn(f"しきい値を {s['threshold']:g} にすると", report)
        self.assertIn("0.8台", report)

    def test_overlap_or_too_few(self):
        self.fill(pos=[0.9] * 5, neg=[0.6] * 12)
        self.assertIsNone(wakelog.suggest(wakelog.load(self.cfg), 0.5)["threshold"])
        self.assertIn("10件ずつ要ります", wakelog.report(self.cfg, now=T0 + 10000))
        self.fill(pos=[0.55] * 10, neg=[0.6] * 0)
        self.assertIsNone(wakelog.suggest(wakelog.load(self.cfg), 0.5)["threshold"])  # 本物が低い：上げられない

    def test_blocked_real_calls_hint(self):
        for i in range(3):
            self.s.add("pos", "no_pause", 0.7, at=T0 + i)
        self.assertIn("quiet_before を小さく", wakelog.report(self.cfg, now=T0 + 100))

    def test_apply_use_saved_reset(self):
        wakelog.apply(self.cfg, 0.65)
        cfg2 = make_cfg(Path(self.cfg["ui"]["ray_dir"]).parent)
        wakelog.use_saved(cfg2)
        self.assertEqual(cfg2["wake"]["threshold"], 0.65)
        self.assertEqual(wakelog.saved(self.cfg)["prev"], 0.5)
        wakelog.reset(self.cfg, 0.5)
        self.assertEqual(self.cfg["wake"]["threshold"], 0.5)
        self.assertEqual(wakelog.saved(self.cfg), {})
        with self.assertRaises(ValueError):
            wakelog.apply(self.cfg, 1.5)


class VoiceTest(Base):
    def test_not_called_and_tune_with_yes(self):
        v = wakelog.WakeVoice(self.cfg, clock=self.clock)
        self.assertIsNone(v.handle("呼んでないよ"))  # 直前の呼びかけが無い：ふつうの頼みへ
        self.s.add("pos", "whisper", 0.8, at=T0 - 10)
        self.assertIn("空耳として覚えて", v.handle("呼んでないよ"))
        self.fill(pos=[0.85] * 12, neg=[0.55] * 12)
        said = v.handle("空耳を減らして")
        self.assertIn("「はい」と言ってください", said.replace("『", "「").replace("』", "」"))
        self.assertIn("しきい値を", v.handle("はい"))
        self.assertGreater(self.cfg["wake"]["threshold"], 0.5)

    def test_off_when_wake_is_off(self):
        self.cfg["wake"]["enabled"] = False
        self.assertIsNone(wakelog.WakeVoice(self.cfg).handle("呼んでないよ"))

    def test_asks_my_own_name(self):
        v = wakelog.WakeVoice(self.cfg, clock=self.clock)
        self.cfg["wake"].update(model="/m/ray.onnx", confirm_hint="オーケーレイ。レイ、起きて。")
        for q in ("今のウェイクワードはなんだと", "例のウェイクワードは", "レイのウェイクワードは？", "ウェイクワードは何？", "ウェイクワードを教えて",
                  "君の呼び名は何ですか？", "なんて呼べばいいの？"):
            self.assertEqual(v.handle(q), "私を呼ぶ言葉は、「オーケーレイ」か、「レイ、起きて」です。", q)
        for q in ("ウェイクワードとは", "ウェイクワードって何", "ウェイクワードどうなった？", "ウェイクワードの設定をしたいどんな手順が必要", "アレクサのウェイクワードは何？",
                  "ウェイクワードを変えて", "この花の呼び名は？"):
            self.assertIsNone(v.handle(q), q)
        self.cfg["wake"].update(model="hey_jarvis")
        self.assertIn("「ヘイ、ジャービス」です", v.handle("ウェイクワードは？"))
        self.cfg["wake"]["enabled"] = False
        self.assertIn("呼び名では呼べない設定", v.handle("ウェイクワードは？"))

    def test_actions_route(self):
        from ray import actions
        self.cfg["actions"]["enabled"] = True
        a = actions.Actions(self.cfg, pull=lambda r: None, push=lambda *x: None)
        a.wake.clock = self.clock
        self.s.add("pos", "whisper", 0.8, at=T0 - 5)
        self.assertEqual(a.run("今のは呼んでない").log, {"name": "wake"})


class ListenerTest(Base):
    """ウェイクワードの聞き取りから、ためるところまで"""

    def talk(self):
        before = frames(LOUD, 1.5) + frames(QUIET, 0.5) + frames(LOUD, 0.6)
        return before, before + frames(LOUD, 1) + frames(QUIET, 1.5)

    def make(self, **kw):
        w = listener(**kw)
        w.samples = self.s
        return w

    def test_false_trigger_is_kept_as_neg(self):
        before, chunks = self.talk()
        w = self.make(confirm=True, said="冷蔵庫", fire_at=len(before))
        run(w, chunks)
        rows = wakelog.load(self.cfg)
        self.assertEqual([(r["kind"], r["why"], r["text"]) for r in rows], [("neg", "whisper", "冷蔵庫")])

    def test_real_call_is_kept_as_pos_with_peak(self):
        before, chunks = self.talk()
        w = self.make(confirm=True, said="レイ", fire_at=len(before))
        n = {"i": 0}

        def score(data):  # 反応のあと、もっと高い点が出る
            n["i"] += 1
            return {len(before): 0.6, len(before) + 2: 0.93}.get(n["i"], 0.0)
        w._score = score
        run(w, chunks)
        rows = wakelog.load(self.cfg)
        self.assertEqual([(r["kind"], r["why"]) for r in rows], [("pos", "whisper")])
        self.assertEqual((rows[0]["score"], rows[0]["peak"]), (0.6, 0.93))
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])  # 会話はいつもどおり

    def test_no_confirm_and_failed_check(self):
        before, chunks = self.talk()
        w = self.make(confirm=False, fire_at=len(before))
        run(w, chunks)
        self.assertEqual(wakelog.load(self.cfg)[-1]["why"], "nocheck")
        w = self.make(confirm=True, fire_at=len(before))
        w.transcribe = mock.Mock(side_effect=RuntimeError("no engine"))
        run(w, chunks)
        self.assertEqual(len(wakelog.load(self.cfg)), 1)  # 聞き直せなかったものは、ためない

    def test_no_pause_is_checked_later(self):
        class Now(threading.Thread):
            def start(self):
                self.run()
        chunks = frames(LOUD, 4) + frames(QUIET, 1.5)
        for said, kind in (("冷蔵庫の", "neg"), ("レイ", "pos")):
            w = self.make(confirm=True, said=said, fire_at=30)
            with mock.patch.object(wake.threading, "Thread", Now):
                run(w, chunks)
            self.assertEqual(w.calls, [])  # 呼ばれたとはみなさない（いままでどおり）
            row = wakelog.load(self.cfg)[-1]
            self.assertEqual((row["kind"], row["why"]), (kind, "no_pause"))

    def test_collecting_failure_does_not_stop_listening(self):
        before, chunks = self.talk()
        w = self.make(confirm=True, said="レイ", fire_at=len(before))
        w.samples = mock.Mock()
        w.samples.add.side_effect = OSError("disk full")
        run(w, chunks)
        self.assertEqual([c if c == "wake" else c[0] for c in w.calls], ["wake", "audio"])


if __name__ == "__main__":
    unittest.main()
