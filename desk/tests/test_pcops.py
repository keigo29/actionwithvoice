import unittest

from ray import brain, pcops
from tests.test_ray import cfg


class PcOpsTest(unittest.TestCase):
    def test_wanted(self):
        self.assertEqual(pcops.wanted(cfg(), "VS Code で Ray を開いて"), {"vscode"})
        self.assertEqual(pcops.wanted(cfg(), "ブラウザでフォームに入力して"), {"browser"})
        self.assertEqual(pcops.wanted(cfg(), "今日の予定は？"), set())
        self.assertEqual(pcops.wanted(cfg(), "ブラウザーを開いて株式会社斜め上のページを出して"), {"browser"})
        self.assertEqual(pcops.wanted(cfg(), "Anthropic のサイトを開いて"), {"browser"})
        self.assertEqual(pcops.wanted(cfg(), "次のページを読んで"), set())
        self.assertEqual(pcops.wanted(cfg(), "VSコード開いて\n（今の質問）\nこんにちは"), set())

    def test_tools_only_when_wanted(self):
        self.assertNotIn("--mcp-config", brain.build_command(cfg()))
        cmd = brain.build_command(cfg(), ops={"browser"})
        self.assertIn("--mcp-config", cmd)
        self.assertIn("--strict-mcp-config", cmd)
        self.assertIn("mcp__playwright__browser_click", cmd)
        deny = cmd[cmd.index("--disallowedTools"):]
        self.assertIn("mcp__playwright__browser_run_code_unsafe", deny)
