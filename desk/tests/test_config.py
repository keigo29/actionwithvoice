"""設定：keys.env の鍵の読み込み"""

import tempfile
import unittest
from pathlib import Path

from ray import config


class LoadKeysTest(unittest.TestCase):
    def load(self, text, env):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "keys.env"
            p.write_text(text, encoding="utf-8")
            return config.load_keys(p, env)

    def test_reads_exports_and_skips_empty_and_comments(self):
        env = {"MISTRAL_API_KEY": "from-shell"}
        names = self.load('# 説明\nexport GROQ_API_KEY="gsk_1"\nexport MISTRAL_API_KEY=""\n'
                          "OPENROUTER_API_KEY='sk-or'  # コメント\n# export GEMINI_API_KEY=\"x\"\n", env)
        self.assertEqual(names, ["GROQ_API_KEY", "OPENROUTER_API_KEY"])
        self.assertEqual(env["GROQ_API_KEY"], "gsk_1")
        self.assertEqual(env["OPENROUTER_API_KEY"], "sk-or")
        self.assertEqual(env["MISTRAL_API_KEY"], "from-shell")  # 空の行はシェルの値を消さない
        self.assertNotIn("GEMINI_API_KEY", env)

    def test_file_wins_over_old_shell_value(self):
        env = {"GROQ_API_KEY": "old"}
        self.load('export GROQ_API_KEY="new"\n', env)
        self.assertEqual(env["GROQ_API_KEY"], "new")

    def test_missing_file(self):
        self.assertEqual(config.load_keys(Path("/nonexistent/keys.env"), {}), [])


if __name__ == "__main__":
    unittest.main()
