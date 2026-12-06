import json
import tempfile
import unittest
from pathlib import Path

from ray.tasks import KEEP, Tasks


class TasksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [1000.0]
        self.t = Tasks(Path(self.tmp.name) / "tasks", clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_start_update_finish(self):
        tid = self.t.start("今週の予定を調べて", "abc")
        got = self.t.list()["tasks"][0]
        self.assertEqual((got["state"], got["title"], got["thread"]), ("running", "今週の予定を調べて", "abc"))
        self.t.update(tid, [{"text": "読んでいます：予定", "sec": 1.2}])
        self.now[0] += 5
        self.t.finish(tid, True, "今週は3件です", by="claude", steps=[{"text": "まとめました", "sec": 4.0}])
        got = self.t.list()["tasks"][0]
        self.assertEqual((got["state"], got["by"], got["sec"], got["result"]), ("done", "claude", 5.0, "今週は3件です"))
        self.assertEqual(got["steps"][0]["text"], "まとめました")

    def test_failed_and_long_result(self):
        tid = self.t.start("x")
        self.t.finish(tid, False, "あ" * 1000)
        got = self.t.list()["tasks"][0]
        self.assertEqual(got["state"], "failed")
        self.assertLessEqual(len(got["result"]), 401)

    def test_running_first(self):
        a = self.t.start("古い")
        self.now[0] += 1
        b = self.t.start("新しい")
        self.t.finish(b, True, "ok")
        self.assertEqual([x["id"] for x in self.t.list()["tasks"]], [a, b])

    def test_restart_settles_running(self):
        self.t.start("途中")
        again = Tasks(self.t.dir, clock=lambda: 2000.0)
        got = again.list()["tasks"][0]
        self.assertEqual(got["state"], "failed")
        self.assertIn("途中で止まりました", got["result"])

    def test_prune(self):
        for i in range(KEEP + 5):
            self.t.start(f"頼み{i}")
        self.assertEqual(len(self.t.list()["tasks"]), KEEP)

    def test_bad_file_ignored(self):
        self.t.start("a")
        (self.t.dir / ("f" * 16 + ".json")).write_text("{こわれた", encoding="utf-8")
        self.assertEqual(len(self.t.list()["tasks"]), 1)

    def test_update_after_finish_ignored(self):
        tid = self.t.start("a")
        self.t.finish(tid, True, "ok")
        self.t.update(tid, [{"text": "遅れた進み具合", "sec": 9}])
        self.assertEqual(self.t.list()["tasks"][0]["steps"], [])


if __name__ == "__main__":
    unittest.main()
