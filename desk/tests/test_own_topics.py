"""自分の計画・作ったものの話は Claude へ。筋トレは聞かれた期間の記録を渡す。iPhone の記録"""

import datetime as dt
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import cmdlog, local, server


class OwnsTest(unittest.TestCase):
    def test_owns(self):
        with tempfile.TemporaryDirectory() as d:
            for p in ("Notes/行きたい場所.md", "Projects/副業.md", "2026/11/24/頭痛予測アプリ.md", "2026/11/24/デイリー.md"):
                (Path(d) / p).parent.mkdir(parents=True, exist_ok=True)
                (Path(d) / p).touch()
            for q in ("引っ越しの計画を話して", "頭痛予測アプリのしくみ", "頭痛アプリってどういう設計？", "行きたい場所を教えて"):
                self.assertTrue(local.owns(q, d), q)
            for q in ("引っ越しの荷造りのコツは？", "今日は何曜日だっけ", "フランスの首都は？", "副業って何？"):
                self.assertFalse(local.owns(q, d), q)

    def test_asked_days(self):
        for q, n in (("私の1週間の筋トレ", 7), ("ココ一周間の", 7), ("今週の筋トレ", 7), ("最近の体重どう？", 30),
                     ("２週間の筋トレ", 14), ("この3か月", 90), ("10日間の", 10)):
            self.assertEqual(local.asked_days(q), n, q)

    def test_workout_days(self):
        row = {"exercise": "ベンチプレス", "weight_kg": "75", "reps": "3", "assisted": "1"}
        rows = [{**row, "date": d} for d in ("2026-11-23", "2026-11-24", "2026-11-30")]
        today = dt.date(2026, 11, 30)
        week = local.workout_days_text(rows, 7, today)
        self.assertIn("7日間で2日", week)
        self.assertNotIn("11-23", week)
        self.assertIn("ベンチプレス 75キロ3回補助あり", week)
        self.assertIn("30日間で3日、週あたり0.7回", local.workout_days_text(rows, 30, today))


class PhoneLogTest(unittest.TestCase):
    def test_stamped(self):
        out = io.StringIO()
        s = server.Stamped(out, clock=lambda: "11-30 08:00:00 ")
        print("こん", end="", file=s)
        self.assertEqual(out.getvalue(), "")
        print("にちは\n次", file=s)
        self.assertEqual(out.getvalue(), "11-30 08:00:00 こんにちは\n11-30 08:00:00 次\n")

    def test_via(self):
        for log, want in (({}, "desk"), ({"via": "iphone"}, "iphone")):
            with mock.patch.object(cmdlog, "write_qa") as w:
                cmdlog.log_async({"cmd_dir": "/x", "log": {"enabled": True, "push": False, "dir": "d", **log}}, "q", "a")
                for _ in range(100):
                    if w.called:
                        break
                    __import__("time").sleep(0.01)
                self.assertEqual(w.call_args.kwargs["extra"]["via"], want)
