"""RayChat のチャットを Cmd の Data/ray/chats に置く（2026-12-12）"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import chats, cmdlog, reminders


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


class PlaceTest(unittest.TestCase):
    def test_default_is_in_cmd(self):
        cfg = {"cmd_dir": "/x/Cmd", "ui": {"chats_dir": ""}}
        self.assertEqual(chats.chats_dir(cfg), Path("/x/Cmd/Data/ray/chats"))
        self.assertTrue(chats.in_cmd(cfg, chats.chats_dir(cfg)))

    def test_old_default_also_goes_to_cmd(self):
        cfg = {"cmd_dir": "/x/Cmd", "ui": {"chats_dir": "~/.ray/chats"}}
        self.assertEqual(chats.chats_dir(cfg), Path("/x/Cmd/Data/ray/chats"))

    def test_custom_place_outside_cmd(self):
        cfg = {"cmd_dir": "/x/Cmd", "ui": {"chats_dir": "/y/chats"}}
        self.assertEqual(chats.chats_dir(cfg), Path("/y/chats"))
        self.assertFalse(chats.in_cmd(cfg, Path("/y/chats")))

    def test_secrets_stay_out_of_cmd(self):
        cfg = {"cmd_dir": "/x/Cmd", "ui": {"chats_dir": ""}}
        self.assertEqual(chats.ray_home(cfg), Path("~/.ray").expanduser())
        self.assertEqual(reminders.default_path(cfg), Path("~/.ray/reminders.json").expanduser())


class MigrateTest(unittest.TestCase):
    def test_copies_only_missing_chats_and_keeps_old(self):
        with tempfile.TemporaryDirectory() as t:
            old, new = Path(t) / "old", Path(t) / "new"
            old.mkdir()
            new.mkdir()
            (old / ("a" * 16 + ".json")).write_text('{"id": "old"}')
            (old / ("b" * 16 + ".json")).write_text('{"id": "old"}')
            (old / "push.json").write_text("{}")  # チャットではないもの
            (new / ("b" * 16 + ".json")).write_text('{"id": "new"}')
            copied = chats.migrate(old, new)
            self.assertEqual([p.name for p in copied], ["a" * 16 + ".json"])
            self.assertEqual(json.loads((new / ("b" * 16 + ".json")).read_text())["id"], "new")  # 上書きしない
            self.assertFalse((new / "push.json").exists())
            self.assertTrue((old / ("a" * 16 + ".json")).exists())  # 前の方は残す


class CommitTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.cmd = Path(self.t.name) / "Cmd"
        self.cmd.mkdir()
        git(self.cmd, "init", "-q")
        git(self.cmd, "config", "user.email", "t@example.com")
        git(self.cmd, "config", "user.name", "t")
        (self.cmd / "README.md").write_text("x")
        git(self.cmd, "add", ".")
        git(self.cmd, "commit", "-qm", "init")
        self.cfg = {"cmd_dir": str(self.cmd), "ui": {"chats_dir": ""}, "log": {"push_delay": 3600}}
        self.old = Path(self.t.name) / "old"
        self.sync = cmdlog.Syncer(timer=lambda *a, **k: mock.Mock())
        self.p = [mock.patch.object(cmdlog, "SYNC", self.sync), mock.patch.object(chats, "OLD_DIR", str(self.old))]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()
        self.sync.dirs.clear()
        self.t.cleanup()

    def files(self):
        return git(self.cmd, "ls-files").split()

    def test_one_commit_per_exchange(self):
        c = chats.open_chats(self.cfg)
        cid = c.create()["id"]
        self.assertEqual(self.files(), ["README.md"])  # 空のチャットは入れない
        c.add(cid, "you", "フランスの首都は？")
        self.assertEqual(self.files(), ["README.md"])  # 頼みは答えといっしょに
        c.add(cid, "ray", "パリです。", state={"conv": "x"})
        path = f"Data/ray/chats/{cid}.json"
        self.assertIn(path, self.files())
        self.assertIn("フランスの首都は？", git(self.cmd, "log", "-1", "--format=%s"))
        self.assertEqual(git(self.cmd, "status", "--porcelain"), "")
        self.assertIn(str(self.cmd), self.sync.dirs)  # push は予約（まとめて送る）

    def test_rename_and_delete_are_committed(self):
        c = chats.open_chats(self.cfg)
        cid = c.create()["id"]
        c.add(cid, "you", "こんにちは")
        c.add(cid, "ray", "こんにちは。")
        self.assertTrue(c.rename(cid, "あいさつ"))
        self.assertIn("あいさつ", git(self.cmd, "show", f"HEAD:Data/ray/chats/{cid}.json"))
        self.assertTrue(c.delete(cid))
        self.assertNotIn(f"Data/ray/chats/{cid}.json", self.files())
        self.assertEqual(git(self.cmd, "status", "--porcelain"), "")

    def test_old_chats_are_moved_into_cmd(self):
        self.old.mkdir()
        cid = "c" * 16
        (self.old / f"{cid}.json").write_text(json.dumps({"id": cid, "title": "前の話", "messages": [], "state": {}}))
        with mock.patch.object(chats.threading, "Thread") as th:
            th.side_effect = lambda target, daemon: mock.Mock(start=target)
            c = chats.open_chats(self.cfg)
        self.assertEqual([x["title"] for x in c.list()], ["前の話"])
        self.assertIn(f"Data/ray/chats/{cid}.json", self.files())

    def test_outside_cmd_does_not_commit(self):
        cfg = dict(self.cfg, ui={"chats_dir": str(Path(self.t.name) / "elsewhere")})
        c = chats.open_chats(cfg)
        self.assertIsNone(c.on_save)


if __name__ == "__main__":
    unittest.main()
