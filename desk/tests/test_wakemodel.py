"""空耳から学び直す（段階2）：見分け役を Mac で学ぶ・Kaggle で探してきた音を確かめて使う・試験・入れ替え・戻す"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from ray import kagglerun, wakelog, wakemodel
from tests.test_intent import make_cfg
from tests.test_kagglerun import FakeKaggle
from tests.test_wake import LOUD, QUIET, frames, listener, run

HAS_NUMPY = importlib.util.find_spec("numpy") is not None
T0 = 1_765_700_000.0


def windows(kind: str, n: int, seed: int):
    """本物の呼びかけ（はじめの24次元が高い）と空耳（ふつう）の、作りものの特徴"""
    import numpy as np

    rng = np.random.default_rng(seed)
    x = rng.normal(0, 1, (n, 16, 96)).astype(np.float32)
    if kind == "pos":
        x[:, :, :24] += 1.5
    return x


@unittest.skipUnless(HAS_NUMPY, "numpy が無い（CI）")
class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = make_cfg(self.root)
        self.cfg["wake"]["enabled"] = True
        self.cfg["wake"]["daily_max"] = 10_000
        self.cfg["kaggle"] = {"username": "me"}
        self.s = wakelog.Samples(self.cfg)

    def collect(self, pos=60, neg=60, neg_like_pos=0):
        t = T0
        for kind, n, seed in (("pos", pos, 1), ("neg", neg, 2)):
            for x in windows(kind, n, seed):
                t += 37.123
                self.s.add(kind, "whisper", 0.6, 0.7, features=x, at=t)
        for x in windows("pos", neg_like_pos, 3):  # 本物とそっくりな空耳（見分けられない）
            t += 37.123
            self.s.add("neg", "whisper", 0.6, 0.7, features=x, at=t)


class VerifierTest(Base):
    def test_learns_and_passes_on_held_out(self):
        self.collect()
        sets = wakemodel.local_sets(self.cfg)
        self.assertGreater(len(sets["test_pos"]), 5)
        self.assertEqual(len(sets["train_pos"]) + len(sets["test_pos"]), 60)
        r = wakemodel.train_and_test(self.cfg, None, self.root / "run")
        self.assertTrue(r["passed"], r)
        self.assertGreaterEqual(r["recall"], 0.95)
        v = wakemodel.Verifier.load(self.root / "run" / "verifier.json")
        self.assertTrue(v.ok(windows("pos", 1, 9)[0]))
        self.assertIn("合格です", wakemodel.describe(r))

    def test_hard_negatives_are_used(self):
        self.collect()
        r = wakemodel.train_and_test(self.cfg, windows("neg", 300, 5), self.root / "run")
        self.assertEqual(r["hard"], 300)
        self.assertTrue(r["passed"])

    def test_cannot_separate_fails(self):
        self.collect(neg=0, neg_like_pos=60)
        r = wakemodel.train_and_test(self.cfg, None, self.root / "run")
        self.assertFalse(r["passed"])
        self.assertIn("不合格", wakemodel.describe(r))

    def test_too_few(self):
        self.collect(pos=10, neg=10)
        with self.assertRaises(ValueError):
            wakemodel.train_and_test(self.cfg)

    def test_skips_verifier_rejects_and_unsure(self):
        import numpy as np
        self.s.add("neg", "verifier", 0.6, features=np.ones((16, 96)), at=T0)
        self.s.add("pos", "nocheck", 0.6, features=np.ones((16, 96)), at=T0 + 50)
        self.assertEqual(sum(len(v) for v in wakemodel.local_sets(self.cfg).values()), 0)

    def test_load_rejects_bad_files(self):
        self.collect()
        wakemodel.train_and_test(self.cfg, None, self.root / "run")
        good = json.loads((self.root / "run" / "verifier.json").read_text())
        p = self.root / "bad.json"
        for change in ({"w": good["w"][:-1]}, {"cut": 0}, {"kind": "x"}, {"b": "1"}, {"sd": [0.0] * 288}):
            p.write_text(json.dumps({**good, **change}))
            with self.assertRaises(ValueError, msg=str(change)[:30]):
                wakemodel.Verifier.load(p)
        p.write_text(json.dumps(good).replace('"b": ', '"b": NaN, "x": '))
        with self.assertRaises(ValueError):
            wakemodel.Verifier.load(p)

    def test_load_hard_is_strict(self):
        import numpy as np
        p = self.root / "hard_neg.npy"
        np.save(p, windows("neg", 3, 1).astype(np.float16))
        self.assertEqual(wakemodel.load_hard(p).shape, (3, 16, 96))
        np.save(p, np.zeros((3, 8, 96), np.float16))
        with self.assertRaises(ValueError):
            wakemodel.load_hard(p)
        np.save(p, np.array([{"x": 1}], dtype=object), allow_pickle=True)  # pickle は受け取らない
        with self.assertRaises(ValueError):
            wakemodel.load_hard(p)

    def test_use_rollback_and_active(self):
        self.collect()
        wakemodel.train_and_test(self.cfg, None, self.root / "a")
        active = wakemodel.Active(self.cfg)
        self.assertFalse(active.says_no(windows("neg", 1, 4)[0]))  # 見分け役が無ければ、いままでどおり
        wakemodel.use(self.root / "a" / "verifier.json", self.cfg)
        self.assertTrue(active.says_no(windows("neg", 1, 4)[0]))
        self.assertFalse(active.says_no(windows("pos", 1, 4)[0]))
        self.assertFalse(active.says_no(None))
        wakemodel.use(self.root / "a" / "verifier.json", self.cfg)
        self.assertIn("1つ前", wakemodel.rollback(self.cfg))
        self.assertIn("外しました", wakemodel.rollback(self.cfg))
        with self.assertRaises(ValueError):
            wakemodel.rollback(self.cfg)
        wakemodel.verifier_path(self.cfg).write_text("{壊れた")
        with mock.patch("builtins.print"):
            self.assertFalse(active.says_no(windows("neg", 1, 4)[0]))  # 読めなければ使わない


class ListenerTest(Base):
    def test_verifier_stops_false_trigger(self):
        self.collect()
        wakemodel.train_and_test(self.cfg, None, self.root / "a")
        wakemodel.use(self.root / "a" / "verifier.json", self.cfg)
        before = frames(LOUD, 1.5) + frames(QUIET, 0.5) + frames(LOUD, 0.6)
        chunks = before + frames(LOUD, 1) + frames(QUIET, 1.5)
        for feat, woke in ((windows("neg", 1, 8)[0], False), (windows("pos", 1, 8)[0], True)):
            w = listener(confirm=True, said="レイ", fire_at=len(before))
            w.samples, w.verifier = self.s, wakemodel.Active(self.cfg)
            w._features = lambda f=feat: f
            run(w, chunks)
            self.assertEqual("wake" in w.calls, woke)
        self.assertIn("verifier", [r["why"] for r in wakelog.load(self.cfg)])


class WakeFake(FakeKaggle):
    """kernels output で hard_neg.npy を返す"""

    def __call__(self, cmd, capture_output=True, text=True, timeout=None):
        args = cmd[1:]
        if args[:2] == ["kernels", "output"]:
            import numpy as np
            self.calls.append(args)
            d = Path(args[args.index("-p") + 1])
            np.save(d / "hard_neg.npy", windows("neg", 200, 6).astype(np.float16))
            (d / "report.json").write_text('{"windows": 1000}')
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return super().__call__(cmd, capture_output, text, timeout)


class KaggleFlowTest(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch("ray.kagglerun.shutil.which", return_value="/usr/bin/kaggle")
        p.start()
        self.addCleanup(p.stop)
        self.onnx = self.root / "rei.onnx"
        self.onnx.write_bytes(b"onnx-bytes")
        self.cfg["wake"]["model"] = str(self.onnx)

    def test_only_the_model_goes_up_and_verifier_comes_back(self):
        self.collect()
        k = WakeFake()
        msg = kagglerun.run_job(self.cfg, "wake", run=k, sleep=lambda s: None)
        self.assertIn("持ち主の音は上げていません", msg)
        create = next(c for c in k.calls if c[:2] == ["datasets", "create"])
        self.assertNotIn("--public", create)
        data_dir = Path(create[create.index("-p") + 1])
        self.assertEqual(sorted(p.name for p in data_dir.iterdir()), ["dataset-metadata.json", "model.onnx"])
        self.assertTrue(k.pushed_meta["is_private"])
        self.assertTrue(k.pushed_meta["enable_internet"])
        self.assertFalse(k.pushed_meta["enable_gpu"])
        self.assertEqual(k.pushed_meta["dataset_sources"], ["me/ray-wake-data"])
        self.assertIn("hard_neg.npy", (k.pushed / "train.py").read_text())
        self.assertIn("学習中", kagglerun.status(self.cfg, "wake", run=k))
        out = kagglerun.fetch(self.cfg, "wake", run=k)
        self.assertIn("探してきた音 200件", out)
        self.assertIn("合格です", out)
        self.assertIn("使い始めました", kagglerun.use(self.cfg, "wake"))
        self.assertTrue(wakemodel.verifier_path(self.cfg).exists())
        self.assertIn("外しました", kagglerun.rollback(self.cfg, "wake"))

    def test_refuses_without_own_model_or_data(self):
        self.collect(pos=5, neg=5)
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.run_job(self.cfg, "wake", run=WakeFake())
        self.cfg["wake"]["model"] = "hey_jarvis"
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.run_job(self.cfg, "wake", run=WakeFake())

    def test_local_train_command(self):
        self.collect()
        with mock.patch("builtins.print") as p:
            self.assertEqual(kagglerun.train_wake_local(self.cfg), 0)
        self.assertIn("合格", str(p.call_args))
        self.assertTrue(kagglerun.load_state(self.cfg, "wake")["fetched"]["local"])
        self.assertIn("使い始めました", kagglerun.use(self.cfg, "wake"))


@unittest.skipUnless(HAS_NUMPY, "numpy が無い（CI）")
class MineScriptTest(unittest.TestCase):
    """Kaggle で動く部分を、手元で動かす（onnxruntime と公開の特徴は作りものに差し替える）"""

    def test_runs_and_keeps_high_scores(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "input" / "ds").mkdir(parents=True)
            (d / "input" / "ds" / "model.onnx").write_bytes(b"x")
            (d / "out").mkdir()
            (d / "fake").mkdir()
            (d / "fake" / "onnxruntime.py").write_text(textwrap.dedent("""
                import numpy as np
                class _I: name = "input"
                class InferenceSession:
                    def __init__(self, path, providers=None): pass
                    def get_inputs(self): return [_I()]
                    def run(self, _, feed):
                        x = feed["input"]
                        return [1 / (1 + np.exp(-x[:, :, 0].mean(axis=1, keepdims=True)))]
            """))
            frames_ = np.random.default_rng(0).normal(0, 1, (4000, 96)).astype(np.float32)
            frames_[1000:1100, 0] = 8.0  # ここだけ、いまのモデルが反応しかける
            np.save(d / "public.npy", frames_)
            env = {**os.environ, "PYTHONPATH": str(d / "fake"), "RAY_KAGGLE_INPUT": str(d / "input"),
                   "RAY_KAGGLE_OUTPUT": str(d / "out"), "RAY_KAGGLE_TMP": str(d / "tmp"),
                   "RAY_WAKE_SOURCES": (d / "public.npy").as_uri()}
            (d / "tmp").mkdir()
            p = subprocess.run([sys.executable, str(kagglerun.WAKE_BODY)], env=env, capture_output=True, text=True,
                               timeout=120)
            self.assertEqual(p.returncode, 0, p.stderr)
            hard = wakemodel.load_hard(d / "out" / "hard_neg.npy")
            report = json.loads((d / "out" / "report.json").read_text())
            self.assertGreater(report["above_half"], 0)
            self.assertGreater(hard[:20, :, 0].mean(), 3)  # 点の高い順に並ぶ


if __name__ == "__main__":
    unittest.main()
