"""Kaggle を声で動かす（段階2）：頼みの聞き分け・「はい」を待つ・見守り・知らせ・入れ替え・朝のまとめ"""

import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import actions, intent, intentcore, kagglerun, kagglevoice, routine, templates
from tests.test_intent import make_cfg
from tests.test_kagglerun import FakeKaggle, make_logs


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class VoiceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_cfg(Path(tmp.name))
        self.cfg["kaggle"] = {"username": "me", "min_accuracy": 0.8}
        make_logs(self.cfg)
        self.fake = FakeKaggle(statuses=("running", "running", "complete", "complete", "complete"))

        def kaggle(args, run=None, timeout=300):
            p = self.fake(["kaggle", *args])
            if p.returncode:
                raise kagglerun.KaggleError(p.stderr)
            return p.stdout

        patcher = mock.patch("ray.kagglerun.kaggle", side_effect=kaggle)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clock = Clock()
        self.told = []
        self.jobs = []  # 裏で動かすもの（テストでは手で動かす）
        self.v = kagglevoice.KaggleVoice(self.cfg, notify=self.told.append, clock=self.clock,
                                         sleep=lambda s: None, start=self.jobs.append)

    def run_jobs(self):
        while self.jobs:
            self.jobs.pop(0)()

    def test_not_configured_does_nothing(self):
        self.cfg["kaggle"]["username"] = ""
        with mock.patch.dict("os.environ", {"KAGGLE_USERNAME": ""}):
            self.assertIsNone(self.v.handle("振り分けのモデルを学習し直して"))

    def test_other_talk_is_not_for_kaggle(self):
        for t in ["明日の天気は？", "はい", "前の話に戻して", "学習塾を探して"]:
            self.assertIsNone(self.v.handle(t), t)

    def test_whole_flow_by_voice(self):
        said = self.v.handle("振り分けのモデルを学習し直して")
        self.assertIn("外に出してよい45件", said)
        self.assertIn("「はい」", said)
        self.assertFalse(any(c[:2] == ["kernels", "push"] for c in self.fake.calls))  # まだ始めない
        self.assertIn("送って", self.v.handle("はい"))
        self.run_jobs()  # 学習を始める → 見守り（5分ごと）→ 終わったら取ってきて試験 → 知らせる
        self.assertTrue(any(c[:2] == ["kernels", "push"] for c in self.fake.calls))
        self.assertEqual(len(self.told), 1)
        self.assertIn("合格です", self.told[0])
        self.assertIn("終わりました", self.v.handle("学習どうなった？"))
        cur = intent.model_path(self.cfg)
        intentcore.IntentModel(["chat"], [0.0], {}).save(cur)
        self.assertIn("入れ替えました", self.v.handle("新しいモデルにして"))
        self.assertIn("1つ前に戻しました", self.v.handle("前のモデルに戻して"))
        self.assertIn("戻せる前のモデルがありません", self.v.handle("前のモデルに戻して"))
        self.assertEqual(self.v.news(), "")  # もう話したので、朝のまとめには足さない

    def test_yes_expires_and_other_words_cancel(self):
        self.v.handle("Kaggleで学習して")
        self.clock.t = 61
        self.assertIsNone(self.v.handle("はい"))
        self.v.handle("振り分けを再学習して")
        self.assertIsNone(self.v.handle("やっぱりいい"))
        self.assertIsNone(self.v.handle("はい"))
        self.assertFalse(self.jobs)

    def test_status_while_running_and_before_any(self):
        self.assertIn("まだ Kaggle で", self.v.handle("学習どうなった？"))
        self.v.handle("振り分けのモデルを学習し直して")
        self.v.handle("はい")
        self.jobs.pop(0)()  # 始めるところだけ（見守りはまだ）
        self.assertIn("学習中です", self.v.handle("学習の様子は？"))
        self.assertIn("もう Kaggle で学習中", self.v.handle("振り分けのモデルを学習し直して"))

    def test_finished_while_ray_was_stopped(self):
        """Ray を止めている間に終わった：起動したら見守りを続け、終わっていれば取ってきて知らせる"""
        intent.make_dataset(self.cfg)  # 前に学習を始めたときに作ってある
        kagglerun.save_state(self.cfg, "intent", {"status": "running", "kernel": "me/ray-intent-train",
                                                  "started": "2026-12-14T10:00:00+09:00"})
        self.fake.statuses = ["complete", "complete"]
        self.v.resume()
        self.v.resume()  # 2回呼んでも見守りは1つ
        self.assertEqual(len(self.jobs), 1)
        self.run_jobs()
        self.assertIn("合格です", self.told[0])

    def test_not_passing_cannot_be_used(self):
        self.fake.model = intentcore.IntentModel(["chat"], [0.0], {})
        self.v.handle("振り分けのモデルを学習し直して")
        self.v.handle("はい")
        self.run_jobs()
        self.assertIn("足りませんでした", self.told[0])
        self.assertIn("入れ替えられる新しいモデルがありません", self.v.handle("新しいモデルにして"))

    def test_news_goes_to_the_morning_when_nobody_spoke_it(self):
        self.v.notify = None
        self.v.handle("振り分けのモデルを学習し直して")
        self.v.handle("はい")
        self.run_jobs()
        a = actions.Actions(self.cfg)
        a.kaggle = self.v
        with mock.patch("ray.routine.weather_part", return_value="晴れです。"):
            text, _ = routine.brief(self.cfg, a, dt.datetime(2026, 12, 15, 8, 0, tzinfo=templates.JST))
        self.assertIn("学習が終わりました", text)
        self.assertEqual(self.v.news(), "")  # 1回だけ

    def test_quota_and_too_few_rows(self):
        self.assertEqual(self.v.handle("GPUの残りは？"), "Kaggle の GPU は、今週1.2時間使って、残りは28.8時間です。")
        with mock.patch("ray.intent.make_dataset", return_value=(None, None, 3, 3)):
            self.assertIn("まだ足りません", self.v.handle("振り分けのモデルを学習し直して"))

    def test_actions_answers_without_claude(self):
        a = actions.Actions({**self.cfg, "actions": {"enabled": True}})
        a.kaggle = self.v
        done = a.run("学習どうなった？")
        self.assertEqual(done.log["name"], "kaggle")
        self.assertIn("まだ Kaggle で", done.text)


    def test_assistant_two_turns_without_claude(self):
        from ray.app import Assistant
        from ray.ui import StateHub
        from tests.test_ray import FakeBrain, FakeSpeaker
        cfg = {**self.cfg, "actions": {"enabled": True, "push": False}}
        b = FakeBrain([])
        a = Assistant(cfg, b, FakeSpeaker(), StateHub(), log=lambda *x, **k: None)
        a.actions.kaggle = self.v
        self.assertIn("はいと言って", a.handle_text("振り分けのモデルを学習し直して"))
        self.assertFalse(a.awaiting_confirm)  # Claude の確認待ちにはしない（「はい」を Ray が受ける）
        self.assertIn("送って", a.handle_text("はい"))
        self.assertEqual(b.calls, [])


class FetchWithoutDataTest(unittest.TestCase):
    def test_no_rows_is_an_error_not_a_zero_score(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = make_cfg(Path(d))
            cfg["kaggle"] = {"username": "me"}
            kagglerun.save_state(cfg, "intent", {"status": "complete", "kernel": "me/ray-intent-train"})
            fake = FakeKaggle()
            with mock.patch("ray.kagglerun.shutil.which", return_value="/usr/bin/kaggle"):
                with self.assertRaises(kagglerun.KaggleError) as e:
                    kagglerun.fetch(cfg, "intent", run=fake)
            self.assertIn("試験に使う記録がありません", str(e.exception))


if __name__ == "__main__":
    unittest.main()
