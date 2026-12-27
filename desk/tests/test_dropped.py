"""Aider・OpenCode・定番の返事・n8n を外したあと（2026-12-27）：頼みがどこへ行くか"""

import tempfile
import unittest
from pathlib import Path

from ray import config, local
from tests.test_codex import FakeCodex
from tests.test_local import FakeClaude, FakeOllama, cfg, gemini

HERE = Path(__file__).resolve().parents[1]


class DroppedTest(unittest.TestCase):
    def make(self, root):
        c = cfg()
        c["cmd_dir"] = root
        c["codex"]["enabled"] = True
        self.cx, self.claude = FakeCodex(), FakeClaude()
        return local.HybridBrain(c, self.claude, local.LocalBrain(c, urlopen=FakeOllama()), gemini(key=""), codex=self.cx)

    def test_cmd_work_and_questions_go_to_codex(self):
        """前に Aider・OpenCode が受けていた頼みは、Codex（Cmd）が受ける。Claude は起こさない"""
        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "Inbox.md").write_text("", encoding="utf-8")
            for q in ["インボックスに牛乳を買うを追加して", "引っ越しの計画を教えて", "Cmdの中のプロジェクト一覧を教えて"]:
                h = self.make(root)
                self.assertEqual(h.ask(q, lambda t: None).by, "codex_cmd", q)
                self.assertEqual(self.claude.calls, [], q)

    def test_work_lane_is_codex_then_claude(self):
        self.assertEqual([s for s in local.HybridBrain.STAGES if "aider" in s or "opencode" in s], [])
        for s in local.HybridBrain.STAGES:
            self.assertTrue(callable(getattr(local.HybridBrain, s)), s)

    def test_old_settings_do_not_break(self):
        """config.toml に前の設定が残っていても、起動できる"""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.toml"
            p.write_text('[aider]\nenabled = true\n[opencode]\nenabled = true\n[n8n]\nenabled = true\n[notify]\nenabled = true\n', encoding="utf-8")
            self.assertEqual(config.load(str(p))["notify"]["wait_sec"], 600)

    def test_words_that_mean_edit(self):
        # 2026-12-06：「反映して」が読むだけの質問と見なされ、Codex が読み取り専用で「更新できない」と断った
        for q in ["それを筋トレアプリのメニューに反映して", "メニューを更新して", "この計画を適用して", "チボールの新しいプロジェクトを作りたい"]:
            self.assertTrue(local.EDIT_RE.search(q), q)

    def test_private_files(self):
        self.assertTrue(local.is_sensitive("メモして", ["2026/12/04/デイリー.md"]))
        self.assertTrue(local.is_sensitive("まとめて", ["Data/kakei.json"]))
        self.assertFalse(local.is_sensitive("牛乳を追加して", ["Inbox.md"]))


if __name__ == "__main__":
    unittest.main()
