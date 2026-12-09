"""タイマーのアラーム（2026-12-07）：止めるまでくり返す・止め方・タイマーごとの入り切り"""

import datetime as dt
import tempfile
import threading
import time
import unittest
from pathlib import Path

from ray import alarm, reminders


class FakeProc:
    def __init__(self):
        self.done = threading.Event()

    def wait(self, timeout=None):
        self.done.wait(timeout)

    def terminate(self):
        self.done.set()


class FakeSfx:
    def __init__(self):
        self.started = []

    def start(self, name, volume=None):
        self.started.append(name)
        p = FakeProc()
        threading.Timer(0.02, p.done.set).start()
        return p


class FakeHub:
    def __init__(self):
        self.state = {}

    def set(self, **kw):
        self.state.update(kw)


class AlarmTest(unittest.TestCase):
    def test_repeats_until_stopped(self):
        sfx, hub = FakeSfx(), FakeHub()
        a = alarm.Alarm(lambda: sfx, hub=hub, gap=0.01)
        a.start("t1", "ラーメン")
        self.assertEqual(hub.state["alarm"], {"id": "t1", "label": "ラーメン"})
        time.sleep(0.15)
        self.assertGreaterEqual(len(sfx.started), 2)  # くり返す
        self.assertTrue(a.stop())
        self.assertIsNone(hub.state["alarm"])
        n = len(sfx.started)
        time.sleep(0.1)
        self.assertLessEqual(len(sfx.started), n + 1)
        self.assertFalse(a.stop())  # もう鳴っていない

    def test_stops_by_itself_after_max(self):
        hub = FakeHub()
        a = alarm.Alarm(lambda: FakeSfx(), hub=hub, gap=0.01, max_sec=0.1)
        a.start("t1")
        time.sleep(0.4)
        self.assertFalse(a.active)
        self.assertIsNone(hub.state["alarm"])

    def test_stop_words(self):
        for q in ["止めて", "アラーム止めて", "ストップ", "わかった", "OK", "タイマーを止めて"]:
            self.assertTrue(alarm.STOP_RE.match(q), q)
        for q in ["止めてから考えて", "3分タイマー"]:
            self.assertFalse(alarm.STOP_RE.match(q), q)


class TimerAlarmStoreTest(unittest.TestCase):
    def test_alarm_flag_and_cancel_one(self):
        with tempfile.TemporaryDirectory() as d:
            store = reminders.Reminders(Path(d) / "r.json")
            now = dt.datetime(2026, 12, 7, 23, 0, tzinfo=dt.timezone.utc)
            a = store.add(now + dt.timedelta(minutes=3), "ラーメン", kind="timer", total=180, alarm=True)
            b = store.add(now + dt.timedelta(minutes=5), "", kind="timer", total=300, alarm=False)
            view = {t["id"]: t for t in store.timers_view(now)}
            self.assertTrue(view[a["id"]]["alarm"])
            self.assertFalse(view[b["id"]]["alarm"])
            self.assertTrue(store.set_alarm(b["id"], True))
            self.assertTrue({t["id"]: t for t in store.timers_view(now)}[b["id"]]["alarm"])
            self.assertTrue(store.cancel_one(a["id"]))
            self.assertEqual([t["id"] for t in store.timers_view(now)], [b["id"]])  # 1つだけ止まる

    def test_parse_alarm_words(self):
        self.assertEqual(reminders.parse_timer("アラームなしで3分タイマー"), {"op": "set", "seconds": 180, "label": "", "alarm": False})
        self.assertEqual(reminders.parse_timer("ラーメンのタイマー3分")["label"], "ラーメン")
        self.assertNotIn("alarm", reminders.parse_timer("3分タイマー"))  # 言わなければ設定（[timer] alarm）のまま

    def test_clock_alarm(self):
        p = reminders.parse_timer
        self.assertEqual(p("6時半にアラームをかけて"), {"op": "clock", "hour": 6, "minute": 30})
        self.assertEqual(p("7時にアラーム"), {"op": "clock", "hour": 7, "minute": 0})
        self.assertIsNone(p("7時にアラームって鳴る？"))
        self.assertEqual(p("明日の7時にアラームをセットして"), {"op": "clock", "hour": 7, "minute": 0, "day": 1})
        self.assertEqual(p("午後3時15分にアラーム設定して")["hour"], 15)
        self.assertIsNone(p("アラームを止めて"))  # 鳴っている間の「止めて」は alarm.py が受ける
        self.assertEqual(p("3分タイマー")["op"], "set")
        with tempfile.TemporaryDirectory() as d:
            store = reminders.Reminders(Path(d) / "r.json")
            now = dt.datetime(2026, 12, 7, 23, 0)
            it = store.add(now + dt.timedelta(hours=7, minutes=30), "アラーム", kind="timer", total=27000, alarm=True, clock=True)
            self.assertTrue(store.timers_view(now)[0]["clock"])
            self.assertEqual(store.timers_view(now)[0]["id"], it["id"])


if __name__ == "__main__":
    unittest.main()
