"""共同操作モード（画面のログ）：伏せ字・探し方・候補・振り分け・声の指示"""

import datetime as dt
import json
import tempfile
import importlib.util
import unittest
from pathlib import Path

from ray import local, screenlog
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_codex import FakeCodex, make
from tests.test_ray import FakeBrain, FakeSpeaker, cfg as ray_cfg


class MaskTest(unittest.TestCase):
    def test_keys_and_secrets_are_masked(self):
        for raw in ["OPENAL_API_KEY=sk-proj-abcdEFGH1234567890xyzXYZ",  # 読み違いで名前が崩れても
                    "token: ghp_abcdefghijklmnopqrstuvwxyz0123",
                    "Authorization: Bearer abcdefghijklmnop1234567890",
                    "GEMINI=AIzaSyA1234567890abcdefghijklmnopqrstuv",
                    "パスワード：hunter2hunter2",
                    "password = correct-horse"]:
            out = screenlog.mask(raw)
            self.assertIn(screenlog.MASK, out, raw)
            for secret in ("abcdEFGH1234567890", "ghp_", "1234567890abcdef", "hunter2", "correct-horse", "abcdefghijklmnop1234"):
                self.assertNotIn(secret, out, raw)

    def test_personal_numbers_are_masked(self):
        out = screenlog.mask("カード 4111 1111 1111 1111 電話 090-1234-5678 メール taro@example.com")
        for s in ("4111", "090-1234", "taro@example.com"):
            self.assertNotIn(s, out)

    def test_ordinary_text_stays(self):
        text = "申込の締切は12月20日です。参加費 3,500円\n2026-12-13 10:30 TypeError at app.js:120"
        self.assertEqual(screenlog.mask(text), text)


class QueryTest(unittest.TestCase):
    def test_wants(self):
        for q in ["さっき見てたやつ何だっけ", "あのエラーの直し方は？", "さっきブラウザで開いてたページの値段", "画面に出てたエラーを教えて",
                  "今何の画面見てる?", "いま開いてるページは何？", "今の画面を説明して",
                  "最近の画面を見て気になったことは?", "この画面何？", "画面見て", "画面の内容を教えて", "この画面のエラーの直し方は？",
                  "画面を要約して", "今のページをまとめて", "ブラウザに何が映ってる？", "Chrome で開いてるページは？", "ターミナルに出てるエラーは？"]:
            self.assertTrue(screenlog.wants(q), q)
        for q in ["今日の天気は？", "さっきの話の続き", "画面を閉じて", "エラーの意味を教えて", "今日の予定は？", "今何時？",
                  "この画面を閉じて", "画面を消して", "画面をつけて", "画面を戻して", "画面を見せて", "最近の調子はどう？", "ブラウザでYouTubeを開いて", "Chromeを開いて"]:
            self.assertFalse(screenlog.wants(q), q)

    def test_now_question_takes_latest_windows(self):
        now = dt.datetime(2026, 12, 15, 21, 14)
        words, since, end = screenlog.query_of("今何の画面見てる?", now)
        self.assertEqual(words, [])
        self.assertEqual(end - since, screenlog.NOW_SEC)

    def test_chat_hint_marks_only_that_text(self):
        try:
            self.assertFalse(screenlog.wants("明日の天気は？"))
            screenlog.hint("このエラーどうすればいい")
            self.assertTrue(screenlog.wants("このエラーどうすればいい"))
            self.assertTrue(screenlog.is_now("このエラーどうすればいい"))
            self.assertFalse(screenlog.wants("明日の天気は？"))  # ほかの頼み（声など）には付けない
            self.assertIn("小さな窓のチャット", screenlog.context([], "", True))
            self.assertNotIn("小さな窓のチャット", screenlog.context([]))
        finally:
            screenlog._HINT.update(text="", until=0.0)

    def test_browser_request_from_window_is_not_a_screen_question(self):
        try:
            for q in ["ブラウザで寿司打を開いて", "寿司打をplayを押して実際にプレイして", "YouTubeを開いて"]:
                screenlog.hint(q)
                self.assertFalse(screenlog.wants(q), q)
            for q in ["このエラーをブラウザで調べて", "いま開いているのは何？", "要約して", "このボタンを押していい？"]:
                screenlog.hint(q)
                self.assertTrue(screenlog.wants(q), q)
        finally:
            screenlog._HINT.update(text="", until=0.0)

    def test_recent_screen_question_takes_latest_windows(self):
        words, _, _ = screenlog.query_of("最近の画面を見て気になったことは?", dt.datetime(2026, 12, 15, 22, 8))
        self.assertEqual(words, [])  # 「最近」「画面」で探すと何も当たらない：直近の窓をそのまま渡す

    def test_query_words_and_time(self):
        now = dt.datetime(2026, 12, 13, 15, 0)
        words, since, end = screenlog.query_of("さっき見てた TypeError の直し方", now)
        self.assertIn("TypeError", words)
        self.assertNotIn("さっき", words)
        self.assertAlmostEqual(end - since, 3600)
        _, since, end = screenlog.query_of("昨日見てたサイト", now)
        self.assertEqual(dt.datetime.fromtimestamp(since), dt.datetime(2026, 12, 12))
        _, since, end = screenlog.query_of("10分前に見てた画面", now)
        self.assertAlmostEqual(end - since, 900)
        words, _, _ = screenlog.query_of("あのエラーは何？", now)
        self.assertIn("エラー", words)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = screenlog.Store(Path(self.tmp.name) / "s.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_dedupe_purge_and_delete(self):
        self.assertTrue(self.store.add(100, "Chrome", "記事", "", "本文"))
        self.assertFalse(self.store.add(105, "Chrome", "記事", "", "本文"))  # 同じ窓の同じ文字
        self.assertTrue(self.store.add(200, "Terminal", "zsh", "", "ls"))
        self.assertEqual(self.store.purge(150), 1)
        self.assertEqual(len(self.store.rows(0, 1e12)), 1)
        self.assertEqual(self.store.delete_since(0), 1)
        self.assertEqual(self.store.rows(0, 1e12), [])

    def test_search_returns_lines_around_hit(self):
        lines = [f"行{i}" for i in range(40)]
        lines[20] = "TypeError: Cannot read properties of undefined"
        self.store.add(1000, "Terminal", "npm", "", "\n".join(lines))
        self.store.add(1001, "Chrome", "ニュース", "https://example.com/a", "関係ない記事")
        snips = screenlog.search(self.store, ["TypeError"], 0, 2000)
        self.assertEqual(len(snips), 1)
        self.assertIn("TypeError", snips[0]["text"])
        self.assertIn("行17", snips[0]["text"])
        self.assertNotIn("行5\n", snips[0]["text"])
        recent = screenlog.search(self.store, [], 0, 2000)
        self.assertEqual([s["app"] for s in recent], ["Chrome", "Terminal"])

    def test_error_word_finds_error_lines(self):
        self.store.add(1000, "Terminal", "pytest", "", "collected 3 items\nFAILED test_x.py - AssertionError")
        snips = screenlog.search(self.store, ["エラー"], 0, 2000)
        self.assertEqual(len(snips), 1)

    def test_context_has_rules(self):
        ctx = screenlog.context([{"ts": 0, "app": "Chrome", "title": "記事", "url": "https://example.com", "text": "本文"}])
        self.assertIn("本文", ctx)
        self.assertIn("3文以内", ctx)


class CandidateTest(unittest.TestCase):
    def test_finds_kinds(self):
        text = "申込の締切は12月20日までです\n参加費 3,500円\n来週の会議は木曜に決定しました\nTypeError: x is undefined\n  at a.js:1\nnpm i で直る"
        kinds = [k for k, _ in screenlog.find_candidates(text)]
        self.assertEqual(kinds, ["期限", "値段", "決めたこと", "エラー"])
        err = screenlog.find_candidates(text)[-1][1]
        self.assertIn("npm i で直る", err)

    def test_candidate_line_cannot_become_a_task(self):
        line = screenlog.candidate_line("期限", "- [ ] 提出 📅 2026-12-20", "Chrome", 0)
        self.assertTrue(screenlog.valid_line(line))
        self.assertNotIn("[ ]", line)
        self.assertNotIn("📅", line)

    def test_save_to_daily_note_and_errors(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            daily = root / "2026/12/13/デイリー.md"
            daily.parent.mkdir(parents=True)
            daily.write_text("# 12/13\n\n## メモ\n- 前から\n\n## 日記\n", encoding="utf-8")
            c = {"cmd_dir": d, "actions": {"push": False}}
            now = dt.datetime(2026, 12, 13, 15)
            ts = now.timestamp()
            self.assertEqual(screenlog.save_candidate(c, "期限", "締切は12月20日", "Chrome", ts, now=now), "2026/12/13/デイリー.md")
            text = daily.read_text(encoding="utf-8")
            self.assertLess(text.index("締切は12月20日"), text.index("## 日記"))
            rel = screenlog.save_candidate(c, "エラー", "TypeError: x", "Terminal", ts, now=now)
            self.assertEqual(rel, screenlog.ERROR_NOTE)
            note = (root / rel).read_text(encoding="utf-8")
            self.assertIn("- 2026-12-13 15:00 画面から（エラー・Terminal）：TypeError: x", note)
            # デイリーが無い日は Inbox
            later = dt.datetime(2026, 12, 14, 9)
            self.assertEqual(screenlog.save_candidate(c, "値段", "3,500円", "Chrome", later.timestamp(), now=later), "Inbox.md")


class Hub:
    def __init__(self):
        self.state = {}

    def set(self, **kw):
        self.state.update(kw)


class ScreenLogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.calls = []
        self.now = [1_000_000.0]
        c = {"screen": {"dir": self.tmp.name, "app": str(Path(self.tmp.name) / "RayScreen.app"), "max_sec": 30,
                        "exclude_apps": ["LINE"], "exclude_domains": ["mufg.jp"], "exclude_titles": [],
                        "extra_exclude_domains": ["corp.example.com"]}}
        self.hub = Hub()
        self.sl = screenlog.ScreenLog(c, self.hub, run=lambda *a, **k: self.calls.append(a[0]), clock=lambda: self.now[0])

    def tearDown(self):
        self.tmp.cleanup()

    def test_ingest_masks_and_removes_raw_text(self):
        inbox = Path(self.tmp.name) / "inbox.jsonl"
        inbox.write_text(json.dumps({"ts": 1, "app": "Terminal", "title": "zsh", "url": "",
                                     "text": "export TOKEN=sk-abcdefghijklmnopqrstuvwxyz"}) + "\n")
        self.assertEqual(self.sl.ingest(), 1)
        self.assertFalse(inbox.exists())
        self.assertFalse((Path(self.tmp.name) / "inbox.reading").exists())
        text = self.sl.store.rows(0, 10)[0][4]
        self.assertNotIn("abcdefghij", text)

    def test_control_file(self):
        d = self.sl.control()
        self.assertIn("LINE", d["exclude_apps"])
        self.assertEqual(d["exclude_domains"], ["mufg.jp", "corp.example.com"])
        self.assertIn("com.apple.Safari", d["other_browsers"])
        self.assertIn("com.google.Chrome", d["chrome_like"])
        self.sl.set_paused(True)
        saved = json.loads((Path(self.tmp.name) / "control.json").read_text())
        self.assertTrue(saved["paused"])
        self.assertEqual(self.hub.state["screen"]["state"], "paused")

    def test_stale_status_is_not_shown_as_recording(self):
        st = Path(self.tmp.name) / "status.json"
        st.write_text(json.dumps({"ts": self.now[0] - 5, "state": "rec"}))
        self.assertEqual(self.sl.status().state, "rec")
        self.assertEqual(self.sl.status().label(), "SCREEN // REC")
        st.write_text(json.dumps({"ts": self.now[0] - 600, "state": "rec"}))
        self.assertEqual(self.sl.status().state, "dead")

    def test_launch_uses_open_and_not_twice(self):
        exe = Path(self.tmp.name) / "RayScreen.app/Contents/MacOS/RayScreen"
        exe.parent.mkdir(parents=True)
        exe.write_text("")
        self.assertTrue(self.sl.launch())
        self.assertEqual(self.calls[-1][:2], ["open", "-g"])
        (Path(self.tmp.name) / "status.json").write_text(json.dumps({"ts": self.now[0], "state": "rec"}))
        self.calls.clear()
        self.sl.launch()
        self.assertEqual([c for c in self.calls if c[0] != "ps"], [])  # ps は、作り直す前の古いものがないかを見るだけ

    def add_row(self, app, title, text):
        self.sl.store.add(self.now[0] - 60, app, title, "", text)

    def test_now_question_reads_front_window_first(self):
        from unittest import mock
        self.add_row("Code", "app.py", "def main(): pass")
        self.add_row("Chrome", "ニュース", "今日のニュース")
        snap = {"app": "Chrome", "title": "ニュース", "elements": [{"n": 1, "role": "AXStaticText", "value": "いまの記事"}]}
        with mock.patch("ray.hands.look", return_value=snap) as look:
            got = self.sl.find("この画面何？", dt.datetime.fromtimestamp(self.now[0]))
        look.assert_called_once()
        self.assertTrue(got[0]["now"])
        self.assertIn("いまの記事", got[0]["text"])
        self.assertEqual([s["app"] for s in got].count("Chrome"), 1)  # ログの同じ窓は重ねない
        self.assertIn("その場で読んだ", screenlog.context(got))

    def test_now_question_falls_back_to_log(self):
        from unittest import mock
        self.add_row("Code", "app.py", "def main(): pass")
        with mock.patch("ray.hands.look", return_value={"error": "timeout"}):
            got = self.sl.find("今何の画面見てる?", dt.datetime.fromtimestamp(self.now[0]))
        self.assertEqual(got[0]["app"], "Code")
        self.assertFalse(got[0].get("now"))

    def test_paused_does_not_read_now(self):
        from unittest import mock
        self.sl.paused = True
        with mock.patch("ray.hands.look") as look:
            self.sl.find("この画面何？")
        look.assert_not_called()

    def test_past_question_does_not_read_now(self):
        from unittest import mock
        with mock.patch("ray.hands.look") as look:
            self.sl.find("さっき見てたやつ何だっけ")
        look.assert_not_called()


class RouteTest(unittest.TestCase):
    """画面のことを聞いたら、断片を付けて作業レーン（Codex → Claude）へ。外の段には渡さない"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        sl = screenlog.ScreenLog({"screen": {"dir": self.tmp.name}}, None, run=lambda *a, **k: None)
        sl.store.add(dt.datetime.now().timestamp() - 60, "Terminal", "npm", "", "TypeError: Cannot read properties of undefined")
        screenlog.CURRENT = sl

    def tearDown(self):
        screenlog.CURRENT = None
        self.tmp.cleanup()

    def test_screen_question_goes_to_cmd_codex_with_snippets(self):
        h, claude, cx, _ = make(cmd=True)
        res = h.ask("さっき見てた TypeError の直し方は？", lambda t: None)
        self.assertEqual(res.by, "codex_cmd")
        self.assertIn("TypeError: Cannot read", cx.calls[0]["data"])
        self.assertEqual(claude.calls, [])

    def test_codex_failure_goes_to_claude_with_snippets(self):
        h, claude, cx, _ = make(cmd=True, cx=FakeCodex(fail=True))
        res = h.ask("あのエラーは何？", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertIn("TypeError: Cannot read", json.dumps(claude.calls, ensure_ascii=False))

    def test_nothing_found_answers_without_asking_anyone(self):
        h, claude, cx, _ = make(cmd=True)
        res = h.ask("昨日見てたサイトの名前は？", lambda t: None)
        self.assertIn("見つかりませんでした", res.answer)
        self.assertEqual((cx.calls, claude.calls), ([], []))

    def test_no_screen_log_means_normal_routing(self):
        screenlog.CURRENT = None
        h, claude, cx, _ = make(cmd=True)
        h.ask("さっき見てた TypeError の直し方は？", lambda t: None)
        self.assertNotIn("data", json.dumps(cx.calls, ensure_ascii=False).replace('"data": ""', ""))


class VoiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.now = [0.0]
        self.sl = screenlog.ScreenLog({"screen": {"dir": self.tmp.name}}, None, run=lambda *a, **k: None)
        screenlog.CURRENT = self.sl
        self.b, self.s, self.hub = FakeBrain(["頭の答え"]), FakeSpeaker(), StateHub()
        self.a = Assistant(ray_cfg(), self.b, self.s, self.hub, log=lambda *a, **k: None, clock=lambda: self.now[0])

    def tearDown(self):
        screenlog.CURRENT = None
        self.tmp.cleanup()

    def test_pause_and_resume(self):
        self.a.handle_text("画面の記録を止めて")
        self.assertTrue(self.sl.paused)
        self.a.handle_text("画面の記録を再開して")
        self.assertFalse(self.sl.paused)
        self.assertEqual(self.b.calls, [])

    def test_delete_asks_first(self):
        import time
        self.sl.store.add(time.time() - 60, "Chrome", "a", "", "消す")
        said = self.a.handle_text("さっきの5分を消して")
        self.assertIn("よいですか", said)
        self.assertEqual(len(self.sl.store.rows(0, 1e12)), 1)
        self.a.handle_text("はい")
        self.assertEqual(self.sl.store.rows(0, 1e12), [])

    def test_delete_no_keeps(self):
        import time
        self.sl.store.add(time.time() - 60, "Chrome", "a", "", "残す")
        self.a.handle_text("今日の分を消して")
        self.a.handle_text("いいえ")
        self.assertEqual(len(self.sl.store.rows(0, 1e12)), 1)

    def test_candidates_shown_then_dropped(self):
        import time
        self.sl.store.add(time.time() - 60, "Chrome", "申込", "", "申込の締切は12月20日までです")
        said = self.a.handle_text("画面の候補は？")
        self.assertIn("1件", said)
        self.assertEqual(self.hub.state["scene"]["kind"], "table")
        self.a.handle_text("1番を消して")
        self.assertEqual(self.sl.store.cands(), [])
        self.assertEqual(self.b.calls, [])


if __name__ == "__main__":
    unittest.main()


# CI（Linux）には pynput を入れていない（キーの監視は Mac の机の Ray だけ）
HAS_PYNPUT = importlib.util.find_spec("pynput") is not None


@unittest.skipUnless(HAS_PYNPUT, "pynput が無い")
class ScreenHotkeyTest(unittest.TestCase):
    """止める・再開するキーは、2つ目の Listener（GlobalHotKeys）を立てず、話すキーの Listener で見る"""

    def test_hotkey_joins_main_listener(self):
        import threading
        from pynput import keyboard
        from ray import __main__ as main

        class FakeLog:
            paused = False

            def start(self):
                pass

            def stop(self):
                pass

            def toggle(self):
                self.paused = not self.paused
                return self.paused

        class FakeKeyboard:
            HotKey = keyboard.HotKey

            class GlobalHotKeys:
                def __init__(self, *a, **k):
                    raise AssertionError("2つ目の Listener を立てた")

        flipped = threading.Event()

        class Sfx:
            def play(self, name):
                flipped.set()

        class A:
            sfx = Sfx()

        fake = FakeLog()
        orig = screenlog.ScreenLog
        screenlog.ScreenLog = lambda cfg, hub: fake
        try:
            hotkeys = []
            sl = main.start_screenlog({"screen": {"hotkey": "<ctrl>+<alt>+s"}}, None, A(), keyboard_mod=FakeKeyboard,
                                      hotkeys=hotkeys)
        finally:
            screenlog.ScreenLog = orig
            screenlog.CURRENT = None
        self.assertIs(sl, fake)
        self.assertEqual(len(hotkeys), 1)
        for k in (keyboard.Key.ctrl, keyboard.Key.alt, keyboard.KeyCode.from_char("s")):
            hotkeys[0].press(k)
        self.assertTrue(flipped.wait(2))
        self.assertTrue(fake.paused)


class NowNoteTest(unittest.TestCase):
    """「今何の画面見てる？」：記録係のいまの様子を添える"""

    def tearDown(self):
        screenlog.CURRENT = None

    def note(self, state, reason="", app="", text="今何の画面見てる?"):
        class Fake:
            def status(self):
                return screenlog.Status(state, reason, app)
        screenlog.CURRENT = Fake()
        return screenlog.now_note(text)

    def test_excluded_browser_says_not_recorded(self):
        n = self.note("excluded", "browser")
        self.assertIn("記録していません", n)
        self.assertIn("プライベートか確かめられないブラウザ", n)

    def test_rec_says_newest_is_current(self):
        self.assertIn("いちばん新しい窓", self.note("rec", app="Code"))

    def test_only_for_now_questions(self):
        self.assertEqual(self.note("rec", text="さっき見てたやつ何だっけ"), "")
        screenlog.CURRENT = None
        self.assertEqual(screenlog.now_note("今何の画面見てる?"), "")

    def test_context_puts_note_first(self):
        ctx = screenlog.context([{"ts": 0, "app": "Code", "title": "t", "url": "", "text": "x"}], "いま前面は記録していません。")
        self.assertTrue(ctx.startswith("（いまの様子）"))
        self.assertNotIn("いまの様子", screenlog.context([]))
