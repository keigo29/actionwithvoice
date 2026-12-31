"""ノートの台本を、そのままプレゼンで話す（「cmdの画期的な仕組みについて解説して」）"""
import tempfile
import unittest
from pathlib import Path

from ray import script
from tests.test_freetier import FakeGeminiHttp, FakeHttp
from tests.test_owner_gate import hybrid

NOTE = '''---
tags: [使い方]
yobikata: [cmdの仕組み, cmd]
---
# しくみ
## 台本
<!-- 書き方
@画面 text {"title":"話さない"} -->
@画面 text {"title":"結論","body":"集まる"}
一か所に集まります。
アプリも読みます。

@画面 steps {"title":"壊れた",
壊れていても話します。
@画面 steps {"title":"流れ","steps":["入れる","まとまる"],"current":0}
入れると、まとまります。
## ほかの話
これは話しません。
'''


class ScriptTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        (self.root / "Notes").mkdir()
        (self.root / "Notes" / "Cmdのしくみ.md").write_text(NOTE, encoding="utf-8")
        (self.root / "Notes" / "ふつう.md").write_text("# 台本なし", encoding="utf-8")

    def test_ways_to_ask(self):
        for q in ["cmdの画期的な仕組みついて解説して", "cmdの画期的な仕組みについて解説して", "cmdのしくみについて教えて", "CMDの仕組みを説明して",
                  "コマンドの仕組みについて", "コンプリートマークダウンの仕組みについて解説して", "cmdの仕組みは？", "cmdって何？", "Cmdのしくみを詳しく教えてください", "cmdの仕組みを手短に教えて"]:
            self.assertTrue(script.find(self.root, q), q)
        for q in ["cmdの仕組みをノートに書いて", "cmdに予定を追加して", "cmdの仕組みを変えて", "レイの仕組みを教えて", "ふつうについて教えて", "コマンドを動かして", "こんにちは", ""]:
            self.assertEqual(script.find(self.root, q), [], q)

    def test_only_the_script_is_spoken(self):
        got = script.find(self.root, "cmdの仕組みを解説して")
        self.assertEqual([s for _, s in got], [["一か所に集まります。", "アプリも読みます。"], ["壊れていても話します。"], ["入れると、まとまります。"]])
        self.assertEqual(got[1][0], "")
        self.assertEqual(len(script.find(self.root, "cmdの仕組みを手短に解説して")), 1)

    def test_plays_without_any_ai(self):
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http)
        h.cfg["cmd_dir"] = str(self.root)
        got = []
        res = h.ask("cmdの画期的な仕組みについて解説して", got.append)
        self.assertEqual((http.calls, claude.calls), ([], []))
        self.assertTrue(got[0].startswith("@画面 text") and got[0].endswith("\n一か所に集まります。"))
        self.assertEqual(got[1], "アプリも読みます。")
        self.assertEqual(h.history[-1][2], "codex_cmd")  # Cmd を読んだ答えの扱い（持ち主のデータらしいものは、外に引き継がない）


if __name__ == "__main__":
    unittest.main()
