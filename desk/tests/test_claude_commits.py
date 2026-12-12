"""Cmd の書き込みを Ray に集める：Claude は git を使わず、Ray が形を確かめてコミットする（2026-12-12）"""
import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import brain, codex
from tests.test_ray import cfg


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


class FakeProc:
    def __init__(self, root, writes):
        self.root, self.writes = Path(root), writes
        self.stdin = io.StringIO()
        self.stdout = io.StringIO('{"type":"result","result":"書きました。","session_id":"s"}\n')
        self.stderr = io.StringIO("")

    def wait(self):
        for rel, text in self.writes.items():
            (self.root / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.root / rel).write_text(text, encoding="utf-8")
        return 0

    def poll(self):
        return 0

    def kill(self):
        pass


class ClaudeCommitTest(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.TemporaryDirectory()
        self.root = Path(self.t.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "t")
        (self.root / "Inbox.md").write_text("# Inbox\n", encoding="utf-8")
        (self.root / "メモ.md").write_text("下書き\n", encoding="utf-8")  # 前からある、まだコミットしていない変更
        git(self.root, "add", "Inbox.md")
        git(self.root, "commit", "-qm", "init")
        self.saved = []

    def tearDown(self):
        self.t.cleanup()

    def ask(self, writes):
        c = cfg()
        c["cmd_dir"] = str(self.root)
        b = brain.Brain(c, popen=lambda *a, **k: FakeProc(self.root, writes))
        save = lambda cfg, path, msg: self.saved.append(Path(path).relative_to(self.root).as_posix())  # noqa: E731
        with mock.patch("ray.actions.pull_first"), mock.patch("ray.actions.save", save):
            return b.ask("インボックスに足して", lambda t: None)

    def test_good_files_are_committed_by_ray(self):
        res = self.ask({"Inbox.md": "# Inbox\n- [ ] 牛乳を買う\n", "Notes/新しい.md": "---\ntags: [メモ]\n---\n本文\n"})
        self.assertEqual(sorted(self.saved), ["Inbox.md", "Notes/新しい.md"])
        self.assertNotIn("メモ.md", self.saved)  # 前からあった変更は巻き込まない
        self.assertEqual(sorted(res.usage["wrote"]), ["Inbox.md", "Notes/新しい.md"])

    def test_broken_files_are_left_uncommitted(self):
        res = self.ask({"Inbox.md": "# Inbox\n- [] 形が崩れた\n", "Notes/よい.md": "本文\n"})
        self.assertEqual(self.saved, ["Notes/よい.md"])
        self.assertEqual(res.usage["unformatted"], ["Inbox.md"])
        self.assertIn("形が崩れた", (self.root / "Inbox.md").read_text())  # 消さずに残す

    def test_claude_is_not_allowed_to_use_cmd_git(self):
        for tool in brain.SAFE_TOOLS:
            self.assertNotRegex(tool, r"^Bash\(git (add|commit|pull|push)")
        self.assertIn("git（add・commit・pull・push）は使わない", brain.VOICE_PROMPT)


class CommitCheckedTest(unittest.TestCase):
    def test_returns_good_and_bad(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            git(root, "init", "-q")
            (root / "a.md").write_text("- [ ] よい 📅 2026-12-12\n", encoding="utf-8")
            (root / "b.md").write_text("- [ ] 日付の形 📅 12/12\n", encoding="utf-8")
            saved = []
            good, bad = codex.commit_checked({}, root, set(), "Claude", save=lambda c, p, m: saved.append(p.name))
            self.assertEqual((good, bad, saved), (["a.md"], ["b.md"], ["a.md"]))


if __name__ == "__main__":
    unittest.main()
