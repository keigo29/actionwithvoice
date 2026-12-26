"""調べ役（OpenCode）と、Aider の画面"""

import json
import tempfile
import unittest
from pathlib import Path

from ray import aider, config, local, opencode
from tests.test_local import FakeClaude, gemini


def cfg(root: str):
    c = config.load("/nonexistent.toml")
    c["cmd_dir"] = root
    # 学習に使うモデル（Gemini 無料枠）での線引きを見る。学習しないモデルは test_no_train_* で見る
    c["opencode"].update(enabled=True, bin="opencode", model="google/gemini-flash-lite-latest")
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
        (self.root / "2026" / "12" / "15").mkdir(parents=True)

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
        # [0-9] を読まない OpenCode でも止まるよう、年のフォルダは名前でも止める
        self.assertEqual((read["2026/**"], read["*/2026/**"]), ("deny", "deny"))
        # grep は読めないファイルの中身も返すので止める。書き換え・コマンドも止める
        for tool in ("grep", "edit", "bash", "webfetch", "task", "execute", "search"):
            self.assertEqual(p[tool], "deny", tool)
        # 決めた道具（読む・ファイル名を探す・一覧）のほかは、新しい道具も含めて止める
        self.assertEqual(p["*"], "deny")
        self.assertEqual((p["glob"], p["list"]), ("allow", "allow"))

    def test_no_train_model_reads_everything_but_tools_stay_shut(self):
        p = opencode.permissions(self.root, trusted=True)
        self.assertEqual(p["read"], {"*": "allow"})
        for tool in ("*", "edit", "bash", "webfetch", "task", "execute", "search", "external_directory"):
            self.assertEqual(p[tool], "deny", tool)
        self.assertEqual(config.load("/nonexistent.toml")["opencode"]["model"], "opencode/deepseek-v4.1-flash-free")
        c = cfg(str(self.root))
        c["opencode"]["model"] = "opencode/deepseek-v4.1-flash-free"  # 既定（no_train にある）
        b = opencode.OpenCodeBrain(c, env={}, which=lambda b: "/bin/x")
        self.assertTrue(b.trusted())
        self.assertFalse(b.denied(["Projects/引越し貯金.md"]))
        c["opencode"]["model"] = "google/gemini-flash-lite-latest"
        self.assertFalse(b.trusted())
        self.assertTrue(b.denied(["Projects/引越し貯金.md"]))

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

    def test_project_creation_is_a_write_request(self):
        q = "チボールの新しいプロジェクトを作りたい"
        self.assertTrue(local.EDIT_RE.search(q), q)
        self.assertFalse(local.asks_cmd(q, "/nonexistent"), q)

    class Fake:
        limited = False

        def __init__(self, trusted=False):
            self.asked, self.histories, self._trusted = [], [], trusted

        def ready(self):
            return True

        def trusted(self):
            return self._trusted

        def denied(self, refs):
            return False

        def ask(self, text, on_text, history=None, today=""):
            self.asked.append(text)
            self.histories.append(history)
            on_text("仕組みです。")
            return local.Result(answer="仕組みです。", by="opencode")

    def test_routes_cmd_question_to_opencode_before_codex(self):
        class Fake(self.Fake):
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

    def test_no_train_model_also_takes_private_questions(self):
        # 2026-12-15：学習に使わず保存もしないモデルなら、お金・自分の話も OpenCode が読んで答える
        c = config.load("/nonexistent.toml")
        c["cmd_dir"] = "/tmp"
        oc = self.Fake(trusted=True)
        h = local.HybridBrain(c, FakeClaude(), gemini=gemini(key=""), opencode=oc)
        res = h.ask("引越しの貯金って計画だといくら貯める予定だっけ？", lambda t: None)
        self.assertEqual(res.by, "opencode")


class AiderScreenTest(unittest.TestCase):
    def test_scene_line_above_say_line(self):
        out = 'x.md を読みました。\n@画面 steps {"title":"流れ","steps":["a"],"current":0}\n\nレイ：流れは一つです。'
        self.assertEqual(aider.spoken_and_scene(out),
                         ("流れは一つです。", '@画面 steps {"title":"流れ","steps":["a"],"current":0}'))
        self.assertEqual(aider.spoken_and_scene("本文\nレイ：はい。"), ("はい。", ""))
        self.assertEqual(aider.spoken("レイ：はい。"), "はい。")


if __name__ == "__main__":
    unittest.main()
