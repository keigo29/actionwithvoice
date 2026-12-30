"""Ray から Kaggle を動かす（段階1）：kaggle コマンドを差し替えて、上げる・動かす・見る・取ってくる・試験・入れ替え・戻す"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import intent, intentcore, kagglerun
from tests.test_intent import make_cfg, write_logs

HAS_SKLEARN = importlib.util.find_spec("sklearn") is not None
OUTSIDE = {"weather": ["明日の天気は", "降水確率は", "傘いる", "週末の天気", "気温は何度"],
           "general": ["光の速さは", "富士山の高さは", "英語でりんごは", "日本の首都は", "月までの距離は"],
           "chat": ["おはよう", "ありがとう", "おやすみ", "こんにちは", "ただいま"]}
PRIVATE = ["今月いくら使った", "先月の支出は", "収入はいくら", "家計を教えて", "今週の出費は",
           "明日の予定は", "来週の予定は", "今日の予定は", "週末の予定は", "今週のスケジュールは"]


def make_logs(cfg, outside_times=3):
    rows, i = [], 0
    for label, texts in OUTSIDE.items():
        for t in texts:
            for k in range(outside_times):
                rows.append((f"2026-12-{10 + k}T10:{i % 60:02}:00+09:00", t + "？" * k, "gemini"))
                i += 1
    for t in PRIVATE:
        rows.append((f"2026-12-13T11:{i % 60:02}:00+09:00", t + "？", "claude"))
        i += 1
    write_logs(cfg, rows)


def good_model() -> intentcore.IntentModel:
    """取ってくる結果のかわり：天気・あいさつ・お金・予定を当てる手作りのモデル"""
    labels = ["weather", "general", "chat", "money", "schedule"]
    w = {"天気": [6, 0, 0, 0, 0], "降水": [6, 0, 0, 0, 0], "傘": [6, 0, 0, 0, 0], "気温": [6, 0, 0, 0, 0],
         "おは": [0, 0, 6, 0, 0], "あり": [0, 0, 6, 0, 0],
         "いく": [0, 0, 0, 6, 0], "支出": [0, 0, 0, 6, 0], "家計": [0, 0, 0, 6, 0], "出費": [0, 0, 0, 6, 0],
         "予定": [0, 0, 0, 0, 6], "スケ": [0, 0, 0, 0, 6]}
    return intentcore.IntentModel(labels, [0, 1, 0, 0, 0], {k: [float(x) for x in v] for k, v in w.items()})


class FakeKaggle:
    """kaggle コマンドのかわり。呼ばれた引数を覚え、決めた答えを返す"""

    def __init__(self, dataset_exists=False, statuses=("running", "complete"), model=None):
        self.calls = []
        self.exists = dataset_exists
        self.statuses = list(statuses)
        self.model = model or good_model()
        self.pushed = None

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
            self.pushed_meta = json.loads((self.pushed / "kernel-metadata.json").read_text())
        elif args[:2] == ["kernels", "status"]:
            out = f'{args[2]} has status "KernelWorkerStatus.{self.statuses.pop(0).upper()}"'
        elif args[:2] == ["kernels", "output"]:
            d = Path(args[args.index("-p") + 1])
            self.model.save(d / "model.json")
            (d / "report.json").write_text('{"rows": 45}')
        elif args[0] == "quota":
            out = json.dumps([{"resource": "GPU", "used": "1.20h", "remaining": "28.80h", "total": "30.00h"}])
        return subprocess.CompletedProcess(cmd, code, out, "" if code == 0 else out)


class FlowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = make_cfg(Path(self.tmp.name))
        self.cfg["kaggle"] = {"username": "me", "min_accuracy": 0.8}
        make_logs(self.cfg)
        p = mock.patch("ray.kagglerun.shutil.which", return_value="/usr/bin/kaggle")
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_run_status_fetch_use_rollback(self):
        k = FakeKaggle()
        msg = kagglerun.run_job(self.cfg, "intent", run=k, sleep=lambda s: None)
        self.assertIn("学習を始めました（45件", msg)
        # 初めて：非公開で作る（--public を付けない）。上げるのは data-outside.csv だけ
        create = next(c for c in k.calls if c[:2] == ["datasets", "create"])
        self.assertNotIn("--public", create)
        data_dir = Path(create[create.index("-p") + 1])
        self.assertEqual(sorted(p.name for p in data_dir.iterdir()), ["data-outside.csv", "dataset-metadata.json"])
        uploaded = (data_dir / "data-outside.csv").read_text(encoding="utf-8-sig")
        for t in PRIVATE:
            self.assertNotIn(t, uploaded)
        self.assertTrue(k.pushed_meta["is_private"])
        self.assertEqual(k.pushed_meta["dataset_sources"], ["me/ray-intent-data"])
        self.assertIn("def features", (k.pushed / "train.py").read_text())  # Mac と同じ特徴の作り方
        # 動いている間に、もう一度は始めない
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.run_job(self.cfg, "intent", run=k)
        self.assertIn("学習中", kagglerun.status(self.cfg, "intent", run=k))
        self.assertIn("終わりました", kagglerun.status(self.cfg, "intent", run=k))
        # 取ってきて、Kaggle に出していない10件（お金・予定）で試験
        msg = kagglerun.fetch(self.cfg, "intent", run=k)
        self.assertIn("10件で正解率", msg)
        self.assertIn("出していない本物の記録", msg)
        self.assertIn("合格です", msg)
        # 入れ替えと戻す
        cur = intent.model_path(self.cfg)
        intentcore.IntentModel(["chat"], [0.0], {}).save(cur)  # 今のモデル
        self.assertIn("入れ替えました", kagglerun.use(self.cfg, "intent"))
        self.assertEqual(intentcore.IntentModel.load(cur).labels, good_model().labels)
        self.assertIn("戻しました", kagglerun.rollback(self.cfg, "intent"))
        self.assertEqual(intentcore.IntentModel.load(cur).labels, ["chat"])
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.rollback(self.cfg, "intent")

    def test_existing_dataset_gets_a_new_version(self):
        k = FakeKaggle(dataset_exists=True)
        kagglerun.run_job(self.cfg, "intent", run=k, sleep=lambda s: None)
        self.assertTrue(any(c[:2] == ["datasets", "version"] for c in k.calls))
        self.assertFalse(any(c[:2] == ["datasets", "create"] for c in k.calls))

    def test_bad_model_fails_the_test_and_cannot_be_used(self):
        bad = intentcore.IntentModel(["chat"], [0.0], {})
        k = FakeKaggle(statuses=("complete",), model=bad)
        kagglerun.run_job(self.cfg, "intent", run=k, sleep=lambda s: None)
        self.assertIn("不合格", kagglerun.fetch(self.cfg, "intent", run=k))
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.use(self.cfg, "intent")

    def test_broken_output_is_rejected(self):
        k = FakeKaggle(statuses=("complete",))
        kagglerun.run_job(self.cfg, "intent", run=k, sleep=lambda s: None)

        def broken(cmd, **kw):
            if cmd[1:3] == ["kernels", "output"]:
                d = Path(cmd[cmd.index("-p") + 1])
                (d / "model.json").write_text('{"v": 1, "labels": ["evil"], "bias": [0], "weights": {}}')
                (d / "report.json").write_text("{}")
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return k(cmd, **kw)

        with self.assertRaises(ValueError):
            kagglerun.fetch(self.cfg, "intent", run=broken)
        self.assertNotIn("fetched", kagglerun.load_state(self.cfg, "intent"))

    def test_needs_username_and_known_job(self):
        self.cfg["kaggle"]["username"] = ""
        with mock.patch.dict(os.environ, {"KAGGLE_USERNAME": ""}):
            with self.assertRaises(kagglerun.KaggleError):
                kagglerun.run_job(self.cfg, "intent", run=FakeKaggle())
        with self.assertRaises(kagglerun.KaggleError):
            kagglerun.status(self.cfg, "speaker")

    def test_quota_and_status_words(self):
        self.assertEqual(kagglerun.quota(run=FakeKaggle()), "GPU：今週 1.20h 使用・残り 28.80h（全部で 30.00h）")
        self.assertEqual(kagglerun.parse_status('x has status "KernelWorkerStatus.ERROR"'), "error")
        self.assertEqual(kagglerun.parse_status('x has status "running"'), "running")
        self.assertEqual(kagglerun.parse_status("???"), "unknown")

    def test_missing_cli(self):
        with mock.patch("ray.kagglerun.shutil.which", side_effect=lambda n, path=None: "/venv/bin/kaggle" if path else None):
            run = mock.Mock(return_value=mock.Mock(returncode=0, stdout="ok", stderr=""))
            self.assertEqual(kagglerun.kaggle(["quota"], run=run), "ok")  # .venv の中のコマンドも探す
            self.assertEqual(run.call_args[0][0][0], "/venv/bin/kaggle")
        with mock.patch("ray.kagglerun.shutil.which", return_value=None):
            with self.assertRaises(kagglerun.KaggleError) as e:
                kagglerun.kaggle(["quota"])
        self.assertIn("pip install kaggle", str(e.exception))

    def test_main_prints_errors_instead_of_raising(self):
        with mock.patch("builtins.print") as out:
            self.assertEqual(kagglerun.main(self.cfg, ["use"]), 1)
            self.assertEqual(kagglerun.main(self.cfg, ["dance"]), 2)
        self.assertIn("試験に通ったモデルがありません", str(out.call_args_list[0][0][0]))


@unittest.skipUnless(HAS_SKLEARN, "scikit-learn が無い")
class KernelScriptTest(unittest.TestCase):
    def test_script_runs_like_on_kaggle(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "input" / "ray-intent-data").mkdir(parents=True)
            (root / "out").mkdir()
            rows = ["question,label"] + [f"{t}{'？' * k},{label}" for label, ts in OUTSIDE.items() for t in ts for k in range(2)]
            (root / "input" / "ray-intent-data" / "data-outside.csv").write_text("\n".join(rows), encoding="utf-8")
            script = root / "scripts" / "train.py"  # データとは別のフォルダに置く
            script.parent.mkdir()
            script.write_text(kagglerun.kernel_script(), encoding="utf-8")
            env = {**os.environ, "RAY_KAGGLE_INPUT": str(root / "input"), "RAY_KAGGLE_OUTPUT": str(root / "out")}
            p = subprocess.run([sys.executable, "-I", str(script)], capture_output=True, text=True, env=env, timeout=120)
            self.assertEqual(p.returncode, 0, p.stderr)
            m = intentcore.IntentModel.load(root / "out" / "model.json")
            self.assertEqual(m.meta["where"], "kaggle")
            self.assertEqual(m.predict("明日の天気は")[0], "weather")
            self.assertEqual(json.loads((root / "out" / "report.json").read_text())["rows"], 30)


if __name__ == "__main__":
    unittest.main()
