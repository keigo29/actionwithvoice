"""Codex（コードの係・Claude が上限のときの受け皿）への振り分け"""

import io
from pathlib import Path
import unittest
from unittest import mock

from ray import brain, codex, local, waiting
from tests.test_local import FakeClaude, FakeOllama, cfg, gemini

LIMIT_MSG = "5-hour limit reached ∙ resets 3am"


class FakeCodex:
    def __init__(self, fail=False, limited=False):
        self.calls = []
        self.fail = fail or limited
        self.limit_next = limited
        self.limited = False

    def ask(self, text, on_text, history=None, where="self", data="", files=None, images=None):
        self.calls.append({"text": text, "history": history, "where": where, "data": data, "files": files,
                           "images": images})
        self.limited = self.limit_next
        if self.fail:
            return brain.Result(answer="", is_error=True, by="codex")
        on_text("コーデックスの答えです。")
        return brain.Result(answer="コーデックスの答えです。", spoken=["コーデックスの答えです。"], by="codex",
                            usage={"wall_ms": 1})

    def cancel(self):
        pass


class LimitedClaude(FakeClaude):
    """5時間の上限の返事（英語のまま）を返す Claude"""

    def ask(self, text, on_text, session_id=None, confirmed=False):
        self.calls.append({"text": text, "session_id": session_id, "confirmed": confirmed})
        on_text(LIMIT_MSG)
        return brain.Result(answer=LIMIT_MSG, is_error=True, spoken=[LIMIT_MSG], session_id="s")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(claude=None, cx=None, enabled=True, cmd=False):
    c = cfg()
    c["codex"]["enabled"] = enabled
    c["codex"]["cmd"] = cmd  # 前の動き（コードの話と Claude の上限のときだけ Codex）を確かめるときは False
    if cmd:  # 今の既定（ローカル LLM なし・体調の記録は無料枠に渡さない）で確かめる
        c["local"]["enabled"] = False
        c["free"]["health_outside"] = False
    claude = claude or FakeClaude()
    cx = cx or FakeCodex()
    clock = Clock()
    h = local.HybridBrain(c, claude, local.LocalBrain(c, urlopen=FakeOllama()), gemini(key=""), codex=cx, clock=clock)
    return h, claude, cx, clock


class RouteTest(unittest.TestCase):
    def test_code_goes_to_codex_first(self):
        h, claude, cx, _ = make()
        said = []
        for q in ["このパイソンのコードをレビューして", "関数のバグを直して", "ソースコードを編集してテストを足して"]:
            res = h.ask(q, said.append)
            self.assertEqual(res.by, "codex", q)
        self.assertEqual(claude.calls, [])
        self.assertEqual(len(cx.calls), 3)
        self.assertTrue(any(s.startswith(waiting.MARK) and s.endswith("見てみます。") for s in said), said)  # コードの頼み（どの AI かは言わない）

    def test_private_stays_with_claude(self):
        h, claude, cx, _ = make()
        for q in ["今月の家計を見せて", "家計を集計するコードを書いて", "仕事のクライアントのスクリプトを直して", "予定を追加して"]:
            res = h.ask(q, lambda t: None)
            self.assertEqual(res.by, "claude", q)
        self.assertEqual(cx.calls, [])

    def test_permission_work_goes_to_claude(self):
        # 送る・再起動などは Codex の囲いの中ではできない。Claude へ（断られたら Ray が確認待ちにする）（2026-12-08）
        h, claude, cx, _ = make()
        for q in ["関数のバグを直してプッシュして", "このコードを直したら再起動して"]:  # 手順を聞くだけの「ギット」は、ここに入れない
            self.assertEqual(h.ask(q, lambda t: None).by, "claude", q)
        self.assertEqual(cx.calls, [])

    def test_codex_blocked_answer_goes_to_claude(self):
        h, claude, cx, _ = make()
        cx.ask = lambda text, on_text, history=None, **kw: brain.Result(
            answer="許可がなくて実行できませんでした。", spoken=["許可がなくて実行できませんでした。"], by="codex")
        self.assertEqual(h.ask("関数のバグを直して", lambda t: None).by, "claude")

    def test_codex_failure_falls_back_to_claude(self):
        h, claude, cx, _ = make(cx=FakeCodex(fail=True))
        res = h.ask("このコードのバグを探して", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(len(claude.calls), 1)

    def test_off_by_default(self):
        h, claude, cx, _ = make(enabled=False)
        self.assertEqual(h.ask("関数のバグを直して", lambda t: None).by, "claude")
        self.assertEqual(cx.calls, [])

    def test_reply_to_codex_continues_with_codex(self):
        h, claude, cx, _ = make()
        cx.ask = lambda text, on_text, history=None, **kw: (cx.calls.append(text) or brain.Result(
            answer="テストも足しましょうか？", spoken=["テストも足しましょうか？"], by="codex"))
        first = h.ask("関数のバグを直して", lambda t: None)
        self.assertEqual(h.ask("はい", lambda t: None, session_id=first.session_id).by, "codex")
        self.assertEqual(claude.calls, [])

    def test_codex_does_not_get_claude_answers(self):
        h, claude, cx, _ = make()
        first = h.ask("今月の家計を見せて", lambda t: None)  # Claude（お金の話）
        h.ask("関数のバグを直して", lambda t: None, session_id=first.session_id)
        self.assertEqual(cx.calls[0]["history"], [])


class LimitTest(unittest.TestCase):
    def test_limit_switches_to_codex(self):
        h, claude, cx, clock = make(claude=LimitedClaude())
        said = []
        res = h.ask("ギットのブランチを作りたい。手順を見せて", said.append)  # Claude 行きの作業の話
        self.assertEqual(res.by, "codex")
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(said[-1], "コーデックスの答えです。")
        # しばらくは Claude を起こさずに Codex へ
        clock.t += 60
        self.assertEqual(h.ask("ファイルの一覧を見せて", lambda t: None, session_id=res.session_id).by, "codex")
        self.assertEqual(len(claude.calls), 1)
        # 休みが明けたら Claude に戻る
        clock.t += 31 * 60
        h.ask("ファイルの一覧を見せて", lambda t: None)
        self.assertEqual(len(claude.calls), 2)

    def test_limit_private_is_not_sent_to_codex(self):
        h, claude, cx, _ = make(claude=LimitedClaude())
        said = []
        res = h.ask("今月の家計を見せて", said.append)
        self.assertEqual(cx.calls, [])
        self.assertEqual(res.answer, local.CLAUDE_LIMIT)
        self.assertIn(local.CLAUDE_LIMIT, said)

    def test_is_limit(self):
        for msg in [LIMIT_MSG, "You've hit your limit · resets 3pm", "Claude AI usage limit reached|1700000000"]:
            self.assertTrue(codex.is_limit(brain.Result(answer=msg, is_error=True)), msg)
        self.assertFalse(codex.is_limit(brain.Result(answer="上限の話をしましょう。", is_error=False)))


class FakeProc:
    def __init__(self, out="", err="", code=0):
        self.out, self.err, self.returncode = out, err, code
        self.stdin_text = None

    def communicate(self, text):
        self.stdin_text = text
        return self.out, self.err

    def poll(self):
        return 0

    def kill(self):
        pass


class CodexBrainTest(unittest.TestCase):
    def run_with(self, proc):
        c = cfg()
        seen = {}

        def popen(cmd, **kw):
            seen["cmd"], seen["kw"] = cmd, kw
            return proc
        said = []
        res = codex.CodexBrain(c, popen=popen).ask("関数を直して", said.append, history=[("前の質問", "前の答え")])
        return res, said, seen

    def test_answer_from_stdout_with_voice_rules(self):
        proc = FakeProc(out="関数を直しました。\n", err="model: x\ntokens used\n2,795\n")
        res, said, seen = self.run_with(proc)
        self.assertEqual((res.answer, res.by, res.is_error), ("関数を直しました。", "codex", False))
        self.assertEqual(said, ["関数を直しました。"])
        self.assertEqual(res.usage["tokens"], 2795)
        self.assertEqual(seen["cmd"][:2], ["codex", "exec"])
        self.assertIn("--ignore-user-config", seen["cmd"])
        self.assertEqual(seen["cmd"][-1], "-")
        self.assertIn("3文まで", proc.stdin_text)
        self.assertIn("日本語だけ", proc.stdin_text)
        self.assertIn("前の答え", proc.stdin_text)
        self.assertNotIn("ANTHROPIC_API_KEY", seen["kw"]["env"])

    def test_never_runs_in_cmd(self):
        c = cfg()
        c["self_improve"] = {"enabled": False}
        started = []
        res = codex.CodexBrain(c, popen=lambda *a, **k: started.append(a)).ask("関数を直して", lambda t: None)
        self.assertTrue(res.is_error)
        self.assertEqual(started, [])
        c["codex"]["enabled"] = True
        self.assertFalse(local.HybridBrain(c, FakeClaude(), local.LocalBrain(c, urlopen=FakeOllama()), gemini(key="")).use_codex)

    def test_error(self):
        res, said, _ = self.run_with(FakeProc(out="", err="ERROR: stream disconnected", code=1))
        self.assertTrue(res.is_error)
        self.assertEqual(said, [])


class LogTest(unittest.TestCase):
    def test_route_logged_as_codex(self):
        import tempfile
        from ray.app import Assistant
        from ray.ui import StateHub
        from tests.test_ray import FakeSpeaker
        h, claude, cx, _ = make()
        logged = []
        with tempfile.TemporaryDirectory() as d:
            h.cfg["cmd_dir"] = d
            a = Assistant(h.cfg, h, FakeSpeaker(), StateHub(), log=lambda c, q, ans, **kw: logged.append(kw["extra"]))
            a.handle_text("このコードをレビューして")
        self.assertEqual(logged[0]["brain"], "codex")
        self.assertEqual(logged[0]["usage"]["why"], "code")


if __name__ == "__main__":
    unittest.main()


class ScreenTest(unittest.TestCase):
    def test_stream_keeps_scene_line_whole(self):
        got = []
        out = local._Sentences(got.append)
        text = '@画面 steps {"title": "理由。", "steps": ["一つ目。", "二つ目"]}\n理由は2つです。まず一つ目です。'
        for i in range(0, len(text), 7):  # 細かく分かれて届いても、指示の行の中の「。」で切らない
            self.assertEqual(out.feed(text[i:i + 7]), "go")
        out.finish()
        self.assertEqual(got[0], '@画面 steps {"title": "理由。", "steps": ["一つ目。", "二つ目"]}\n理由は2つです。')
        self.assertEqual(got[1], "まず一つ目です。")
        self.assertEqual(out.answer, "理由は2つです。 まず一つ目です。")  # 覚えておく答えに指示は入れない
        from ray import scenes
        self.assertEqual(scenes.parse(got[0])[0].kind, "steps")

    def test_scene_without_speech_is_still_shown(self):
        got = []
        out = local._Sentences(got.append)
        out.feed('@画面 table {"title": "比較"}')
        # 話す文が無くても、題から一言つけて答えたことにする（Groq は表だけ書くことが多い。回すと Codex まで行った）
        self.assertEqual(out.finish(), "go")
        self.assertEqual(got, ['@画面 table {"title": "比較"}\n比較を画面に出しました。'])
        self.assertEqual(out.answer, "比較を画面に出しました。")

    def test_calc_without_speech_says_result(self):
        self.assertEqual(local.scene_line('@画面 calc {"expr":"12×37","result":"444"}'), "答えは444です。")

    def test_broken_table_json_is_repaired(self):
        from ray import scenes
        # Groq が } を書き忘れて ] を1つ多く書いた
        sc = scenes.parse('@画面 table {"title":"栄養","columns":["名前","量"],"rows":[["ビタミンC","89mg"]]]\n表です。')
        self.assertEqual((sc[0].kind, sc[0].params["rows"], sc[0].speech), ("table", [["ビタミンC", "89mg"]], "表です。"))
        self.assertEqual(scenes.loads_loose('{"a": 1}}'), {"a": 1})
        self.assertEqual(scenes.loads_loose("こわれた"), {})

    def test_handoff_still_works(self):
        out = local._Sentences(lambda t: None)
        self.assertEqual(out.feed("@クロード"), "handoff")

    def test_source_of_web_is_not_code(self):
        for q in ["いくつかのウェブサイトをソースに教えて", "映画のレビューを教えて", "テストの勉強法は？", "エラーって英語で何？"]:
            self.assertFalse(local.is_code(q), q)
        for q in ["このコードを直して", "関数のバグを探して", "パイソンで書いて", "単体テストを足して"]:
            self.assertTrue(local.is_code(q), q)

    def test_prompts_ask_for_screens(self):
        self.assertIn("@画面", brain.SCREEN_LITE)
        proc = FakeProc(out="はい。")
        codex.CodexBrain(cfg(), popen=lambda cmd, **kw: proc).ask("関数を直して", lambda t: None)
        self.assertIn(brain.SCREEN_PROMPT, proc.stdin_text)  # Claude と同じ画面の決まり（2026-12-15）

    def test_every_ai_gets_the_same_screen_rules(self):
        # 渡さない決まりが多すぎた：Claude・Codex・OpenCode・Aider に同じ画面の決まりを渡す（2026-12-15）
        from ray import aider, opencode
        self.assertIn(brain.SCREEN_KINDS, aider.AIDER_SCREEN)
        self.assertIn("menu", brain.SCREEN_KINDS)
        self.assertIn("その日の筋トレ", brain.SCREEN_PROMPT)
        self.assertIn("SCREEN_PROMPT", Path(opencode.__file__).read_text(encoding="utf-8"))

    def test_cmd_prompt_has_data_screens_and_reads_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            c = cfg()
            c["cmd_dir"] = d
            proc = FakeProc(out="はい。")
            codex.CodexBrain(c, popen=lambda cmd, **kw: proc, run=lambda *a, **kw: mock.Mock(stdout="", returncode=0),
                             pull=lambda *a, **kw: None, save=lambda *a, **kw: None).ask(
                "引っ越しの計画を教えて", lambda t: None, where="cmd")
            self.assertIn(brain.SCREEN_PROMPT, proc.stdin_text)
            self.assertIn("引越し", proc.stdin_text)  # 表記ゆれでも探す

    def test_cmd_can_edit_ray_itself(self):
        # Cmd で動く Codex にも、Ray 自身のフォルダへの書き込みを許す（2026-12-06：自分を直す頼みを断っていた）
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            c = cfg()
            c["cmd_dir"] = d
            c["ui"] = {**c["ui"], "chat_dir": ""}  # チャットの画面のフォルダは、下の test_chat_code_is_writable で見る
            me = str(brain.self_dir(c))
            cmd = codex.build_command(c, "cmd")
            self.assertEqual(cmd[cmd.index("--add-dir") + 1], me)
            self.assertNotIn("--add-dir", codex.build_command(c, "cmd", read_only=True))  # 読むだけの質問は書かない
            self.assertNotIn("--add-dir", codex.build_command(c, "self"))  # もともと Ray のフォルダで動く
            c["self_improve"] = {"enabled": False}
            self.assertNotIn("--add-dir", codex.build_command(c, "cmd"))  # 自己改善を切ったら許さない
            proc = FakeProc(out="はい。")
            c["self_improve"] = {"enabled": True, "dir": ""}
            codex.CodexBrain(c, popen=lambda cmd, **kw: proc, run=lambda *a, **kw: mock.Mock(stdout="", returncode=0),
                             pull=lambda *a, **kw: None, save=lambda *a, **kw: None).ask(
                "チャットの続きの機能を消して", lambda t: None, where="cmd")
            self.assertIn(me, proc.stdin_text)
            self.assertIn("config.toml", proc.stdin_text)

    def test_chat_code_is_writable(self):
        # チャットの画面（RayChat）も Ray 自身の一部として直せる。git は -C の形で許す（2026-12-06）
        import tempfile
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as chat:
            c = cfg()
            c["cmd_dir"] = d
            c["ui"] = {**c["ui"], "chat_dir": chat}
            here = str(Path(chat).resolve())
            for where in ("cmd", "self"):
                cmd = codex.build_command(c, where)
                self.assertIn(here, [cmd[i + 1] for i, x in enumerate(cmd) if x == "--add-dir"])
                self.assertNotIn(here, codex.build_command(c, where, read_only=True))
            claude = brain.build_command(c)
            self.assertIn(here, [claude[i + 1] for i, x in enumerate(claude) if x == "--add-dir"])
            self.assertIn(f"Bash(git -C {here} commit:*)", claude)
            self.assertIn(f"Bash(git -C {brain.self_dir(c)} commit:*)", claude)
            self.assertFalse(any(x.startswith("Bash(git -C") and " push" in x for x in claude))  # push は確認してから
            self.assertIn(here, claude[claude.index("--append-system-prompt") + 1])
            proc = FakeProc(out="はい。")
            codex.CodexBrain(c, popen=lambda cmd, **kw: proc, run=lambda *a, **kw: mock.Mock(stdout="", returncode=0),
                             pull=lambda *a, **kw: None, save=lambda *a, **kw: None).ask(
                "チャットのタブの色を変えて", lambda t: None, where="cmd")
            self.assertIn(here, proc.stdin_text)
            c["self_improve"] = {"enabled": False}  # 自己改善を切ったら、チャットの画面も直さない
            self.assertNotIn(here, brain.build_command(c))
            self.assertNotIn(here, codex.build_command(c, "cmd"))
            c["self_improve"] = {"enabled": True, "dir": ""}
            c["ui"]["chat_dir"] = d + "/無いフォルダ"
            self.assertFalse(any("無いフォルダ" in x for x in brain.build_command(c)))  # 無いフォルダは渡さない

    def test_extra_dirs_are_writable_with_confirm(self):
        # [files] dirs のフォルダ（デスクトップ・ダウンロードなど）にも書ける。消す・動かすは先に確認（2026-12-06）
        import tempfile
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as desk:
            c = cfg()
            c["cmd_dir"] = d
            c["files"] = {"dirs": [desk, d + "/無いフォルダ"]}
            cmd = codex.build_command(c, "cmd")
            dirs = [cmd[i + 1] for i, x in enumerate(cmd) if x == "--add-dir"]
            self.assertIn(str(Path(desk).resolve()), dirs)
            self.assertFalse(any("無いフォルダ" in x for x in dirs))  # 無いフォルダは渡さない
            self.assertNotIn(str(Path(desk).resolve()), codex.build_command(c, "cmd", read_only=True))
            claude = brain.build_command(c)
            self.assertIn(str(Path(desk).resolve()), claude)
            self.assertIn("確認です", claude[claude.index("--append-system-prompt") + 1])
            proc = FakeProc(out="はい。")
            codex.CodexBrain(c, popen=lambda cmd, **kw: proc, run=lambda *a, **kw: mock.Mock(stdout="", returncode=0),
                             pull=lambda *a, **kw: None, save=lambda *a, **kw: None).ask(
                "ダウンロードの古いファイルを消して", lambda t: None, where="cmd")
            self.assertIn(str(Path(desk).resolve()), proc.stdin_text)
            self.assertIn("確認です", proc.stdin_text)

    def test_no_extra_dirs_by_default(self):
        self.assertEqual(brain.extra_dirs(cfg()), [])


class ShortSceneTest(unittest.TestCase):
    def test_at_kind_without_gamen_is_a_scene(self):
        got = []
        out = local._Sentences(got.append)
        text = '@diagram {"title": "流れ", "code": "flowchart LR\\nA --> B"}\n大量の文章を学びます。'
        for i in range(0, len(text), 3):
            self.assertEqual(out.feed(text[i:i + 3]), "go")
        out.finish()
        self.assertTrue(got[0].startswith("@画面 diagram {"))
        self.assertEqual(out.answer, "大量の文章を学びます。")

    def test_handoff_still_detected_in_pieces(self):
        out = local._Sentences(lambda t: None)
        self.assertEqual(out.feed("@ク"), "go")
        self.assertEqual(out.feed("ロード"), "handoff")


class QuestionFastPathTest(unittest.TestCase):
    """読むだけの質問は、Ray が先にファイル・予定を読んで渡し、Codex の探す往復と git pull を省く（12秒 → 5〜7秒）"""

    def test_question_prompt_has_files_and_is_read_only(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            c = cfg()
            c["cmd_dir"] = d
            proc = FakeProc(out="はい。")
            pulled = []
            b = codex.CodexBrain(c, popen=lambda cmd, **kw: (pulled.append(cmd) or proc),
                                 run=lambda *a, **kw: mock.Mock(stdout="", returncode=0),
                                 pull=lambda *a, **kw: pulled.append("pull"), save=lambda *a, **kw: None)
            b.ask("引っ越しの計画は？", lambda t: None, where="cmd", files={"Projects/引越し貯金.md": "2027年8月に引っ越す"})
            self.assertIn("2027年8月に引っ越す", proc.stdin_text)
            self.assertIn(codex.CODEX_CMD_ASK_PROMPT, proc.stdin_text)
            self.assertNotIn("pull", pulled)
            self.assertIn("read-only", pulled[0])

    def test_gathered_schedule_and_todos(self):
        from ray import local
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Inbox.md").write_text(f"- [ ] 牛乳を買う 📅 {local.visuals.today().isoformat()}\n", encoding="utf-8")
            c = cfg()
            c["cmd_dir"] = d
            g = local.gathered(c, "今週の予定とやることは？")
            self.assertEqual(len(g), 2)
            self.assertTrue(all("牛乳を買う" in v for v in g.values()))
            self.assertEqual(local.gathered(c, "フランスの首都は？"), {})


class LooseDirectiveTest(unittest.TestCase):
    def test_claude_mark_with_kind_is_a_scene_and_not_spoken(self):
        # Codex が「@クロード workout {…}。話す文」と書いた。画面の指示に直し、読み上げには混ぜない
        from ray import scenes
        t = '@画面 chart {"title":"a"}\n@クロード workout {"days":90}。直近四週は増えています。'
        self.assertEqual([(s.kind, s.speech) for s in scenes.parse(t)], [("chart", ""), ("workout", "直近四週は増えています。")])
        self.assertEqual(scenes.strip_directives(t), "直近四週は増えています。")
        self.assertEqual(scenes.normalize("@クロード"), "@クロード")  # ただの回す合図はそのまま


class PickChatGPTTest(unittest.TestCase):
    """RayChat の「答える」で ChatGPT を選んだとき（2026-12-12）"""

    def setUp(self):
        local.STYLE.chat = True

    def tearDown(self):
        local.STYLE.chat = False

    def test_pick_chatgpt_goes_to_codex_first(self):
        h, claude, cx, _ = make(cmd=True)
        h.pick = "chatgpt"
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual(res.by, "codex_cmd")
        self.assertEqual(claude.calls, [])
        self.assertEqual(h.pick_note, "")

    def test_pick_chatgpt_falls_back_when_codex_fails(self):
        h, claude, cx, _ = make(cmd=True, cx=FakeCodex(fail=True))
        h.pick = "chatgpt"
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertNotEqual(res.by, "codex")
        self.assertIn("いつもの振り分け", h.pick_note)

    def test_pick_chatgpt_not_ready_without_codex(self):
        h, claude, cx, _ = make(enabled=False)
        ready = {c["id"]: c["ready"] for c in h.choices()}
        self.assertFalse(ready["chatgpt"])
        h.pick = "chatgpt"
        h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual(cx.calls if hasattr(cx, "calls") else [], [])
        self.assertIn("使えなかった", h.pick_note)
