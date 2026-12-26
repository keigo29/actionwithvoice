"""操作モード（drive.py）：言葉の見分け・すぐ動く手・AI の手・確認・割りこみ・止める・話し終わる前"""

import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from ray import config, drive
from ray.drive import Driver, Ears, clauses, oneoff, parse, quick, quick_open, risk
from ray.ui import StateHub

EL = [("Button", "戻る"), ("TextField", "検索"), ("Row", "外観"), ("RadioButton", "ダーク"), ("Button", "送信"), ("Button", ""), ("TextArea", "メッセージ"),
      ("Button", "保存"), ("StaticText", "保存"), ("Button", "下書きを保存しない")]


def screen(els=EL, focused=None, **kw):
    out = []
    for i, (r, t) in enumerate(els):
        e = {"n": i + 1, "role": r, "x": 10, "y": 20 * i, "w": 100, "h": 18}
        if t:
            e["title"] = t
        if focused == i + 1:
            e["focused"] = True
        out.append(e)
    return {"id": "a" * 32, "app": "試し", "bundle": "test.app", "title": "窓", "elements": out, "mouse": [15, 65], **kw}


class Hand:
    def __init__(self, on=None):
        self.calls, self.on = [], on or (lambda op, m: {"ok": True})

    def ask(self, op, timeout=2.5, **m):
        if op == "apps":
            return {"ok": True, "apps": [["Safari"], ["System Settings", "システム設定"]]}
        r = self.on(op, m)
        if op != "rest":
            self.calls.append((op, m, r))
        return r

    def did(self):
        return [(op, m.get("n") or m.get("keys") or m.get("text") or m.get("amount")) for op, m, r in self.calls if r.get("ok")]


class Base(unittest.TestCase):
    def make(self, answers=(), hand=None, looks=None, **opts):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = config.load("/nonexistent.toml")
        cfg["drive"].update(file=str(Path(tmp.name) / "drive.json"), speed="fast", **opts)
        self.hand, self.prompts, self.n = hand or Hand(), [], 0
        answers = list(answers)

        def asker(p):
            self.prompts.append(p)
            a = answers.pop(0) if answers else {"do": "done", "text": "できました"}
            a = a() if callable(a) else a
            return a if isinstance(a, str) else json.dumps({"steps": a if isinstance(a, list) else [a]}, ensure_ascii=False)

        def look():
            self.n += 1  # 見るたびに画面が変わる
            return looks() if looks else screen(title=f"窓{len(self.hand.calls)}")
        self.d = Driver(cfg, StateHub(), look=look, hand=self.hand, asker=asker, sleep=lambda s: time.sleep(min(s, 0.002)))
        self.d.app_names()
        return self.d

    def until(self, f, sec=3):
        end = time.time() + sec
        while time.time() < end:
            if f():
                return True
            time.sleep(0.003)
        self.fail(f"待っても来ない：{self.d.state}")

    def go(self, text, state=("done", "said", "error", "stopped", "asking", "off")):
        with contextlib.redirect_stdout(io.StringIO()):
            self.d.take(text)
            self.until(lambda: not self.d.running and self.d.state["state"] in state)
        return self.d.state


class WordsTest(unittest.TestCase):
    def test_quick(self):
        s = screen()
        for t, want in {"戻るを押して": ("click", 1), "ダークを選んで": ("click", 4), "外観をダブルクリックして": ("double", 3), "保存ボタンを押して": ("click", 8),
                        "検索に壁紙と入力して": ("type", "壁紙"), "下にスクロールして": ("scroll", -15), "一番上まで戻って": ("scroll", 400), "新しいタブを開いて": ("key", "cmd+t"),
                        "元に戻して": ("key", "cmd+z"), "コピーして": ("key", "cmd+c"), "エンターを押して": ("key", "return"), "ここを押して": ("click", 4)}.items():
            st = quick(t, s)
            self.assertIsNotNone(st, t)
            self.assertEqual((st["do"], st.get("text") or st.get("id") or st.get("keys") or st.get("amount")), want, t)
        for t in ("一番安いのを選んで", "友だちに見せて", "この前の続きをやって", "設定を直して"):
            self.assertIsNone(quick(t, s), t)

    def test_open_only_installed(self):
        apps = {"safari": "Safari", "システム設定": "システム設定"}
        self.assertEqual(quick_open("システム設定を開いて", apps)["text"], "システム設定")
        self.assertIsNone(quick_open("寿司打を開いて", apps))

    def test_clauses(self):
        self.assertEqual(clauses("Safariを開いて、下にスクロールして"), ["Safariを開いて", "下にスクロールして"])
        self.assertEqual(clauses("検索に壁紙と入れて。それから一番上を開いて。"), ["検索に壁紙と入れて", "一番上を開いて"])
        self.assertEqual(clauses("外観を押して、それから下にスクロールして"), ["外観を押して", "下にスクロールして"])
        self.assertEqual(clauses("待っている人の名前を教えて"), ["待っている人の名前を教えて"])

    def test_oneoff_is_narrow(self):
        for t in ("下にスクロールして", "保存ボタンを押して", "次のタブにして", "パソコンでダークモードにして", "設定はどこ"):
            self.assertTrue(oneoff(t), t)
        for t in ("明日の予定を教えて", "ブラウザで寿司打を開いて", "タイマーを止めて", "田中さんにメールして", "筋トレのボタンを押して"):
            self.assertFalse(oneoff(t), t)

    def test_parse_is_strict(self):
        self.assertEqual(parse('```json\n{"steps":[{"do":"click","id":3},{"do":"done"}]}```', 5), [{"do": "click", "id": 3}, {"do": "done", "text": ""}])
        self.assertEqual(parse('{"steps":[{"do":"click","id":99},{"do":"key","keys":"return"}]}', 5), [])  # 無い番号のあとは、続けない
        self.assertEqual(parse('{"steps":[{"do":"shell","text":"rm"}]}', 5), [])
        self.assertEqual(parse("分かりません", 5), [])

    def test_questions_never_press(self):
        click, typ = [{"do": "click", "id": 3}, {"do": "done", "text": ""}], [{"do": "type", "id": 7, "text": "金曜です"}]
        self.assertEqual(drive.obey("通知はどこ？", click), [{"do": "mark", "id": 3}])
        self.assertEqual(drive.obey("これを訳して", typ), [{"do": "say", "text": "金曜です"}])
        self.assertEqual(drive.obey("上着どこだっけ", [{"do": "key", "keys": "cmd+f"}]), [])
        self.assertEqual(drive.obey("これを英語に書き換えて", typ), typ)
        self.assertEqual(drive.obey("通知を開いて", click), click)

    def test_risk(self):
        s = screen()
        for i, want in ((1, False), (4, False), (5, True), (6, True), (8, False), (10, True)):
            self.assertEqual(bool(risk({"do": "click", "id": i}, s)), want, i)
        self.assertFalse(risk({"do": "key", "keys": "return"}, screen(focused=2)))  # 検索の欄
        self.assertTrue(risk({"do": "key", "keys": "return"}, screen(focused=7)))   # 書きこみの欄
        self.assertTrue(risk({"do": "key", "keys": "return"}, screen(focused=2, bundle="com.googlecode.iterm2")))
        for k, want in (("cmd+q", True), ("cmd+delete", True), ("cmd+t", False), ("escape", False)):
            self.assertEqual(bool(risk({"do": "key", "keys": k}, s)), want, k)
        self.assertTrue(risk({"do": "menu", "text": "Finder > ゴミ箱を空にする"}, s))
        self.assertTrue(risk({"do": "type", "text": "rm -rf x\n"}, screen(bundle="com.apple.Terminal")))


class RunTest(Base):
    def test_quick_needs_no_ai(self):
        self.make()
        self.assertEqual(self.go("戻るを押して")["state"], "done")
        self.assertEqual((self.hand.did(), self.prompts), ([("click", 1)], []))

    def test_chain_across_apps(self):
        self.make()
        self.go("システム設定を開いて、外観を押して、下にスクロールして")
        self.assertEqual(self.hand.did(), [("open", "システム設定"), ("click", 3), ("scroll", -15)])

    def test_ai_steps_and_history(self):
        self.make([[{"do": "click", "id": 3}], [{"do": "click", "id": 4}, {"do": "done", "text": "ダークにしました"}]])
        s = self.go("見た目を暗くして")
        self.assertEqual((s["state"], s["note"]), ("done", "ダークにしました"))
        self.assertEqual(self.hand.did(), [("click", 3), ("click", 4)])
        self.assertIn("「外観」を押す", self.prompts[1])

    def test_done_is_not_believed_when_nothing_changed(self):
        same = lambda: screen()  # noqa: E731
        self.make([[{"do": "click", "id": 3}, {"do": "done"}], {"do": "say", "text": "変わりませんでした"}], looks=same)
        self.assertEqual(self.go("見た目を暗くして")["note"], "変わりませんでした")
        self.assertIn("変わらなかった", self.prompts[1])

    def test_loop_is_stopped(self):
        self.make([{"do": "click", "id": 3}] * 9, looks=lambda: screen())
        self.assertEqual(self.go("見た目を暗くして")["state"], "error")
        self.assertEqual(len(self.hand.calls), 2)

    def test_point_instead_of_press(self):
        self.make([{"do": "mark", "id": 4, "text": "ここを押すと暗くなります"}])
        s = self.go("ダークモードはどこ？")
        self.assertEqual((s["state"], self.hand.calls), ("said", []))
        self.assertEqual((s["marks"][0]["text"], s["marks"][0]["y"]), ("ここを押すと暗くなります", 60))
        self.d.take("印を消して")
        self.assertEqual(self.d.state["marks"], [])

    def test_region_and_cursor(self):
        self.make([{"do": "say", "text": "設定です"}] * 2)
        self.assertTrue(self.d.point([0, 35, 200, 45]))
        self.assertTrue(self.d.takes("ここは何？"))
        self.go("ここは何？")
        self.assertIn("持ち主が指している所（「ここ」「これ」）：[3]、[4]", self.prompts[0])
        self.go("これは何？")
        self.assertIn("：[4]", self.prompts[1])  # 囲んでいなければ、カーソルの下
        self.assertFalse(self.d.point(["x", 1, 2, 3]))

    def test_custom_instructions(self):
        self.make([{"do": "say", "text": "はい"}], instructions="メールは Gmail を使う")
        self.go("これは何？")
        self.assertIn("メールは Gmail を使う", self.prompts[0])

    def test_password_and_excluded(self):
        self.make(hand=Hand(lambda op, m: {"error": "secure"}))
        s = self.go("検索にひみつと入力して")
        self.assertEqual((s["state"], s["note"]), ("error", "パスワードの欄には打ちません"))
        self.make(looks=lambda: {"error": "excluded"})
        self.assertEqual(self.go("戻るを押して")["state"], "error")
        self.assertEqual((self.hand.calls, self.prompts), ([], []))

    def test_unsafe_ai_is_refused(self):
        d = self.make(candidates=["tier:groq", "tier:gemini"])
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(d._ask_ai("x"), "")
        self.assertEqual(out.getvalue().count("聞けませんでした"), 2)

    def test_menu_miss_tells_ai_the_names(self):
        self.make([{"do": "menu", "text": "ファイル > つくる"}, {"do": "menu", "text": "ファイル > 新規"}],
                  hand=Hand(lambda op, m: {"ok": True} if m.get("text") == "ファイル > 新規" else {"error": "no_item", "items": ["ファイル > 新規"]}))
        self.assertEqual(self.go("新しいのを作って")["state"], "done")
        self.assertIn("あるのは：ファイル > 新規", self.prompts[1])


class ConfirmTest(Base):
    def ask(self, text, answers=()):
        self.make(answers)
        with contextlib.redirect_stdout(io.StringIO()):
            self.d.take(text)
        self.until(lambda: self.d.state["state"] == "confirm")
        self.assertNotIn(("click", 5), self.hand.did())

    def test_waits_for_yes(self):
        self.ask("送信を押して")
        self.assertEqual(self.d.state["confirm"]["why"], "送信")
        self.d.take("はい")
        self.until(lambda: self.d.state["state"] == "done")
        self.assertEqual(self.hand.did(), [("click", 5)])

    def test_no_and_stop(self):
        for word in ("いいえ", "止まって"):
            self.ask("送信を押して")
            self.d.take(word)
            self.until(lambda: self.d.state["state"] == "stopped" and not self.d.running)
            self.assertEqual(self.hand.did(), [])

    def test_timeout_means_no(self):
        self.make(confirm_sec=0.05)
        self.go("送信を押して")
        self.assertEqual((self.d.state["state"], self.hand.did()), ("stopped", []))

    def test_edit_on_the_card(self):
        self.ask("遅れるって書いて送っといて", [[{"do": "type", "id": 7, "text": "遅れます"}, {"do": "click", "id": 5}]])
        self.assertEqual(self.d.state["confirm"]["text"], "遅れます")
        self.d.switch({"answer": True, "text": "10分遅れます"})
        self.until(lambda: self.d.state["state"] == "done")
        self.assertEqual(self.hand.did(), [("type", 7), ("type", "10分遅れます"), ("click", 5)])
        self.assertTrue(self.hand.calls[1][1]["replace"])


class InterruptTest(Base):
    def slow(self):
        self.gate = threading.Event()
        self.make([lambda: (self.gate.wait(2), {"do": "click", "id": 3})[1], {"do": "click", "id": 1}])
        with contextlib.redirect_stdout(io.StringIO()):
            self.d.take("見た目を暗くして")
        self.until(lambda: len(self.prompts) == 1)

    def test_stop_drops_the_step(self):
        self.slow()
        self.d.stop()
        self.assertEqual(self.d.state["state"], "stopped")
        self.gate.set()
        self.until(lambda: not self.d.running)
        self.assertEqual(self.hand.calls, [])

    def test_change_midway(self):
        self.slow()
        self.d.take("やっぱり明るくして")
        self.gate.set()
        self.until(lambda: self.d.state["state"] == "done" and not self.d.running)
        self.assertEqual(self.hand.did(), [("click", 1)])  # 前の頼みの手は動かない
        self.assertIn("明るくして", self.prompts[1])
        self.assertIn("見た目を暗くして", self.prompts[1])

    def test_added_order_waits_its_turn(self):
        self.slow()
        self.d.take("下にスクロールして")
        self.gate.set()
        self.until(lambda: not self.d.running)
        self.assertEqual(self.hand.did()[-1], ("scroll", -15))

    def test_yields_to_the_mouse(self):
        seen, now = [], [0.0]

        def on(op, m):
            if op == "rest":
                now[0] += 0.3
                seen.append(self.d.state["state"])
                return {"ok": True, "x": min(len(seen), 3), "y": 0}  # 3回動いて、止まる
            return {"error": "user"} if not seen else {"ok": True}
        self.make(hand=Hand(on))
        self.d.clock = lambda: now[0]
        self.assertEqual(self.go("戻るを押して")["state"], "done")
        self.assertEqual(set(seen), {"paused"})
        self.assertEqual(self.hand.did(), [("click", 1)])


class ModeTest(Base):
    def test_on_off_and_speed(self):
        self.make()
        self.assertFalse(self.d.takes("明日の天気は"))
        self.d.take("操作モードにして")
        self.assertEqual((self.d.on, self.d.state["state"]), (True, "listening"))
        self.assertTrue(self.d.takes("見た目を暗くして"))
        self.assertFalse(self.d.takes("レイ、明日の天気は"))
        self.d.take("ゆっくり動いて")
        self.assertEqual(self.d.speed, "slow")
        self.assertEqual(json.loads(drive.prefs_file(self.d.cfg).read_text())["speed"], "slow")
        self.d.take("操作をやめて")
        self.assertEqual((self.d.on, self.d.state["state"]), (False, "off"))

    def test_chatter_is_ignored(self):
        self.make([{"do": "none"}])
        self.d.on = True
        self.assertEqual(self.go("今日は疲れたなあ", ("listening",))["note"], "")
        self.assertEqual(self.hand.calls, [])

    def test_listens_and_ends_when_idle(self):
        d = self.make(idle_minutes=0)
        turns = [b"\x10\x00" * 16000, b"", b""]
        d.listen = lambda wait, stop, part: turns.pop(0) if turns else (time.sleep(0.01), b"")[1]
        d.transcribe = lambda p, c: "戻るを押して"
        with contextlib.redirect_stdout(io.StringIO()):
            d.set_on(True)
            self.until(lambda: not d.on)
        self.assertEqual(self.hand.did()[:1], [("click", 1)])


class EarsTest(Base):
    def test_starts_before_the_end(self):
        self.make()
        e = Ears(self.d)
        e.heard("システム設定を開いて")                        # まだ続くかもしれない
        self.assertEqual(e.done, 0)
        e.heard("システム設定を開いて、外")                    # 次の言葉が、まだ短い
        self.assertEqual(e.done, 0)
        e.heard("システム設定を開いて、外観")                  # 同じに2回聞こえた：話し終わる前に動く
        self.assertEqual(e.done, 1)
        self.until(lambda: self.hand.did() == [("open", "システム設定")])
        self.assertEqual(e.close(), 1)
        e.heard("システム設定を開いて、外観を押して、下に")    # 締めたあとは受けない
        self.assertEqual(e.done, 1)

    def test_stop_does_not_wait(self):
        self.make()
        gen = self.d.gen
        Ears(self.d).heard("止まって")
        self.assertEqual(self.d.gen, gen + 1)

    def test_questions_are_heard_to_the_end(self):
        self.make()
        e = Ears(self.d)
        for t in ("設定を開いて、どこを", "設定を開いて、どこを押せばいいか教えて"):
            e.heard(t)
        self.assertEqual(e.done, 0)


class AssistantTest(Base):
    def test_routes_to_drive(self):
        from ray.app import Assistant
        from tests.test_ray import FakeBrain, FakeSpeaker
        self.make()
        asked = []

        class Brain(FakeBrain):
            def ask(self, *a, **k):
                asked.append(a[0])
                return super().ask(*a, **k)
        sp = FakeSpeaker()
        a = Assistant(self.d.cfg, Brain([]), sp, StateHub(), log=lambda *a, **k: None)
        a.driver = self.d
        with contextlib.redirect_stdout(io.StringIO()):
            a.handle_text("下にスクロールして")
            self.until(lambda: not self.d.running)
        self.assertEqual((self.hand.did(), asked, sp.said), ([("scroll", -15)], [], []))  # AI にも声にも回らない
        self.assertFalse(self.d.takes("明日の予定を教えて"))


class SwitchTest(Base):
    def test_http_needs_the_local_mark(self):
        import urllib.error
        import urllib.request
        from ray.ui import serve
        self.make()
        srv = serve(StateHub(), 0, local={"ask": lambda t: None, "stop": lambda: None, "drive": self.d.switch})
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/api/drive"
            with self.assertRaises(urllib.error.HTTPError) as e:  # ほかのサイトからは動かせない
                urllib.request.urlopen(urllib.request.Request(url, data=b'{"on": true}', method="POST"), timeout=3)
            self.assertEqual((e.exception.code, self.d.on), (403, False))
            with urllib.request.urlopen(urllib.request.Request(url, data=b'{"on": true}', headers={"X-Ray": "1"}, method="POST"), timeout=3) as r:
                self.assertTrue(json.loads(r.read())["on"])
            self.assertTrue(self.d.on)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
