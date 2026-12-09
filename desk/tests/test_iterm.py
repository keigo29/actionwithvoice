"""iTerm の外で起動されたら、iTerm で起動し直す（キーの許可は iTerm にだけある）"""

import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from ray import __main__ as m


class ItermTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.app = Path(__file__)  # 「iTerm がある」の代わり

    def run_ok(self, cmd, **kw):
        self.calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    @unittest.skipUnless(sys.platform == "darwin", "Mac だけ")
    def test_hands_off_from_other_apps(self):
        self.assertTrue(m.hand_to_iterm(["--no-ui"], env={"TERM_PROGRAM": "vscode"}, run=self.run_ok, app=self.app))
        script = self.calls[0][-1]
        self.assertIn('tell application "iTerm"', script)
        self.assertIn("-m ray --no-ui", script)
        self.assertTrue(m.hand_to_iterm([], env={}, run=self.run_ok, app=self.app))  # 裏で起動（ターミナルなし）

    def test_stays_in_iterm_or_when_asked(self):
        for env in ({"TERM_PROGRAM": "iTerm.app"}, {"RAY_STAY": "1"}, {"SSH_CONNECTION": "x"}):
            self.assertFalse(m.hand_to_iterm([], env=env, run=self.run_ok, app=self.app), env)
        self.assertFalse(m.hand_to_iterm([], env={}, run=self.run_ok, app=Path("/nowhere/iTerm.app")))
        self.assertEqual(self.calls, [])

    @unittest.skipUnless(sys.platform == "darwin", "Mac だけ")
    def test_keeps_running_when_osascript_fails(self):
        fail = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "not allowed")  # noqa: E731
        with mock.patch("builtins.print"):
            self.assertFalse(m.hand_to_iterm([], env={}, run=fail, app=self.app))

    @unittest.skipUnless(sys.platform == "darwin", "Mac だけ")
    def test_restart_outside_iterm_moves_to_iterm(self):
        # 2026-12-08：iTerm の外の Ray を画面の「再起動」で何度起動し直しても、同じ外のプロセスのままでキーが効かなかった
        self.assertTrue(m.hand_to_iterm([], env={m.RESTARTED: "1"}, run=self.run_ok, app=self.app))
        self.assertIn(f"{m.RESTARTED}=1 ", self.calls[0][-1])  # 画面のタブを増やさない

    def test_command_quotes_paths(self):
        c = m.iterm_command(["--config", "a b.toml"], cwd=Path("/x/my desk"))
        self.assertTrue(c.startswith("cd '/x/my desk' && "))
        self.assertTrue(c.endswith(" -m ray --config 'a b.toml'"))


if __name__ == "__main__":
    unittest.main()
