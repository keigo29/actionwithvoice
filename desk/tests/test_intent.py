"""振り分けの分類モデル（段階1：見るだけ）：特徴・モデルの読み書き・ルールのラベル・学習のデータ・記録への書き足し"""

import copy
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import config, intent
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_ray import FakeBrain, FakeSpeaker

HAS_SKLEARN = importlib.util.find_spec("sklearn") is not None


def make_cfg(root: Path, **intent_over) -> dict:
    c = copy.deepcopy(config.load("/nonexistent.toml"))
    c["cmd_dir"] = str(root / "cmd")
    c["ui"]["ray_dir"] = str(root / "ray")
    c["actions"] = {"enabled": False, "push": False}
    c["intent"] = {"enabled": True, "model": "", **intent_over}
    return c


def tiny_model() -> intent.IntentModel:
    return intent.IntentModel(["weather", "chat"], [0.0, 0.0], {"天気": [5.0, -5.0], "おは": [-5.0, 5.0]})


def write_logs(cfg: dict, rows: list[tuple[str, str, str]]) -> None:
    d = Path(cfg["cmd_dir"]) / cfg["log"]["dir"]
    d.mkdir(parents=True, exist_ok=True)
    for i, (when, q, brain) in enumerate(rows):
        (d / f"{i:03}.json").write_text(json.dumps({"datetime": when, "question": q, "answer": "a", "brain": brain},
                                                   ensure_ascii=False), encoding="utf-8")


class FeatureAndModelTest(unittest.TestCase):
    def test_features_are_normalized_and_ignore_width_and_case(self):
        f = intent.features("ＡＢ c")
        self.assertEqual(f, intent.features("ab c"))
        self.assertAlmostEqual(sum(v * v for v in f.values()), 1.0)
        self.assertIn("^a", f)
        self.assertEqual(intent.features("前の話（今の質問）\n天気"), intent.features("天気"))

    def test_predict_and_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            path = tiny_model().save(Path(d) / "m.json")
            m = intent.IntentModel.load(path)
        label, p = m.predict("明日の天気は")
        self.assertEqual(label, "weather")
        self.assertGreater(p, 0.8)
        self.assertEqual(m.predict("おはよう")[0], "chat")

    def test_rejects_wrong_files(self):
        bad = [{"v": 2, "labels": ["chat"], "bias": [0], "weights": {}},
               {"v": 1, "labels": ["unknown"], "bias": [0], "weights": {}},
               {"v": 1, "labels": ["chat", "weather"], "bias": [0], "weights": {}},
               {"v": 1, "labels": ["chat"], "bias": [0], "weights": {"a": [1, 2]}}]
        with tempfile.TemporaryDirectory() as d:
            for i, data in enumerate(bad):
                p = Path(d) / f"{i}.json"
                p.write_text(json.dumps(data))
                with self.assertRaises(ValueError, msg=data):
                    intent.IntentModel.load(p)


class ShadowTest(unittest.TestCase):
    def test_off_missing_broken_and_on(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(intent.shadow(make_cfg(root, enabled=False), "天気"), {})
            cfg = make_cfg(root)
            self.assertEqual(intent.shadow(cfg, "天気"), {})  # モデルがまだ無い
            path = intent.model_path(cfg)
            path.parent.mkdir(parents=True)
            path.write_text("{壊れた")
            with mock.patch("builtins.print") as out:
                self.assertEqual(intent.shadow(cfg, "天気"), {})
            self.assertIn("読めませんでした", out.call_args[0][0])
            tiny_model().save(path)
            got = intent.shadow(cfg, "明日の天気")
            self.assertEqual(got["intent"], "weather")
            self.assertGreater(got["intent_p"], 0.9)

    def test_app_adds_intent_to_the_log_without_changing_the_answer(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            tiny_model().save(intent.model_path(cfg))
            logs = []
            a = Assistant(cfg, FakeBrain(["晴れです"]), FakeSpeaker(), StateHub(),
                          log=lambda c, q, ans, extra=None: logs.append(extra))
            self.assertEqual(a.handle_text("明日の天気は？"), "晴れです")
            self.assertEqual(logs[0]["intent"], "weather")


class RuleLabelTest(unittest.TestCase):
    def test_labels(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            cases = {"明日の天気は？": "weather", "近くのラーメン屋": "search", "iPhoneとPixelを比べて": "deep_search",
                     "pythonのエラーを直して": "code", "頭痛予報アプリってどういう仕組みだっけ？": "cmd_read",
                     "Inboxに牛乳を買うを追加して": "cmd_write", "明日の予定は？": "schedule", "今月いくら使った？": "money",
                     "最近の体重は？": "health", "VS Codeを開いて": "pc_op", "レイの仕組みって？": "ray_self",
                     "おはよう": "chat", "光の速さは？": ""}
            for text, want in cases.items():
                self.assertEqual(intent.rule_label(text, cfg), want, text)


class DatasetTest(unittest.TestCase):
    def test_weak_labels_reask_and_kept_edits(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            write_logs(cfg, [("2026-12-10T10:00:00+09:00", "光の速さは？", "gemini"),
                             ("2026-12-10T10:01:00+09:00", "明日の天気は？", "local"),
                             ("2026-12-10T10:01:30+09:00", "違う、横浜の天気", "local"),
                             ("2026-12-10T11:00:00+09:00", "今月いくら使った？", "claude"),
                             ("2026-12-10T11:05:00+09:00", "添付画像：これは何？", "claude")])
            path, outside, n, m = intent.make_dataset(cfg)
            rows = intent.read_csv(path)
            self.assertEqual(n, 4)  # 画像つきは入れない
            by_q = {r["question"]: r for r in rows}
            self.assertEqual((by_q["光の速さは？"]["rule"], by_q["光の速さは？"]["label"]), ("", "general"))
            self.assertIn("ルールで決まらない", by_q["光の速さは？"]["check"])
            self.assertIn("直後に言い直し", by_q["明日の天気は？"]["check"])
            # お金の話は外に出さない
            self.assertNotIn("今月いくら使った？", [r["question"] for r in intent.read_csv(outside)])
            # 人が直したラベルと「済」は、作り直しても残る
            for r in rows:
                if r["question"] == "光の速さは？":
                    r["label"], r["check"] = "general", "済"
                if r["question"] == "明日の天気は？":
                    r["label"] = "search"
            intent.write_csv(path, rows)
            intent.make_dataset(cfg)
            by_q = {r["question"]: r for r in intent.read_csv(path)}
            self.assertEqual(by_q["光の速さは？"]["check"], "済")
            self.assertEqual(by_q["明日の天気は？"]["label"], "search")

    def test_outside_ok(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            self.assertTrue(intent.outside_ok("光の速さは？", cfg))
            for t in ["3000円のランチ", "a@example.com に送って", "090-1234-5678 に電話", "今月いくら使った？", "明日の予定は？", "食費はいくら？", "最近よく眠れない"]:
                self.assertFalse(intent.outside_ok(t, cfg), t)


@unittest.skipUnless(HAS_SKLEARN, "scikit-learn が無い")
class TrainTest(unittest.TestCase):
    def test_train_then_check(self):
        samples = {"weather": ["明日の天気は", "今日は雨降る？", "傘いる？", "気温は何度", "週末の天気"],
                   "chat": ["おはよう", "ありがとう", "おやすみ", "こんにちは", "ただいま"],
                   "general": ["光の速さは", "富士山の高さは", "英語でりんごは", "1足す1は", "日本の首都は"]}
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            rows = []
            for label, texts in samples.items():
                for i, t in enumerate(texts * 2):
                    rows.append({"datetime": f"2026-12-10T10:{len(rows):02}:00+09:00", "question": t + "？" * (i // 5),
                                 "brain": "", "why": "", "rule": "", "label": label, "check": ""})
            intent.write_csv(intent.data_dir(cfg) / "data.csv", rows)
            path, summary = intent.train(cfg, min_count=1)
            self.assertIn("学習しました：30件", summary)
            m = intent.IntentModel.load(path)
            self.assertEqual(m.predict("明日の天気は")[0], "weather")
            self.assertEqual(m.predict("おはよう")[0], "chat")
            write_logs(cfg, [("2026-12-14T10:00:00+09:00", "光の速さは？", "gemini")])
            with mock.patch("ray.intent.load_logs", return_value=[{"question": "光の速さは？"}]):
                report = intent.check_report(cfg)
            self.assertIn("ルールで決まらなかったもの 1件", report)

    def test_too_few_rows(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            with self.assertRaises(RuntimeError):
                intent.train(cfg)


class CheckTest(unittest.TestCase):
    def test_no_data_message(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            self.assertIn("--intent-train", intent.check_report(cfg))

    def test_uses_logged_intent(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            logs = [{"question": "明日の天気は？", "intent": "weather", "intent_p": 0.9},
                    {"question": "光の速さは？", "intent": "general", "intent_p": 0.8},
                    {"question": "近くのラーメン屋", "intent": "general", "intent_p": 0.6}]
            with mock.patch("ray.intent.load_logs", return_value=logs):
                report = intent.check_report(cfg)
            self.assertIn("3件：ルールとモデルが同じ 1件", report)
            self.assertIn("search → general：1件", report)


if __name__ == "__main__":
    unittest.main()
