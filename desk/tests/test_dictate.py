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
        p = PushToTalk(A(), R())
        p.dictate = D()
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

    def test_island_talk_button_asks_ray(self):
        p, ev = self.make()
        p.write_switch({"on": True, "ask": True}); p.write_switch({"on": False, "ask": True})
        self.wait(ev, ["interrupt", "start", "stop", "ask"])


if __name__ == "__main__":
    unittest.main()
