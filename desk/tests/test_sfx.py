import datetime as dt
import math
import struct
import tempfile
import threading
import unittest
import wave
from pathlib import Path

from ray import sfx
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_screen import FakeBrain, FakeSpeaker, cfg, fake_cmd


def samples(p):
    with wave.open(str(p)) as w:
        raw = w.readframes(w.getnframes())
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 44100)
    return [v / 32767 for v in struct.unpack(f"<{len(raw) // 2}h", raw)[::2]]


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.paths = sfx.render(Path(cls.tmp.name))
        cls.wav = {f: samples(p) for f, p in cls.paths.items()}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_short_and_quiet(self):
        """ふだんの音は 0.12〜0.25 秒で、声よりずっと小さい。起動と終了だけ長い"""
        self.assertEqual(set(self.paths), {f for n in sfx.NAMES for f in sfx.files(n)})
        for f, x in self.wav.items():
            name, sec, peak = f.split("-")[0], len(x) / 44100, max(map(abs, x))
            if name == "alarm":
                self.assertGreater(peak, .6)  # タイマーは、離れていても気づくように
            elif name in ("boot", "quit"):
                self.assertTrue(.8 <= sec <= 1.5 and .15 < peak < .35, (f, sec, peak))
            else:
                self.assertTrue(.12 <= sec <= .25 and .08 < peak < .21, (f, sec, peak))

    def test_round(self):
        """始まりが鋭くなく、高い音がほとんど入っていない"""
        for f, x in self.wav.items():
            if f == "alarm":
                continue
            self.assertLess(max(map(abs, x[:352])), max(map(abs, x)) * .3, f)  # 最初の 8 ミリ秒
            step = sum((b - a) ** 2 for a, b in zip(x, x[1:])) / sum(a * a for a in x)
            hz = math.sqrt(step) * 44100 / (2 * math.pi)  # 音の高さの平均（ノイズや高い音が多いと、大きくなる）
            self.assertLess(hz, 1200, f)

    def test_variants_differ_but_stay_close(self):
        for n in sfx.NAMES:
            got = [self.wav[f] for f in sfx.files(n)]
            self.assertEqual(len({tuple(x[:4000]) for x in got}), 1 if n == "alarm" else 3, n)
            self.assertLess(max(map(len, got)) / min(map(len, got)), 1.25, n)


class SfxTest(unittest.TestCase):
    def test_plays_with_afplay(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            s = sfx.Sfx({"sfx": {"enabled": True, "volume": 0.3}}, popen=lambda cmd, **kw: calls.append(cmd),
                        which=lambda b: "/usr/bin/afplay", folder=Path(d))
            self.assertTrue(s.ready.wait(20))
            s.play("open")
            self.assertEqual(calls[0][:3], ["afplay", "-v", "0.3"])
            self.assertRegex(calls[0][3], r"open(-[23])?\.wav$")
            # 2回目の起動では、作っておいた音をそのまま使う（作り直さない）
            mtime = (Path(d) / "boot.wav").stat().st_mtime_ns
            s2 = sfx.Sfx({"sfx": {"enabled": True}}, popen=lambda cmd, **kw: None,
                         which=lambda b: "/usr/bin/afplay", folder=Path(d))
            self.assertTrue(s2.ready.wait(5))
            self.assertEqual((Path(d) / "boot.wav").stat().st_mtime_ns, mtime)

    def test_remakes_deleted_sounds(self):
        played = threading.Event()
        with tempfile.TemporaryDirectory() as d:
            s = sfx.Sfx({"sfx": {"enabled": True}}, popen=lambda cmd, **kw: played.set(),
                        which=lambda b: "/usr/bin/afplay", folder=Path(d))
            self.assertTrue(s.ready.wait(20))
            for f in sfx.files("open"):
                (Path(d) / f"{f}.wav").unlink()
            s.play("open")
            self.assertTrue(played.wait(20))
            self.assertTrue((Path(d) / "open.wav").exists())

    def test_off_without_afplay_or_when_disabled(self):
        calls = []
        sfx.Sfx({"sfx": {"enabled": True}}, popen=lambda cmd, **kw: calls.append(cmd), which=lambda b: None).play("boot")
        sfx.Sfx({"sfx": {"enabled": False}}, popen=lambda cmd, **kw: calls.append(cmd),
                which=lambda b: "/usr/bin/afplay").play("boot")
        self.assertEqual(calls, [])


    def make(self, d, **c):
        self.calls, self.t = [], 0.0
        s = sfx.Sfx({"sfx": {"volume": 0.5, **c}}, popen=lambda cmd, **kw: self.calls.append((cmd[2], Path(cmd[3]).stem)),
                    which=lambda b: "/usr/bin/afplay", folder=Path(d), now=lambda: self.now, clock=lambda: self.t)
        self.assertTrue(s.ready.wait(20))
        return s

    def test_not_over_the_voice_and_not_the_same_twice(self):
        self.now = dt.datetime(2026, 12, 30, 12)
        with tempfile.TemporaryDirectory() as d:
            s = self.make(d)
            s.talking = lambda: True
            s.play("mark")
            self.assertEqual(self.calls, [])     # 声が出ている間は鳴らさない
            s.talking = lambda: False
            s.play("done")
            self.assertGreater(s.left(), .1)     # 声は、これを待つ
            s.play("open")
            self.assertEqual(len(self.calls), 1)  # 前の音のすぐあとにも鳴らさない
            for _ in range(12):
                self.t += 5
                s.play("done")
            names = [n for _, n in self.calls]
            self.assertTrue(all(a != b for a, b in zip(names, names[1:])), names)
            self.assertEqual(set(names), set(sfx.files("done")))

    def test_night_is_quieter(self):
        with tempfile.TemporaryDirectory() as d:
            for hour, night, want in ((12, .2, "0.5"), (23, .2, "0.2"), (3, .2, "0.2"), (7, .2, "0.5"), (23, .9, "0.5"), (23, 0, None)):
                self.now = dt.datetime(2026, 12, 30, hour)
                self.make(d, night="22:00-07:00", night_volume=night).play("listen")
                self.assertEqual([v for v, _ in self.calls], [want] if want else [], (hour, night))
            self.make(d, night="", night_volume=.2).play("listen")
            self.assertEqual(self.calls[0][0], "0.5")


class FakeSfx:
    def __init__(self):
        self.played = []

    def play(self, name, wait=0.0):
        self.played.append(name)


class WhenToPlayTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        fake_cmd(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, answers):
        self.fx = FakeSfx()
        a = Assistant(cfg(cmd_dir=self.tmp.name), FakeBrain(answers), FakeSpeaker(), StateHub(),
                      log=lambda *x, **kw: None, sfx=self.fx)
        a.shot = lambda url, quote="": None
        return a

    def test_listen_ack_open_close(self):
        ans = ('@画面 calendar {"range":"week"}\n今週は3つです。\n'
               '@画面 calendar {"range":"week","highlight":["飲み会"]}\n今日は飲み会です。\n'
               '@画面 todos {}\nやることは2つです。')
        a = self.make([ans, "はい。"])
        a.transcribe = lambda wav, c: "今週の予定は？"
        a.interrupt()
        a.handle_audio(b"\x00\x00" * 16000)
        # 聞き始め → 最初のパネルが開く → 同じパネルで光らせる所が変わる →（考える・次のパネルへ進むのは無音）→ 深掘りの候補
        self.assertEqual(self.fx.played, ["listen", "open", "mark", "ask"])
        a.handle_text("閉じて")
        a.handle_text("ありがとう")  # 閉じる・画面のない返事では鳴らさない
        self.assertEqual(self.fx.played, ["listen", "open", "mark", "ask"])

    def test_presentation_is_mostly_silent(self):
        P = lambda pid, kind, **k: {"id": pid, "type": kind, "title": pid, **k}
        table = {"columns": ["a"], "rows": [["1"], ["2"], ["3"]]}
        a = self.make([])
        a.clock = lambda: 100.0  # 時間が進まない：光らせる音は1回だけ
        a.present([{"speech": "1", "panel": P("a", "text", body="x")},
                   {"speech": "2", "panel": P("b", "table", data=table), "highlight": [0]},
                   {"speech": "3", "panel": P("b", "table", data=table), "highlight": [1]},
                   {"speech": "4", "panel": P("b", "table", data=table), "highlight": [2]},
                   {"speech": "5", "panel": P("c", "text", body="x")}])
        self.assertEqual(self.fx.played, ["open", "tick", "ask"])
        self.fx.played.clear()
        self.assertTrue(a.pick_panel("b"))  # 自分で選んで移る
        a.pick_panel("")                    # 全体に戻す
        self.assertEqual(self.fx.played, ["lock"])
        self.fx.played.clear()
        a.present([{"speech": "1", "panel": P("w", "chart", data={"view": "weather", "error": "天気は取得できませんでした"})}])
        self.assertEqual(self.fx.played, ["error"])

    def test_report_result(self):
        for answer, cue in (("開いています。", "done"), ("", "error")):
            a = self.make([])
            a.report("近くの店を調べて", "", answer)
            a.notice_thread.join(8)
            self.assertEqual(self.fx.played, [cue])

    def test_no_ack_when_nothing_heard(self):
        a = self.make([])
        a.transcribe = lambda wav, c: ""
        a.handle_audio(b"\x00\x00" * 16000)
        self.assertNotIn("ack", self.fx.played)

    def test_confirm_card_opens(self):
        a = self.make(["確認です。消します。よいですか？"])
        a.handle_text("消して")
        self.assertEqual(self.fx.played, ["open"])


if __name__ == "__main__":
    unittest.main()
