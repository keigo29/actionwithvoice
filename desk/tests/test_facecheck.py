"""顔チェック（段階 A）：心拍の計算・測れないときの正直さ・記録・声と画面のつなぎ・無料枠に渡さないこと"""

import datetime as dt
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np

from ray import facecheck as fc
from ray import route, vision
from ray.app import Assistant
from ray.ui import StateHub, serve
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

NOW = dt.datetime(2026, 12, 27, 7, 10, tzinfo=dt.timezone(dt.timedelta(hours=9)))


def samples(hr=64.0, sec=45, fps=30, amp=.004, base=(170, 120, 100), move=0.0, seed=1):
    """脈を混ぜた肌の色の並び。hr=None なら雑音だけ"""
    rng = np.random.default_rng(seed)
    n = int(sec * fps)
    t = np.arange(n) / fps
    pulse = np.sin(2 * np.pi * hr / 60 * t) if hr else np.zeros(n)
    light = np.cumsum(rng.normal(0, 1, n))
    light = .02 * light / np.abs(light).max()
    cols = [t * 1000]
    for _ in range(3):
        for c, k in enumerate((.33, .77, .53)):
            cols.append(np.clip(base[c] * (1 + light + amp * k * pulse + rng.normal(0, .002, n)), 0, 255))
    cols += [.5 + move * np.sin(2 * np.pi * .4 * t), np.full(n, .4), np.full(n, .25)]
    return np.stack(cols, axis=1).round(4).tolist()


class AnalyzeTest(unittest.TestCase):
    def why(self, s):
        with self.assertRaises(fc.CannotMeasure) as e:
            fc.analyze(s)
        return e.exception.code

    def test_finds_heart_rate(self):
        for hr in (52, 64, 88, 120):
            r = fc.analyze(samples(hr))
            self.assertLessEqual(abs(r["hr"] - hr), 2, r)
        self.assertLessEqual(abs(fc.analyze(samples(70, fps=15))["hr"] - 70), 2)

    def test_ten_seconds_is_enough(self):
        for hr in (56, 72, 95):
            self.assertLessEqual(abs(fc.analyze(samples(hr, sec=10.1))["hr"] - hr), 4)
        r = fc.analyze([r for r in samples(64) if r[0] < 5000 or 20000 < r[0] < 32000])  # とぎれても、10秒続いた所があれば
        self.assertLessEqual(abs(r["hr"] - 64), 4)
        for seed in range(12):
            self.assertEqual(self.why(samples(None, sec=10.1, seed=seed)), "weak")

    def test_noise_gives_no_number(self):
        for seed in range(12):
            self.assertEqual(self.why(samples(None, seed=seed)), "weak")

    def test_says_why(self):
        self.assertEqual(self.why([]), "short")
        self.assertEqual(self.why(samples(sec=9)), "short")
        self.assertEqual(self.why(samples(fps=8)), "fps")
        self.assertEqual(self.why(samples(base=(40, 30, 25))), "dark")
        self.assertEqual(self.why(samples(base=(252, 240, 235))), "bright")
        self.assertEqual(self.why(samples(move=.06)), "moved")
        self.assertEqual(self.why([r for r in samples() if r[0] % 9000 < 8000]), "lost")

    def test_bad_input(self):
        for bad in (None, "x", [[1, 2]], [["a"] * 13], [[float("nan")] * 13], [[1] * 13, [1] * 12], [[0] * 13]):
            self.assertEqual(self.why(bad), "bad", bad)

    def test_spoken_is_short_without_symbols(self):
        for t in [fc.spoken({"hr": 64}), *(fc.failed(c) for c in fc.WHY)]:
            self.assertLessEqual(t.count("。"), 3, t)
            self.assertNotRegex(t, r"[A-Za-z*#()（）:：]")


class RecordTest(unittest.TestCase):
    def test_adds_to_the_day(self):
        with tempfile.TemporaryDirectory() as d:
            p = fc.record(d, {"hr": 64, "quality": .8}, NOW)
            fc.record(d, {"hr": 66, "quality": .7}, NOW + dt.timedelta(hours=1))
            self.assertEqual(p.relative_to(d).as_posix(), "Data/face/2026-12-27.json")
            self.assertEqual([c["hr"] for c in json.loads(p.read_text())["checks"]], [64, 66])
            self.assertEqual([x.name for x in p.parent.iterdir()], [p.name])
            self.assertIn("今日の8時10分", fc.last_spoken(d, NOW.date()))
            self.assertIn("12-27 07:10 64", fc.history_text(d, 7, NOW.date()))

    def test_never_overwrites_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / fc.DIR / "2026-12-27.json"
            p.parent.mkdir(parents=True)
            for broken in ("{こわれた", '{"date": "2026-12-26", "checks": []}', "[]"):
                p.write_text(broken)
                with self.assertRaises(ValueError):
                    fc.record(d, {"hr": 64}, NOW)
                self.assertEqual(p.read_text(), broken)
            self.assertEqual(fc.history(d, 7, NOW.date()), [])


class FakeVision:
    def __init__(self, ready=True):
        self.status, self.face_ready, self.asked = "ready", ready, 0

    def start(self):
        pass

    def start_face(self):
        self.asked += 1


class AssistantTest(unittest.TestCase):
    def make(self, vision=None, ready=True):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.hub, self.sp, self.brain = StateHub(), FakeSpeaker(), FakeBrain(["使わない"])
        a = Assistant(cfg(cmd_dir=self.dir.name), self.brain, self.sp, self.hub, log=lambda *x, **k: None)
        a.vision = FakeVision(ready) if vision is None else vision
        self.said = []
        a.notify = lambda text, title="", source="": self.said.append(text)
        self.addCleanup(a._face_close)
        return a

    def test_phrases(self):
        for q in ["顔チェック", "顔チェックして", "顔チェックを始めて", "今日の顔チェックお願いします。", "顔のチェックして", "顔で心拍を測って"]:
            self.assertTrue(fc.START_RE.match(q), q)
        for q in ["顔チェックって何？", "顔チェックの結果は？", "身だしなみチェックして", "顔チェックをやめて", "顔を洗って"]:
            self.assertFalse(fc.START_RE.match(q), q)
        self.assertTrue(fc.STOP_RE.match("顔チェックをやめて"))
        self.assertTrue(fc.ASK_RE.match("顔チェックの結果は？"))

    def test_measures_and_records(self):
        a = self.make()
        a.handle_text("顔チェックして")
        self.assertEqual(self.hub.state["face"], {"on": True, "id": 1, "sec": 45})
        got = a.finish_face({"id": 1, "samples": samples(64)})
        self.assertEqual(got, {"ok": True, "measured": True})
        self.assertIn("くらいです。記録しました", self.said[0])
        files = list(Path(self.dir.name).rglob("*.json"))
        self.assertEqual(len(files), 1)
        saved = json.loads(files[0].read_text())["checks"][0]
        self.assertEqual(set(saved), {"datetime", "hr", "quality", "seconds", "fps", "light"})  # 色の並びは残さない
        self.assertFalse(self.hub.state["face"]["on"])
        self.assertFalse(a.finish_face({"id": 1, "samples": samples(64)})["ok"])  # 2つの画面から届いても1回だけ
        self.assertEqual(self.brain.calls, [])

    def test_look_on_the_way(self):
        a = self.make()
        a.handle_text("顔チェック")
        self.assertEqual(a.finish_face({"id": 1, "look": True, "samples": samples(None, sec=10.1)}), {"ok": True, "more": True})
        self.assertTrue(a.face_on and self.hub.state["face"]["on"])
        self.assertEqual(self.said, [])
        self.assertTrue(a.finish_face({"id": 1, "look": True, "samples": samples(64, sec=15.1)})["measured"])
        self.assertFalse(a.face_on)
        self.assertFalse(a.finish_face({"id": 1, "samples": samples(64)})["ok"])
        self.assertEqual((len(self.said), len(list(Path(self.dir.name).rglob("*.json")))), (1, 1))

    def test_auto_is_off_by_default(self):
        a = self.make()
        a.face_tick()
        self.assertFalse(a.face_due())
        self.assertFalse(self.hub.state.get("face_auto", False))

    def test_auto(self):
        a = self.make()
        a.cfg["face"]["auto"] = True
        a.face_tick()
        self.assertTrue(self.hub.state["face_auto"])
        self.assertEqual(a.finish_face({"auto": True, "look": True, "samples": samples(None, sec=10.1)}), {"ok": True, "more": True})
        self.assertEqual(a.finish_face({"auto": True, "samples": samples(None)}), {"ok": True, "measured": False})
        self.assertFalse(self.hub.state["face_auto"])  # 測れなければ、10分休む
        a.face_next = None
        a.face_tick()
        got = a.finish_face({"auto": True, "look": True, "samples": samples(64, sec=10.1)})
        self.assertTrue(got["measured"] and got["saved"])
        self.assertFalse(a.finish_face({"auto": True, "samples": samples(64)})["ok"])
        files = list(Path(self.dir.name).rglob("*.json"))
        self.assertEqual([c["auto"] for c in json.loads(files[0].read_text())["checks"]], [True])
        self.assertEqual((self.said, self.sp.said), ([], []))  # 声は出さない
        a.face_next = None  # 起動し直しても、記録から3時間を数える
        self.assertFalse(a.face_due())
        now = a.actions.now()
        a.actions.now = lambda: now + dt.timedelta(hours=3, minutes=1)
        self.assertTrue(a.face_due())
        a.face_tick()
        a.handle_text("顔チェックをやめて")
        self.assertFalse(a.face_due())
        a.face_next = None
        a.face_tick()
        self.assertFalse(a.finish_face({"auto": True, "error": "camera"})["measured"])
        self.assertFalse(a.face_due())  # カメラが使えないときは、休む
        a.cfg["face"]["auto"], a.face_next = False, None
        self.assertFalse(a.face_due())

    def test_failure_records_nothing(self):
        a = self.make()
        for d in ({"samples": samples(None)}, {"error": "camera"}, {"error": "知らない名前"}, {}):
            a.handle_text("顔チェック")
            a.finish_face({"id": a.face_id, **d})
            self.assertTrue(self.said[-1].startswith("測れませんでした"), self.said)
            self.assertNotRegex(self.said[-1], r"\d")
        self.assertEqual(list(Path(self.dir.name).rglob("*.json")), [])

    def test_stop_and_cancel(self):
        a = self.make()
        a.handle_text("顔チェック")
        a.handle_text("顔チェックをやめて")
        self.assertFalse(a.finish_face({"id": 1, "samples": samples(64)})["ok"])
        a.handle_text("顔チェック")
        self.assertTrue(a.finish_face({"id": 2, "cancel": True})["cancel"])
        self.assertEqual(self.said, [])

    def test_no_answer_from_page(self):
        a = self.make()
        a.FACE_WAIT_SEC = -30.0  # 30秒 − 30秒 ＝ すぐ
        a.cfg["face"]["seconds"] = 30
        a.handle_text("顔チェック")
        t = a.face_timer
        if t:
            t.join(2)
        self.assertIn("窓から返事がありません", self.said[0])

    def test_needs_screen_and_model(self):
        a = self.make(ready=False)
        a.handle_text("顔チェック")
        self.assertEqual(a.vision.asked, 1)
        self.assertNotIn("face", self.hub.state)
        a.vision = None
        a.handle_text("顔チェック")
        self.assertIn("画面を出しているときだけ", self.sp.said[-1])

    def test_health_talk_stays_private(self):
        for q in ("今朝の心拍どうだった？", "顔チェックの推移を教えて"):
            self.assertIn("face", route.health_kinds(q))
            self.assertTrue(route.maybe_owner(q, "/tmp"))


class SafeTierTest(unittest.TestCase):
    def test_not_given_to_free_tiers(self):
        """学習しない段（Cmd の記録を渡してよい段）にも、顔チェックの話は渡さない"""
        from types import SimpleNamespace as NS
        from ray import local
        brain = object.__new__(next(c for c in vars(local).values() if isinstance(c, type) and "_stage_safe_cmd" in vars(c)))
        asked = []
        brain.cfg = cfg()
        brain.cut = NS(is_set=lambda: False)
        brain.wants_search = False
        brain.free = NS(no_training=lambda: ["安全な段"], last_by="", ask=lambda *a, **k: asked.append(a))
        brain._cmd_reading = lambda t: ("記録", {})
        turn = lambda q: NS(text=q, tried_cmd=False, confirmed=False, reply=False, screen_asked=False, private=True, mine=True,
                            everything=[], on_text=None, cut_by="")
        self.assertIsNone(brain._stage_safe_cmd(turn("今朝の心拍どうだった？")))
        self.assertEqual(asked, [])
        self.assertIsNone(brain._stage_safe_cmd(turn("体重70キロって記録して")))  # 無料枠は書けない（2026-12-29）
        self.assertEqual(asked, [])
        brain._stage_safe_cmd(turn("体重の推移は？"))
        self.assertEqual(len(asked), 1)  # ほかの記録は、これまでどおり


class VisionTest(unittest.TestCase):
    def test_face_model_is_extra(self):
        self.assertNotIn(vision.FACE_MODEL, vision.needed("lite2"))  # 取れなくても、カメラモードの枠は動く
        self.assertIn(vision.FACE_MODEL, vision.FILES)


class HttpTest(unittest.TestCase):
    def test_page_can_send(self):
        got = []
        srv = serve(StateHub(), 0, local={"ask": lambda *a, **k: None, "stop": lambda: None,
                                         "face": lambda d: got.append(d) or {"ok": True}})
        self.addCleanup(srv.shutdown)
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/face"
        body = json.dumps({"id": 1, "samples": samples(64, sec=60)}).encode()  # いちばん長いとき
        with urllib.request.urlopen(url.replace("/api/face", "/face"), timeout=5) as r:  # RayIsland が開くページ
            self.assertIn("EventSource", r.read().decode())
        head = {"Content-Type": "application/json", "X-Ray": "1"}
        with urllib.request.urlopen(urllib.request.Request(url, body, head), timeout=5) as r:
            self.assertTrue(json.load(r)["ok"])
        self.assertEqual(len(got[0]["samples"]), 1800)
        with self.assertRaises(urllib.error.HTTPError):  # ほかのページからは送れない
            urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=5)


if __name__ == "__main__":
    unittest.main()
