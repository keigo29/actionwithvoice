import subprocess
import tempfile
import unittest
from pathlib import Path

from ray.chores import Chores, plan, test_result


class PlanTest(unittest.TestCase):
    def test_chore_only_requests(self):
        p = plan("プルして再起動して")
        self.assertEqual((p.pull, p.restart, p.push, p.test), (["self", "chat"], ["desk", "server"], [], False))
        p = plan("actionwithvoiceをプル\nそしてraychatもプル")
        self.assertEqual(p.pull, ["self", "chat"])
        self.assertEqual(plan("action with voiceをプルして").pull, ["self"])
        self.assertEqual(plan("机のレイも再起動").restart, ["desk"])
        self.assertEqual(plan("はい、サーバー版を起動し直して").restart, ["server"])
        self.assertEqual(plan("マック版を強制終了して起動し直して").restart, ["desk"])
        self.assertEqual(plan("rayを再起動").restart, ["desk", "server"])
        self.assertTrue(plan("テストを流して確かめて").test)
        self.assertEqual(plan("こみっととぷしゅして").push, ["self", "chat"])
        self.assertTrue(plan("コミットして push して").commit)
        self.assertEqual(plan("ギットハブにも送って").push, ["self", "chat"])
        self.assertEqual(plan("Mac 版を強制終了して起動し直して").restart, ["desk"])
        self.assertEqual(plan("Ray 本体の push を試して").push, ["self"])
        self.assertTrue(plan("テストを流してください").test)
        self.assertEqual(plan("反映するための再起動をして").restart, ["desk", "server"])

    def test_other_words_go_to_the_ai(self):
        for t in ("マックを再起動して", "再起動の方法を教えて", "再起動しないで", "カメラモード使いだから再起動",
                  "再起動とか必要ある？", "全て直して再起動", "コミットして再起動して", "通知のテストが落ちる件を直したい",
                  "プッシュしマージして", "テストの書き方は？", "送って"):
            self.assertIsNone(plan(t), t)


class TestResultTest(unittest.TestCase):
    def test_counts_and_names(self):
        ok, row, say = test_result("....\nRan 952 tests in 45.5s\n\nOK\n", 0)
        self.assertTrue(ok)
        self.assertIn("952件", say)
        out = ("FAIL: test_send (tests.test_push.PushTest.test_send)\n"
               "ERROR: test_open (tests.test_live.LiveTest.test_open)\nRan 10 tests in 1s\n\nFAILED (failures=1, errors=1)\n")
        ok, row, say = test_result(out, 1)
        self.assertFalse(ok)
        self.assertIn("PushTest.test_send", row[1])
        self.assertIn("LiveTest.test_open", row[1])
        self.assertIn("2件", say)


def git(root, *args):
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


class RepoTest(unittest.TestCase):
    """本物の git で：手元の上流（bare）に push・pull する"""

    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.up, self.me, self.other = d / "up.git", d / "me", d / "other"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.up)], check=True)
        for w in (self.me, self.other):
            subprocess.run(["git", "clone", "-q", str(self.up), str(w)], check=True, capture_output=True)
            git(w, "config", "user.email", "t@example.com")
            git(w, "config", "user.name", "t")
            git(w, "checkout", "-q", "-b", "main")
        (self.me / "a.txt").write_text("1")
        git(self.me, "add", ".")
        git(self.me, "commit", "-qm", "1")
        git(self.me, "push", "-qu", "origin", "main")
        git(self.other, "pull", "-q", "origin", "main")
        git(self.other, "branch", "-q", "--set-upstream-to=origin/main")
        self.cfg = {"cmd_dir": str(d / "nocmd"), "self_improve": {"dir": str(self.me)}, "ui": {"chat_dir": str(self.other)}}

    def test_pull_and_push(self):
        c = Chores(self.cfg)
        (self.me / "a.txt").write_text("2")
        git(self.me, "commit", "-qam", "2")
        done = c.handle("レイ本体をプッシュして")
        self.assertIn("1件を、ギットハブに送りました", done.text)
        done = c.handle("チャットをプルして")
        self.assertIn("1件の更新を取り込みました", done.text)
        self.assertEqual((self.other / "a.txt").read_text(), "2")
        self.assertIn("送るものがありませんでした", c.handle("レイ本体をプッシュして").text)

    def test_commit_request_with_changes_goes_to_ai(self):
        (self.me / "a.txt").write_text("dirty")
        self.assertIsNone(Chores(self.cfg).handle("レイ本体をコミットして push して"))

    def test_restart_needs_to_know_who_i_am(self):
        self.assertIsNone(Chores(self.cfg).handle("再起動して"))  # --text の試しなど


class RestartTest(unittest.TestCase):
    def make(self, me):
        calls, timers = [], []
        def run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        c = Chores({"cmd_dir": "/nope", "ui": {"port": 8765}}, run=run,
                   post=lambda url: calls.append(url) or True, later=lambda sec, f: timers.append(f))
        c.me = me
        return c, calls, timers

    def test_from_iphone_restarts_desk_now_and_itself_after_the_reply(self):
        c, calls, timers = self.make("server")
        done = c.handle("再起動して")
        self.assertEqual(calls, ["http://127.0.0.1:8765/api/restart"])
        self.assertIn("机のレイ、サーバーのレイを起動し直します", done.text)
        self.assertEqual(len(timers), 1)
        timers[0]()
        self.assertEqual(calls[-1][:3], ["launchctl", "kickstart", "-k"])

    def test_from_desk_restarts_server_now_and_itself_after_speaking(self):
        c, calls, timers = self.make("desk")
        order = []
        c.wait, c.restart_self = (lambda: order.append("wait")), (lambda: order.append("restart"))
        c.handle("両方再起動して")
        self.assertEqual(calls[0][:2], ["launchctl", "kickstart"])
        timers[0]()
        self.assertEqual(order, ["wait", "restart"])

    def test_only_the_other_one(self):
        c, calls, timers = self.make("desk")
        c.handle("サーバー版を再起動して")
        self.assertEqual((len(calls), timers), (1, []))


if __name__ == "__main__":
    unittest.main()
