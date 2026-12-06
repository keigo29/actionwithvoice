"""調べ役（OpenCode＋Gemini 無料枠）と、Aider の画面"""

import json
import tempfile
import unittest
from pathlib import Path

from ray import aider, config, local, opencode
from tests.test_local import FakeClaude, gemini


def cfg(root: str):
    c = config.load("/nonexistent.toml")
    c["cmd_dir"] = root
    c["opencode"].update(enabled=True, bin="opencode")
    c["gemini"]["api_key"] = "gk"
    return c


def events(*texts, read=()):
    lines = [json.dumps({"type": "tool_use", "part": {"tool": "read", "state": {"input": {"filePath": p}}}})
             for p in read]
    lines += [json.dumps({"type": "text", "part": {"text": t}}) for t in texts]
    return "\n".join(lines) + "\n"


class FakeProc:
    def __init__(self, out="", rc=0, err=""):
        self.out, self.returncode, self.err = out, rc, err
        self.cmd = self.kw = None

    def communicate(self):
        return self.out, self.err

    def poll(self):
        return self.returncode

    def kill(self):
        pass


class NoGit:
    def __call__(self, *a, **kw):
        class R:
            returncode, stdout = 0, ""
        return R()


class OpenCodeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "Projects").mkdir()
        (self.root / "Projects" / "引越し貯金.md").write_text("---\ntags: [プライベート, お金]\n---\n貯金", encoding="utf-8")
        (self.root / "Projects" / "副業.md").write_text("---\ntags: [仕事]\n---\n", encoding="utf-8")
        (self.root / "Projects" / "どこなに.md").write_text("---\ntags: [個人開発]\n---\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def brain(self, proc):
        seen = {}

        def popen(cmd, **kw):
            seen["cmd"], seen["env"] = cmd, kw["env"]
            seen["config"] = json.loads(Path(kw["env"]["OPENCODE_CONFIG"]).read_text(encoding="utf-8"))
            return proc
        b = opencode.OpenCodeBrain(cfg(str(self.root)), popen=popen, run=NoGit(), env={}, which=lambda b: "/bin/x")
        return b, seen

    def test_denies_private_files_and_content_search(self):
        p = opencode.permissions(self.root)
        read = p["read"]
        for d in ("[0-9][0-9][0-9][0-9]/**", "Data/**", "Finance/**", "Projects/引越し貯金.md", "Projects/副業.md"):
            self.assertEqual(read[d], "deny", d)
        self.assertNotIn("Projects/どこなに.md", read)
        # grep は読めないファイルの中身も返すので止める。書き換え・コマンドも止める
        for tool in ("grep", "edit", "bash", "webfetch", "task"):
            self.assertEqual(p[tool], "deny", tool)

    def test_answers_with_screen_and_passes_key_only_to_this_run(self):
        proc = FakeProc(events('@画面 note {"path":"Projects/どこなに.md","quote":"x"}\n位置を記録するアプリです。',
                               read=[str(self.root / "Projects/どこなに.md")]))
        b, seen = self.brain(proc)
        said = []
        res = b.ask("どこなにってどんなアプリだっけ？", said.append)
        self.assertEqual((res.by, res.answer), ("opencode", "位置を記録するアプリです。"))
        self.assertTrue(said[0].startswith("@画面 note"))
        self.assertEqual(res.usage["read"], ["Projects/どこなに.md"])
        self.assertIn("--standalone", seen["cmd"])
        self.assertEqual(seen["env"]["GOOGLE_GENERATIVE_AI_API_KEY"], "gk")
        self.assertEqual(seen["config"]["permission"]["grep"], "deny")
        self.assertFalse(Path(seen["env"]["OPENCODE_CONFIG"]).exists())  # 設定は終わったら消す

    def test_short_note_directive_is_a_scene_not_handoff(self):
        # Gemini は2つ目の画面を「@note」と短く書く。回す合図と取り違えない
        text = ('@画面 diagram {"title":"仕組み","code":"flowchart LR\\nA --> B"}\n'
                '@note {"path":"Design/アプリ/頭痛予報.md","quote":"気圧"}\n気圧から点数を出します。')
        b, _ = self.brain(FakeProc(events(text, read=["Design/アプリ/頭痛予報.md"])))
        said = []
        res = b.ask("頭痛予報の仕組みは？", said.append)
        self.assertEqual(res.answer, "気圧から点数を出します。")
        self.assertTrue(any(t.startswith("@画面 note") for t in said))
        self.assertEqual(res.usage["read"], ["Design/アプリ/頭痛予報.md"])

    def test_handoff_and_errors_are_not_answers(self):
        b, _ = self.brain(FakeProc(events("@クロード")))
        self.assertTrue(b.ask("引っ越しの計画は？", lambda t: None).is_error)
        b, _ = self.brain(FakeProc("", rc=1, err="429 RESOURCE_EXHAUSTED"))
        self.assertTrue(b.ask("どこなには？", lambda t: None).is_error)
        self.assertTrue(b.limited)

    def test_denied_refs(self):
        b, _ = self.brain(FakeProc())
        self.assertTrue(b.denied(["Projects/引越し貯金.md"]))
        self.assertTrue(b.denied(["2026/12/05/デイリー.md"]))
        self.assertFalse(b.denied(["Projects/どこなに.md"]))
        self.assertFalse(b.denied([]))

    def test_not_ready_without_bin_or_key(self):
        c = cfg(str(self.root))
        self.assertFalse(opencode.OpenCodeBrain(c, env={}, which=lambda b: None).ready())
        c["gemini"]["api_key"] = ""
        self.assertFalse(opencode.OpenCodeBrain(c, env={}, which=lambda b: "/bin/x").ready())


class AsksCmdTest(unittest.TestCase):
    def test_only_plain_questions_about_cmd(self):
        for q in ["頭痛予報アプリってどういう仕組みだっけ？", "Cmdの中のプロジェクト一覧を教えて", "引っ越しの計画を教えて"]:
            self.assertTrue(local.asks_cmd(q, "/nonexistent"), q)
        for q in ["今週の予定は？", "インボックスに牛乳を追加して", "おはよう", "ロゴを小文字にして",
                  "このコードを直して", "フランスの首都は？", "貯金の計画は？", "アプリのボタンを押せるようにして"]:
            self.assertFalse(local.asks_cmd(q, "/nonexistent"), q)

    def test_reflect_requests_are_edits_not_questions(self):
        # 2026-12-06：読むだけの質問と見なされ、Codex が読み取り専用で「更新できない」と断った
        for q in ["それを筋トレアプリのメニューに反映して", "メニューを更新して", "この計画を適用して"]:
            self.assertTrue(local.EDIT_RE.search(q), q)
            self.assertFalse(local.asks_cmd(q, "/nonexistent"), q)

    def test_routes_cmd_question_to_opencode_before_codex(self):
        class Fake:
            limited = False

            def __init__(self):
                self.asked = []

            def ready(self):
                return True

            def denied(self, refs):
                return False

            def ask(self, text, on_text, history=None, today=""):
                self.asked.append(text)
                on_text("仕組みです。")
                return local.Result(answer="仕組みです。", by="opencode")

        c = config.load("/nonexistent.toml")
        c["cmd_dir"] = "/tmp"
        oc = Fake()
        h = local.HybridBrain(c, FakeClaude(), gemini=gemini(key=""), opencode=oc)
        res = h.ask("頭痛予報アプリってどういう仕組みだっけ？", lambda t: None)
        self.assertEqual(res.by, "opencode")
        self.assertEqual(h.history[-1][2], "opencode")
        # 機微な話は OpenCode に渡さない
        h.ask("今週の予定は？", lambda t: None)
        self.assertEqual(oc.asked, ["頭痛予報アプリってどういう仕組みだっけ？"])


class AiderScreenTest(unittest.TestCase):
    def test_scene_line_above_say_line(self):
        out = 'x.md を読みました。\n@画面 steps {"title":"流れ","steps":["a"],"current":0}\n\nレイ：流れは一つです。'
        self.assertEqual(aider.spoken_and_scene(out),
                         ("流れは一つです。", '@画面 steps {"title":"流れ","steps":["a"],"current":0}'))
        self.assertEqual(aider.spoken_and_scene("本文\nレイ：はい。"), ("はい。", ""))
        self.assertEqual(aider.spoken("レイ：はい。"), "はい。")


if __name__ == "__main__":
    unittest.main()
