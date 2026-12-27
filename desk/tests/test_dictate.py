"""声で書く（dictate.py）：言いよどみ・仕上げの確かめ・入れる先・キーのつなぎ"""

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from ray import config, dictate
from ray.dictate import Dictator, Typist, faithful, is_edit, tidy
from ray.freetier import FreeTierBrain
from ray.ui import StateHub

VOICE = b"\x10\x00" * 16000


class TextTest(unittest.TestCase):
    def test_tidy(self):
        self.assertEqual(tidy("えーと、明日の3時に、あのー、会議があります。改行。よろしく。"), "明日の3時に、会議があります。\nよろしく。")
        self.assertEqual(tidy("あの人に会った"), "あの人に会った")  # 言いよどみでない「あの」は残す
        self.assertEqual(tidy("改行を直した"), "改行を直した")
        self.assertEqual(tidy("クロードコードで直した", {"クロードコード": "Claude Code"}), "Claude Codeで直した")

    def test_edit_words(self):
        for t in ["もっと丁寧にして", "英語に訳して", "これを短くして", "箇条書きにして。"]:
            self.assertTrue(is_edit(t), t)
        for t in ["この資料を明日までに直して田中さんに送っておいて", "明日は雨らしい", "英語の勉強をした"]:
            self.assertFalse(is_edit(t), t)

    def test_faithful(self):
        self.assertTrue(faithful("明日の3時に会議があります", "明日の3時に、会議があります。"))
        self.assertTrue(faithful("水曜、いや木曜の10時に会いましょう", "木曜の10時に会いましょう。"))
        self.assertFalse(faithful("明日の3時に会議があります", "明日の4時に会議があります。"))
        self.assertFalse(faithful("会議の時間を教えてください", "会議は3時からです。"))  # 質問に答えてしまった
        self.assertFalse(faithful("今日はよろしくお願いします", ""))


class FakeTypist:
    def __init__(self, front=None, paste=None, selection=""):
        self.front, self.res, self.sel, self.calls = front or {"ok": True, "pid": 7}, paste or {"ok": True}, selection, []

    def ask(self, op, timeout=2.5, **more):
        self.calls.append((op, more))
        return {"front": self.front, "paste": self.res, "selection": {"ok": True, "text": self.sel}}[op]


class DictatorTest(unittest.TestCase):
    def run_it(self, heard, answer=None, typist=None, tiers=None):
        cfg = config.load("/nonexistent.toml")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg["dictate"].update(file=str(Path(tmp.name) / "d.json"), **getattr(self, "opts", {}))  # 本物の ~/.ray に書かない
        cfg["free"] = {"enabled": True, "tiers": tiers if tiers is not None else [
            {"name": "learns", "url": "http://learns", "model": "a", "api_key": "k"},
            {"name": "safe", "url": "http://safe", "model": "b", "api_key": "k", "no_training": True}]}
        self.urls, self.states, self.copied = [], [], []
        self.t = typist or FakeTypist()

        def urlopen(req, timeout=0):
            self.urls.append(req.full_url)
            if answer is None:
                raise OSError("down")
            return io.BytesIO(json.dumps({"choices": [{"message": {"content": answer}, "finish_reason": "stop"}]}).encode())
        hub = StateHub()
        plain = hub.set
        hub.set = lambda **k: (self.states.append(k.get("dictate")), plain(**k))
        d = Dictator(cfg, hub, free=FreeTierBrain(cfg, env={}), transcribe=lambda w, c: heard, typist=self.t,
                     copy_fn=lambda s: self.copied.append(s) or True, urlopen=urlopen)
        self.d = d
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out):
            d.begin()
            self.assertTrue(d.active.is_set())
            d.finish(VOICE).join(5)
        self.assertFalse(d.active.is_set())
        return next((m["text"] for op, m in self.t.calls if op == "paste"), None)

    def test_polishes_only_with_no_training_tier(self):
        self.assertEqual(self.run_it("えっと明日の3時に会議がありますのでよろしく", "明日の3時に会議がありますので、よろしく。"), "明日の3時に会議がありますので、よろしく。")
        self.assertEqual(self.urls, ["http://safe"])
        self.assertEqual(self.states[-1]["state"], "done")

    def test_no_safe_tier_sends_nothing(self):
        self.assertEqual(self.run_it("明日の3時に会議がありますのでよろしく", "x", tiers=[{"name": "learns", "url": "http://learns", "model": "a", "api_key": "k"}]),
                         "明日の3時に会議がありますのでよろしく")
        self.assertEqual(self.urls, [])

    def test_bad_polish_or_error_keeps_own_words(self):
        said = "明日の3時に会議がありますのでよろしく"
        self.assertEqual(self.run_it(said, "明日の5時に会議がありますのでよろしく"), said)
        self.assertEqual(self.run_it(said, None), said)

    def test_falls_back_to_clipboard(self):
        self.run_it("短い文です", typist=FakeTypist(paste={"error": "changed"}))
        self.assertEqual(self.copied, ["短い文です"])
        self.assertEqual(self.states[-1]["state"], "copied")
        self.run_it("短い文です", typist=FakeTypist(front={"error": "timeout"}))
        self.assertEqual(self.copied, ["短い文です"])

    def test_edits_the_selection(self):
        self.assertEqual(self.run_it("もっと丁寧にして", "ご確認ください。", FakeTypist(selection="見といて")), "ご確認ください。")
        self.assertEqual(self.run_it("もっと丁寧にして", "x", FakeTypist(selection="")), "もっと丁寧にして")  # 選んでいなければ、そのまま書く
        self.assertIsNone(self.run_it("もっと丁寧にして", None, FakeTypist(selection="見といて")))  # 書き直せないときは、元の文に触らない
        self.assertEqual(self.states[-1]["state"], "error")

    def test_unreadable_selection_is_not_overwritten(self):
        for err in ({"error": "excluded", "selected": True}, {"error": "timeout"}):
            t = FakeTypist()
            t.ask = lambda op, timeout=2.5, _a=t.ask, _e=err, **m: _e if op == "selection" else _a(op, **m)
            self.assertIsNone(self.run_it("もっと丁寧にして", "x", t))
            self.assertEqual(self.states[-1]["state"], "error")

    def test_words_are_not_in_log_or_state(self):
        self.run_it("ひみつの話です", typist=FakeTypist(paste={"error": "secure"}))
        self.assertNotIn("ひみつ", self.out.getvalue() + json.dumps(self.states, ensure_ascii=False))


class MoreTest(DictatorTest):
    """VoiceOS に並べるために足した分（2026-12-26）"""

    def test_styles(self):
        said = "えっとあの明日の会議なんですけど10時からでお願いしたいんですよね"
        self.opts = {"style": "raw"}
        self.run_it(said, "x")
        self.assertEqual(self.urls, [])  # そのまま：どこにも送らない
        self.opts = {"style": "strong"}
        self.assertEqual(self.run_it(said, "明日の会議は、10時からでお願いします。"), "明日の会議は、10時からでお願いします。")
        self.assertIn("10時", self.run_it(said, "明日の会議は、11時からでお願いします。"))  # 時刻が変わったら使わない
        self.assertFalse(dictate.kept("明日の会議には行けません", "明日の会議に行けます。"))
        self.assertFalse(dictate.kept("明日よろしく", "明日よろしくお願いします。なお資料は後ほどお送りしますのでご確認ください。"))

    def test_tone_follows_the_app(self):
        self.opts = {"style": "strong"}
        for bundle, kind in (("com.apple.mail", "mail"), ("com.tinyspeck.slackmacgap", "chat"), ("com.googlecode.iterm2", "code"), ("com.apple.Notes", "note"), ("com.google.Chrome", "")):
            self.assertEqual(dictate.kind_of(bundle), kind)
            self.run_it("明日の3時に会議がありますのでよろしく", "明日の3時に会議があります。")
            sent = []
            self.d.chat = lambda p, n: sent.append(p) or ""
            self.d.polish("明日の3時に会議がありますのでよろしく", kind)
            self.assertIn(dictate.TONES[kind], sent[0])
            self.assertNotIn(bundle, sent[0])

    def test_dictionary_by_voice(self):
        self.run_it("短い", None)
        self.assertIn("Claude Code", self.d.command("「クロードコード」は「Claude Code」と書いてと覚えて"))
        self.assertEqual(tidy("クロードコードで直した", self.d.words()), "Claude Codeで直した")
        self.assertIn("2個", self.d.command("クリップボードの言葉を辞書に入れて", clip=lambda: "せとこうじ=瀬戸弘司\nれいあいらんど → RayIsland\nあ=い\nただの文"))
        self.assertIn("3個", self.d.command("辞書を見せて"))
        self.assertIn("消しました", self.d.command("辞書からRayIslandを消して"))
        again = Dictator(self.d.cfg, StateHub(), typist=self.t)  # 起動し直しても残る
        self.assertEqual(set(again.words()), {"クロードコード", "せとこうじ"})
        for t in ("明日の天気は", "この単語の意味を教えて", "辞書を買いたい", "これを丁寧に書いて"):
            self.assertIsNone(self.d.command(t), t)

    def test_recent_undo_and_again(self):
        self.t = FakeTypist()
        self.t.ask = lambda op, timeout=2.5, _a=self.t.ask, **m: (self.t.calls.append((op, m)) or {"ok": True}) if op == "undo" else _a(op, **m)
        self.run_it("短い文です", typist=self.t)
        self.assertEqual([x["text"] for x in self.d.switch({"recent": True})["items"]], ["短い文です"])
        self.assertTrue(self.d.switch({"again": 0})["ok"])
        self.assertEqual([m["text"] for op, m in self.t.calls if op == "paste"], ["短い文です"] * 2)
        self.assertTrue(self.d.undo())
        self.assertFalse(self.d.undo())  # 2回続けては取り消さない
        self.assertNotIn("短い文です", self.d.file.read_text())  # ファイルには残さない

    def test_secure_field_is_not_kept(self):
        self.run_it("ひみつの言葉", typist=FakeTypist(paste={"error": "secure"}))
        self.assertEqual(list(self.d.recent), [])

    def test_failed_voice_can_be_retried(self):
        self.run_it("", None)
        self.assertEqual(self.states[-1]["state"], "error")
        self.d.failed = VOICE * 2
        self.d.transcribe = lambda w, c: "聞き取れた"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertTrue(self.d.retry())
            for _ in range(200):
                if any(op == "paste" for op, _m in self.t.calls):
                    break
                time.sleep(0.01)
        self.assertEqual([m["text"] for op, m in self.t.calls if op == "paste"], ["聞き取れた"])

    def test_stats_count_only(self):
        self.run_it("明日の3時に会議がありますのでよろしく", None)
        s = self.d.stats()
        self.assertEqual(s["today"]["chars"], 19)
        self.assertIn("19字", self.d.command("声で今日はどれくらい書いた？"))

    def test_language(self):
        self.run_it("短い", None)
        self.assertEqual(self.d._stt_cfg()["stt"]["language"], "ja")
        self.d.command("書き取りの言葉を自動にして")
        self.assertIsNone(self.d._stt_cfg()["stt"]["language"])
        self.d.command("書き取りの言葉を英語にして")
        self.assertEqual((self.d._stt_cfg()["stt"]["language"], self.d._stt_cfg()["stt"]["prompt"]), ("en", ""))


class TypistTest(unittest.TestCase):
    def test_round_trip_leaves_no_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            t, seen = Typist({"screen": {"dir": tmp}}), {}

            def screen():
                for _ in range(200):
                    try:
                        seen.update(json.loads((Path(tmp) / dictate.REQ).read_text()))
                        break
                    except (OSError, ValueError):
                        time.sleep(0.01)
                seen["mode"] = (Path(tmp) / dictate.REQ).stat().st_mode & 0o777
                (Path(tmp) / dictate.RES).write_text(json.dumps({"id": seen["id"], "ok": True}))
            th = threading.Thread(target=screen)
            th.start()
            self.assertTrue(t.ask("paste", text="あ", pid=1)["ok"])
            th.join()
            self.assertEqual((seen["text"], seen["mode"]), ("あ", 0o600))
            self.assertEqual(t.ask("paste", timeout=0.1, text="あ")["error"], "timeout")
            self.assertEqual(list(Path(tmp).iterdir()), [])


class KeyTest(unittest.TestCase):
    def make(self):
        from ray.__main__ import PushToTalk
        ev = []

        class A:
            hub = StateHub()
            def interrupt(self, sound=True): ev.append("interrupt")
            def submit_audio(self, f): ev.append("ask")

        class R:
            def start(self): ev.append("start")
            def stop(self): ev.append("stop"); return b"xx"

        class D:
            def begin(self): ev.append("begin")
            def cancel(self): ev.append("cancel")
            def finish(self, f): ev.append("finish")
            def show(self, state, note=""): pass
        p = PushToTalk(A(), R())
        p.dictate = D()
        p.cue_sec = 0  # 合図をすぐ出す（待つところは下の test_short_tap で見る）
        return p, ev

    def wait(self, ev, want):
        end = time.monotonic() + 3
        while ev != want and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(ev, want)

    def test_hold_writes_without_asking_ray(self):
        p, ev = self.make()
        p.write_press(); p.write_press(); p.write_release()
        self.wait(ev, ["start", "begin", "stop", "finish"])

    def test_short_tap_is_silent(self):
        """右 ⌘ をかなの切り替えに使っても、鳴らない・Ray の話を止めない（2026-12-27）"""
        p, ev = self.make()
        p.cue_sec = 0.15
        p.assistant.hub.set(state="speaking")
        p.write_press(); time.sleep(0.03); p.write_release()
        self.wait(ev, ["start", "stop"])
        p.write_press(); p.other_key(); p.write_release()  # ⌘C など
        self.wait(ev, ["start", "stop"] * 2)
        time.sleep(0.25)
        self.assertEqual(ev, ["start", "stop"] * 2)
        p.assistant.hub.set(state="idle")
        time.sleep(0.4)  # 前の短い押しと合わせて「2回押し」にならないように
        p.write_press()
        self.wait(ev, ["start", "stop"] * 2 + ["start", "begin"])  # 押し続ければ、離す前に合図が出る
        p.write_release()
        self.wait(ev, ["start", "stop"] * 2 + ["start", "begin", "stop", "finish"])

    def test_double_tap_starts_at_once(self):
        p, ev = self.make()
        p.cue_sec = 5
        p.write_press(); p.write_release(); p.write_press(); p.write_release()
        self.wait(ev, ["start", "stop", "start", "begin"])
        self.assertTrue(p.recording)

    def test_shortcut_is_dropped(self):
        p, ev = self.make()
        p.write_press(); p.other_key(); p.write_release()
        self.wait(ev, ["start", "begin", "stop", "cancel"])

    def test_ask_key_wins(self):
        p, ev = self.make()
        p.write_press(); p.press(); p.release()
        self.wait(ev, ["start", "begin", "stop", "cancel", "interrupt", "start", "stop", "ask"])

    def test_island_button(self):
        p, ev = self.make()
        p.write_switch({"on": True}); p.write_switch({"on": False})
        self.wait(ev, ["start", "begin", "stop", "finish"])

    def test_double_tap_is_hands_free(self):
        p, ev = self.make()
        p.write_press(); p.write_release(); p.write_press(); p.write_release()
        self.wait(ev, ["start", "begin", "stop", "finish", "start", "begin"])
        time.sleep(0.05)
        self.assertTrue(p.recording)      # 手を離しても、録り続ける
        p.other_key()                     # ほかのキーを打っても、やめない
        p.write_press(); p.write_release()  # もう一度押すと終わり
        self.wait(ev, ["start", "begin", "stop", "finish", "start", "begin", "stop", "finish"])

    def test_hands_free_warns_then_puts(self):
        p, ev = self.make()
        shown = []
        p.dictate.show = lambda s, n="": shown.append(n)
        p.max_free = 60.3  # 0.3秒後に知らせ、そのあと区切る
        p.write_press(); p.write_release(); p.write_press(); p.write_release()
        for _ in range(100):
            if any("あと1分" in n for n in shown):
                break
            time.sleep(0.01)
        self.assertTrue(any("あと1分" in n for n in shown))
        self.assertTrue(p.recording)
        p.max_free = 0.1
        p.q.put("nothing")
        with contextlib.redirect_stdout(io.StringIO()):
            self.wait(ev, ["start", "begin", "stop", "finish", "start", "begin", "stop", "finish"])

    def test_escape_drops(self):
        p, ev = self.make()
        p.write_press(); p.escape(); p.write_release()
        self.wait(ev, ["start", "begin", "stop", "cancel"])

    def test_talk_key_twice_toggles_drive(self):
        p, ev = self.make()
        p.on_twice = lambda: ev.append("twice")
        p.press(); p.release(); p.press(); p.release()
        for _ in range(100):
            if "twice" in ev:
                break
            time.sleep(0.01)
        self.assertEqual(ev.count("twice"), 1)

    def test_island_talk_button_asks_ray(self):
        p, ev = self.make()
        p.write_switch({"on": True, "ask": True}); p.write_switch({"on": False, "ask": True})
        self.wait(ev, ["interrupt", "start", "stop", "ask"])


if __name__ == "__main__":
    unittest.main()
