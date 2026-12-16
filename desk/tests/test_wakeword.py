"""呼び名「レイ」のモデルを Kaggle で作る（ray/wakeword.py・kagglerun の wakeword）"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import kagglerun, wakeword
from tests.test_intent import make_cfg


class ClipJobsTest(unittest.TestCase):
    def test_test_voices_are_never_uploaded(self):
        up = list(wakeword.clip_jobs(test=False))
        test = list(wakeword.clip_jobs(test=True))
        self.assertTrue(up and test)
        self.assertFalse({v for _, v, _, _ in up} & wakeword.TEST_VOICES)
        self.assertEqual({v for _, v, _, _ in test}, wakeword.TEST_VOICES)
        names = [n for n, *_ in up + test]
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(any(n.startswith("pos__") for n in names) and any(n.startswith("neg__") for n in names))

    def test_neg_text(self):
        self.assertEqual(wakeword.neg_text("neg__Reed_150_0"), wakeword.NEG_JA[0])
        self.assertEqual(wakeword.neg_text("neg__Karen_150_e1"), wakeword.NEG_EN[1])
        self.assertEqual(wakeword.neg_text("変な名前"), "変な名前")


class CheckOnnxTest(unittest.TestCase):
    def test_rejects_missing_big_and_broken(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "model.onnx"
            with self.assertRaises(ValueError):
                wakeword.check_onnx(p)
            p.write_bytes(b"not an onnx file")
            with self.assertRaises(ValueError):
                wakeword.check_onnx(p)
            p.write_bytes(b"0" * (wakeword.MAX_ONNX_BYTES + 1))
            with self.assertRaises(ValueError):
                wakeword.check_onnx(p)


class ChooseTest(unittest.TestCase):
    def test_prefers_passed_then_balance(self):
        r = lambda rec, fal, ok: {"recall": rec, "false_rate": fal, "passed": ok}  # noqa: E731
        self.assertEqual(wakeword.choose({"a": r(0.9, 0.05, True), "b": r(0.99, 0.2, False)})[0], "a")
        self.assertEqual(wakeword.choose({"a": r(0.5, 0.0, False), "b": r(0.7, 0.3, False)})[0], "a")
        with self.assertRaises(ValueError):
            wakeword.choose({})


class FakeKaggle:
    def __init__(self):
        self.calls, self.exists, self.statuses = [], False, ["running", "complete"]

    def __call__(self, cmd, capture_output=True, text=True, timeout=None):
        args = cmd[1:]
        self.calls.append(args)
        out, code = "", 0
        if args[:2] == ["datasets", "status"]:
            out, code = ("ready", 0) if self.exists else ("404 Not Found", 1)
        elif args[:2] == ["datasets", "create"]:
            self.exists = True
        elif args[:2] == ["kernels", "push"]:
            self.pushed = Path(args[args.index("-p") + 1])
            self.meta = json.loads((self.pushed / "kernel-metadata.json").read_text())
            self.timeout = args[args.index("-t") + 1]
        elif args[:2] == ["kernels", "status"]:
            out = f'{args[2]} has status "KernelWorkerStatus.{self.statuses.pop(0).upper()}"'
        elif args[:2] == ["kernels", "output"]:
            d = Path(args[args.index("-p") + 1])
            (d / "model.onnx").write_bytes(b"model-v2")
            (d / "cand-fp10.onnx").write_bytes(b"model-v3")
            (d / "report.json").write_text('{"fp_per_hour": 0.4, "candidates": [{"file": "cand-fp10.onnx", "fp_per_hour": 8.5}]}')
        return subprocess.CompletedProcess(cmd, code, out, "" if code == 0 else out)


def fake_prepare(d, slug, user):
    d.mkdir(parents=True, exist_ok=True)
    (d / "mac_clips.npz").write_bytes(b"x")
    (d / "dataset-metadata.json").write_text(json.dumps({"id": f"{user}/{slug}"}))
    return 42


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg["kaggle"] = {"username": "me"}
        self.models = Path(self.tmp.name) / "models"
        for target, kw in (("ray.kagglerun.shutil.which", {"return_value": "/usr/bin/kaggle"}),
                           ("ray.wakeword.prepare_dataset", {"side_effect": fake_prepare}),
                           ("ray.wakeword.check_onnx", {}),
                           ("ray.wakeword.make_clips", {"return_value": {}}),
                           ("ray.wakeword.models_dir", {"return_value": self.models})):
            p = mock.patch(target, **kw)
            p.start()
            self.addCleanup(p.stop)

    def test_run_fetch_use_rollback(self):
        k = FakeKaggle()
        msg = kagglerun.run_job(self.cfg, "wakeword", run=k, sleep=lambda s: None)
        self.assertIn("読み上げの声 42件", msg)
        self.assertTrue(k.meta["is_private"] and k.meta["enable_gpu"] and k.meta["enable_internet"])
        self.assertEqual(k.meta["dataset_sources"], ["me/ray-wakeword-data"])
        self.assertEqual(k.timeout, str(kagglerun.RUN_TIMEOUTS["wakeword"]))
        self.assertIn("piper", (k.pushed / "train.py").read_text())
        self.assertNotIn("--public", next(c for c in k.calls if c[:2] == ["datasets", "create"]))
        self.assertIn("学習中", kagglerun.status(self.cfg, "wakeword", run=k))
        bad = {"recall": 0.5, "false_rate": 0.0, "pos": 10, "neg": 10, "threshold": 0.5, "passed": False,
               "worst_neg": [["neg__Reed_150_0", 0.7]]}
        with mock.patch("ray.wakeword.test_model", return_value=bad):
            msg = kagglerun.fetch(self.cfg, "wakeword", run=k)
        self.assertIn("不合格", msg)
        self.assertIn(f"{wakeword.NEG_JA[0]}（0.70）", msg)
        self.assertIn("0.4 回/時", msg)
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.use(self.cfg, "wakeword")
        good = dict(bad, recall=0.85, passed=True, worst_neg=[])
        better = dict(good, recall=0.95)
        by_file = {"model.onnx": good, "cand-fp10.onnx": better}
        with mock.patch("ray.wakeword.test_model", side_effect=lambda path, clips: by_file[Path(path).name]):
            msg = kagglerun.fetch(self.cfg, "wakeword", run=k)
        self.assertIn("合格です", msg)
        self.assertIn("cand-fp10.onnx：呼び名に 95%・ほかの言葉に 0%・空耳 8.5 回/時（選んだ）", msg)
        dst = self.models / "ray.onnx"
        dst.parent.mkdir(parents=True)
        dst.write_bytes(b"model-v1")
        msg = kagglerun.use(self.cfg, "wakeword")
        self.assertIn("置きました", msg)
        self.assertEqual(dst.read_bytes(), b"model-v3")  # 試験で一番よかった候補
        self.assertIn("戻しました", kagglerun.rollback(self.cfg, "wakeword"))
        self.assertEqual(dst.read_bytes(), b"model-v1")
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.rollback(self.cfg, "wakeword")

    def test_waits_through_403_right_after_create(self):
        k = FakeKaggle()
        real = k.__call__
        forbidden = [True]

        def call(cmd, **kw):
            if cmd[1:3] == ["datasets", "status"] and k.exists and forbidden.pop() if forbidden else False:
                return subprocess.CompletedProcess(cmd, 1, "", "403 Client Error: Forbidden")
            return real(cmd, **kw)
        slept = []
        self.assertIn("学習を始めました", kagglerun.run_job(self.cfg, "wakeword", run=call, sleep=slept.append))
        self.assertEqual(slept, [10])

    def test_broken_output_is_rejected(self):
        k = FakeKaggle()
        kagglerun.run_job(self.cfg, "wakeword", run=k, sleep=lambda s: None)
        kagglerun.status(self.cfg, "wakeword", run=k)
        with mock.patch("ray.wakeword.check_onnx", side_effect=ValueError("形が違います")):
            with self.assertRaises(ValueError):
                kagglerun.fetch(self.cfg, "wakeword", run=k)


if __name__ == "__main__":
    unittest.main()
