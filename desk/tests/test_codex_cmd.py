"""Codex をもっと使う（2026-12-04 決定）：Cmd の作業・持ち主のデータの話も Codex → Claude"""

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ray import brain, codex, local
from tests.test_codex import Clock, FakeCodex, FakeProc, LimitedClaude, make
from tests.test_local import FakeClaude, FakeGeminiHttp, FakeOllama, cfg, gemini


class RouteTest(unittest.TestCase):
    def test_private_and_cmd_work_go_to_codex_first(self):
        h, claude, cx, _ = make(cmd=True)
        for q in ["今月の家計を見せて", "予定を追加して", "インボックスに牛乳を足して", "仕事の資料をまとめて"]:
            res = h.ask(q, lambda t: None)
            self.assertEqual(res.by, "codex_cmd", q)
        self.assertEqual(claude.calls, [])
        self.assertEqual({c["where"] for c in cx.calls}, {"cmd"})

    def test_code_still_goes_to_ray_folder(self):
        h, claude, cx, _ = make(cmd=True)
        self.assertEqual(h.ask("このパイソンのコードをレビューして", lambda t: None).by, "codex")
        self.assertEqual(cx.calls[0]["where"], "self")

    def test_codex_failure_falls_back_to_claude_once(self):
        h, claude, cx, _ = make(cmd=True, cx=FakeCodex(fail=True))
        res = h.ask("今月の家計を見せて", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(len(cx.calls), 1)

    def test_codex_limit_rests_then_returns(self):
        cx = FakeCodex(limited=True)
        h, claude, cx, clock = make(cmd=True, cx=cx)
        self.assertEqual(h.ask("今月の家計を見せて", lambda t: None).by, "claude")
        cx.fail = cx.limit_next = False
        clock.t += 30 * 60  # 休み中は Codex を起こさない
        self.assertEqual(h.ask("今月の家計を見せて", lambda t: None).by, "claude")
        self.assertEqual(len(cx.calls), 1)
        clock.t += 31 * 60  # 60分たったら戻る
        self.assertEqual(h.ask("今月の家計を見せて", lambda t: None).by, "codex_cmd")

    def test_health_records_are_read_and_passed(self):
        h, claude, cx, _ = make(cmd=True)
        orig = local.health_text
        local.health_text = lambda c, kinds, days=30: "体重：12-03 70.2"
        try:
            res = h.ask("最近の体重どう？", lambda t: None)
        finally:
            local.health_text = orig
        self.assertEqual(res.by, "codex_cmd")
        self.assertEqual(cx.calls[0]["data"], "体重：12-03 70.2")

    def test_images_and_claude_followups_stay_with_claude(self):
        h, claude, cx, _ = make(cmd=True)
        self.assertEqual(h.ask("添付画像：これは何？", lambda t: None).by, "claude")
        self.assertEqual(cx.calls, [])

    def test_claude_limit_does_not_retry_codex(self):
        h, claude, cx, _ = make(cmd=True, claude=LimitedClaude(), cx=FakeCodex(fail=True))
        res = h.ask("今月の家計を見せて", lambda t: None)
        self.assertEqual(res.answer, local.CLAUDE_LIMIT)
        self.assertEqual(len(cx.calls), 1)

    def test_reply_to_cmd_codex_continues_there(self):
        h, claude, cx, _ = make(cmd=True)
        cx.ask = lambda text, on_text, history=None, where="self", data="": (
            cx.calls.append({"text": text, "where": where}) or brain.Result(
                answer="インボックスに足しましょうか？", spoken=["インボックスに足しましょうか？"], by="codex"))
        first = h.ask("牛乳のことをメモしておきたい", lambda t: None)
        res = h.ask("はい", lambda t: None, session_id=first.session_id)
        self.assertEqual(res.by, "codex_cmd")
        self.assertEqual([c["where"] for c in cx.calls], ["cmd", "cmd"])
        self.assertEqual(claude.calls, [])

    def test_cmd_codex_answers_never_reach_free_tiers(self):
        http = FakeGeminiHttp([["パリです。"]])
        c = cfg()
        c["codex"].update(enabled=True, cmd=True)
        c["local"]["enabled"] = False
        cx = FakeCodex()
        h = local.HybridBrain(c, FakeClaude(), local.LocalBrain(c, urlopen=FakeOllama()), gemini(http),
                              codex=cx, clock=Clock())
        first = h.ask("今月の家計を見せて", lambda t: None)
        self.assertEqual(first.by, "codex_cmd")
        h.ask("フランスの首都は？", lambda t: None, session_id=first.session_id)
        sent = json.dumps(http.bodies[0], ensure_ascii=False)
        self.assertNotIn("家計", sent)
        self.assertNotIn("コーデックスの答え", sent)


def git(root, *args):
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


class CmdWriteTest(unittest.TestCase):
    """Codex が Cmd に書いたものを、Ray が確かめてからコミットする"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.email", "t@example.com")
        git(self.root, "config", "user.name", "t")
        (self.root / "Inbox.md").write_text("# Inbox\n- [ ] 前からある\n", encoding="utf-8")
        (self.root / "AGENTS.md").write_text("CLAUDE.md を読む\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "init")
        self.cfg = cfg()
        self.cfg["cmd_dir"] = str(self.root)
        self.saved = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_codex(self, write, out="インボックスに足しました。", err="", code=0):
        seen = {}
        root = self.root

        class Proc(FakeProc):
            def communicate(self, text):
                seen["prompt"] = text
                write(root)
                return super().communicate(text)

        def popen(cmd, **kw):
            seen["cmd"], seen["cwd"] = cmd, kw["cwd"]
            return Proc(out=out, err=err, code=code)

        cx = codex.CodexBrain(self.cfg, popen=popen, pull=lambda r: None,
                              save=lambda c, path, msg: self.saved.append(path.name))
        res = cx.ask("牛乳を買うをやることに足して", lambda t: None, where="cmd")
        return res, cx, seen

    def test_good_write_is_committed(self):
        def write(root):
            with (root / "Inbox.md").open("a", encoding="utf-8") as f:
                f.write("- [ ] 牛乳を買う 📅 2026-12-05\n")
        res, cx, seen = self.run_codex(write)
        self.assertFalse(res.is_error)
        self.assertEqual(self.saved, ["Inbox.md"])
        self.assertEqual(cx.wrote, ["Inbox.md"])
        self.assertEqual(seen["cwd"], str(self.root))
        self.assertIn(str(self.root), seen["cmd"])
        self.assertIn("AGENTS.md", seen["prompt"])
        self.assertIn("git のコマンドは使わない", seen["prompt"])

    def test_broken_task_is_undone_and_goes_to_claude(self):
        def write(root):
            with (root / "Inbox.md").open("a", encoding="utf-8") as f:
                f.write("- [] 牛乳を買う 📅 12/5\n")
            (root / "メモ.md").write_text("- [ ] こちらは正しい\n", encoding="utf-8")
        res, cx, _ = self.run_codex(write)
        self.assertTrue(res.is_error)
        self.assertEqual(self.saved, [])
        self.assertNotIn("牛乳", (self.root / "Inbox.md").read_text(encoding="utf-8"))
        self.assertFalse((self.root / "メモ.md").exists())  # いっしょに書いた分も戻す

    def test_bad_date_is_rejected(self):
        self.assertEqual(codex.bad_lines(["- [ ] 歯医者 📅 2026/12/05"]), ["- [ ] 歯医者 📅 2026/12/05"])
        self.assertEqual(codex.bad_lines(["- [x] 済んだ ✅ 2026-12-04", "ふつうの文", "- 10:00 会議"]), [])

    def test_files_dirty_before_are_left_alone(self):
        (self.root / "Inbox.md").write_text("# Inbox\n- [ ] 持ち主が書きかけ\n", encoding="utf-8")

        def write(root):
            (root / "2026").mkdir()
            (root / "2026" / "メモ.md").write_text("- 観察：散歩した → 気分がいい\n", encoding="utf-8")
        res, cx, _ = self.run_codex(write)
        self.assertFalse(res.is_error)
        self.assertEqual(self.saved, ["メモ.md"])
        self.assertIn("書きかけ", (self.root / "Inbox.md").read_text(encoding="utf-8"))

    def test_read_only_answer_commits_nothing(self):
        res, cx, _ = self.run_codex(lambda root: None, out="今日の予定はありません。")
        self.assertEqual((res.answer, self.saved), ("今日の予定はありません。", []))

    def test_prompt_handles_unclear_speech_and_new_projects(self):
        _, _, seen = self.run_codex(lambda root: None)
        self.assertIn("音の近い候補を2つまで示し", seen["prompt"])
        self.assertIn("新しいプロジェクトを作る依頼", seen["prompt"])
        self.assertIn("足りない情報だけを尋ね", seen["prompt"])

    def test_limit_is_noticed_and_writes_are_thrown_away(self):
        def write(root):
            (root / "途中.md").write_text("途中まで\n", encoding="utf-8")
        res, cx, _ = self.run_codex(write, out="", err="ERROR: You've hit your usage limit.", code=1)
        self.assertTrue(res.is_error)
        self.assertTrue(cx.limited)
        self.assertFalse((self.root / "途中.md").exists())

    def test_cmd_mode_can_be_turned_off(self):
        self.cfg["codex"]["cmd"] = False
        started = []
        res = codex.CodexBrain(self.cfg, popen=lambda *a, **k: started.append(a)).ask(
            "x", lambda t: None, where="cmd")
        self.assertTrue(res.is_error)
        self.assertEqual(started, [])


if __name__ == "__main__":
    unittest.main()
