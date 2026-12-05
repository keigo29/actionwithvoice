"""作業の主役：Aider＋Groq（機微でない Cmd の作業）→ Codex → Claude"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from ray import aider, brain, local
from tests.test_codex import Clock, FakeCodex, FakeProc
from tests.test_local import FakeClaude, FakeOllama, cfg, gemini


class FakeAider:
    def __init__(self, fail=False, limited=False):
        self.calls = []
        self.fail = fail or limited
        self.limit_next = limited
        self.limited = False

    def ready(self):
        return True

    def ask(self, text, on_text, files, history=None, today=""):
        self.calls.append({"text": text, "files": files, "history": history, "today": today})
        self.limited = self.limit_next
        if self.fail:
            return brain.Result(answer="", is_error=True, by="aider")
        on_text("インボックスに足しました。")
        return brain.Result(answer="インボックスに足しました。", spoken=["インボックスに足しました。"], by="aider",
                            usage={"files": files})

    def cancel(self):
        pass


class RouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        for rel in ("Inbox.md", "Projects/副業.md", "Notes/AIに頼むこと.md", "Data/kakei.json"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x\n", encoding="utf-8")
        self.root = root

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, ai=None, cx=None):
        c = cfg()
        c["cmd_dir"] = str(self.root)
        c["local"]["enabled"] = False
        c["free"]["health_outside"] = False
        c["codex"].update(enabled=True, cmd=True)
        self.clock = Clock()
        self.ai, self.cx, self.claude = ai or FakeAider(), cx or FakeCodex(), FakeClaude()
        return local.HybridBrain(c, self.claude, local.LocalBrain(c, urlopen=FakeOllama()), gemini(key=""),
                                 codex=self.cx, aider=self.ai, clock=self.clock)

    def test_plain_cmd_work_goes_to_aider_with_target_files(self):
        h = self.make()
        res = h.ask("インボックスに牛乳を買うを追加して", lambda t: None)
        self.assertEqual(res.by, "aider")
        self.assertEqual(self.ai.calls[0]["files"], ["Inbox.md"])
        self.assertRegex(self.ai.calls[0]["today"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertEqual((self.cx.calls, self.claude.calls), ([], []))

    def test_sensitive_talk_skips_aider(self):
        h = self.make()
        for q in ["家計の残高をインボックスに書いて", "副業の仕事のメモを足して", "体重をメモして"]:
            res = h.ask(q, lambda t: None)
            self.assertEqual(res.by, "codex_cmd", q)
        self.assertEqual(self.ai.calls, [])

    def test_daily_and_money_files_skip_aider(self):
        self.assertTrue(local.is_sensitive("メモして", ["2026/12/04/デイリー.md"]))
        self.assertTrue(local.is_sensitive("まとめて", ["Data/kakei.json"]))
        self.assertFalse(local.is_sensitive("牛乳を追加して", ["Inbox.md"]))

    def test_questions_and_money_tagged_notes_skip_aider(self):
        # 質問は Aider に渡さない。お金のタグのノート（引越し貯金.md）は、書き換えでも渡さない（Groq に送っていた）
        (self.root / "Projects" / "引越し貯金.md").write_text("---\ntags: [プライベート, お金]\n---\n", encoding="utf-8")
        h = self.make()
        self.assertEqual(h.ask("インボックスには何がある？", lambda t: None).by, "codex_cmd")
        self.assertEqual(h.ask("引越し貯金のノートにメモを追加して", lambda t: None).by, "codex_cmd")
        self.assertEqual(self.ai.calls, [])

    def test_no_target_files_goes_to_codex(self):
        h = self.make()
        self.assertEqual(h.ask("このあいだのメモを整理して", lambda t: None).by, "codex_cmd")
        self.assertEqual(self.ai.calls, [])

    def test_aider_failure_falls_to_codex(self):
        h = self.make(ai=FakeAider(fail=True))
        self.assertEqual(h.ask("インボックスに牛乳を買うを追加して", lambda t: None).by, "codex_cmd")
        self.assertEqual(len(self.ai.calls), 1)

    def test_aider_limit_rests(self):
        h = self.make(ai=FakeAider(limited=True))
        h.ask("インボックスに牛乳を買うを追加して", lambda t: None)
        self.ai.fail = self.ai.limit_next = False
        self.clock.t += 30 * 60
        self.assertEqual(h.ask("インボックスにパンを追加して", lambda t: None).by, "codex_cmd")
        self.assertEqual(len(self.ai.calls), 1)
        self.clock.t += 31 * 60
        self.assertEqual(h.ask("インボックスにパンを追加して", lambda t: None).by, "aider")

    def test_aider_never_gets_private_answers(self):
        h = self.make()
        first = h.ask("今月の家計を見せて", lambda t: None)  # Codex（Cmd）が答える
        h.ask("インボックスに牛乳を買うを追加して", lambda t: None, session_id=first.session_id)
        self.assertEqual(self.ai.calls[0]["history"], [])


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class AiderBrainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "t")
        (self.root / "Inbox.md").write_text("# Inbox\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "init")
        self.cfg = cfg()
        self.cfg["cmd_dir"] = str(self.root)
        self.cfg["aider"]["enabled"] = True
        self.saved = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_aider(self, write, out="Inbox.md を直しました\nレイ：インボックスに牛乳を足しました。\n", code=0,
                  env=None):
        seen = {}
        root = self.root

        class Proc(FakeProc):
            def communicate(self, text=None):
                write(root)
                return self.out, self.err

        def popen(cmd, **kw):
            seen["cmd"], seen["kw"] = cmd, kw
            return Proc(out=out, err="", code=code)

        a = aider.AiderBrain(self.cfg, popen=popen, pull=lambda r: None, env=env or {"GROQ_API_KEY": "g"},
                             save=lambda c, path, msg: self.saved.append(path.name))
        res = a.ask("牛乳を買うを追加して", lambda t: None, files=["Inbox.md"], today="2026-12-04")
        return res, a, seen

    def test_good_edit_is_committed_and_reply_is_taken(self):
        def write(root):
            with (root / "Inbox.md").open("a", encoding="utf-8") as f:
                f.write("- [ ] 牛乳を買う\n")
            (root / ".aider.tags.cache.v4").mkdir()
            (root / ".aider.tags.cache.v4" / "x").write_text("cache", encoding="utf-8")
        res, a, seen = self.run_aider(write)
        self.assertEqual((res.answer, res.is_error), ("インボックスに牛乳を足しました。", False))
        self.assertEqual(self.saved, ["Inbox.md"])  # Aider 自身のファイルはコミットしない
        cmd = seen["cmd"]
        self.assertEqual(cmd[cmd.index("--model") + 1], "groq/openai/gpt-oss-120b")
        self.assertEqual(cmd[cmd.index("--file") + 1], "Inbox.md")
        for flag in ("--no-auto-commits", "--yes-always", "--no-gitignore"):
            self.assertIn(flag, cmd)
        self.assertEqual(cmd[cmd.index("--map-tokens") + 1], "0")
        message = cmd[cmd.index("--message") + 1]
        self.assertIn("2026-12-04", message)
        self.assertIn("最後の行に、「レイ：」", message)
        self.assertEqual(seen["kw"]["cwd"], str(self.root))

    def test_broken_format_is_undone(self):
        def write(root):
            with (root / "Inbox.md").open("a", encoding="utf-8") as f:
                f.write("- [] 牛乳を買う 📅 12/5\n")
        res, _, _ = self.run_aider(write)
        self.assertTrue(res.is_error)
        self.assertEqual(self.saved, [])
        self.assertEqual((self.root / "Inbox.md").read_text(encoding="utf-8"), "# Inbox\n")

    def test_no_reply_line_is_a_failure_and_undone(self):
        def write(root):
            (root / "新しい.md").write_text("- [ ] x\n", encoding="utf-8")
        res, _, _ = self.run_aider(write, out="Applied edit to 新しい.md\n")
        self.assertTrue(res.is_error)
        self.assertFalse((self.root / "新しい.md").exists())

    def test_rate_limit_is_noticed(self):
        res, a, _ = self.run_aider(lambda root: None, out="litellm.RateLimitError: GroqException - Rate limit reached",
                                   code=1)
        self.assertTrue(res.is_error)
        self.assertTrue(a.limited)

    def test_not_ready_without_key_or_files(self):
        a = aider.AiderBrain(self.cfg, popen=lambda *x, **k: self.fail("起動しない"), env={})
        self.assertFalse(a.ready())
        a = aider.AiderBrain(self.cfg, popen=lambda *x, **k: self.fail("起動しない"), env={"GROQ_API_KEY": "g"})
        self.assertTrue(a.ready())
        self.assertTrue(a.ask("x", lambda t: None, files=[]).is_error)
        self.cfg["aider"]["enabled"] = False
        self.assertFalse(a.ready())

    def test_spoken(self):
        self.assertEqual(aider.spoken("前置き\n**レイ**：はい、足しました。\n"), "はい、足しました。")
        self.assertEqual(aider.spoken("レイ: 了解です。"), "了解です。")
        self.assertEqual(aider.spoken("返事なし"), "")


if __name__ == "__main__":
    unittest.main()
