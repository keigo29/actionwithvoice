"""場面データ（台本）と、パネルを並べて残す画面・深掘り（ray/deck.py。2026-12-30）"""

import contextlib
import io
import json
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from ray import app, brain, deck, local, scenes
from ray.ui import StateHub, serve
from tests import test_screen
from tests.test_ray import FakeBrain, cfg

CHROMIUM = "/opt/pw-browsers/chromium"  # クラウドの環境に入っているもの。無ければ playwright の Chromium
EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "present.json"
TWO = ('@画面 text {"title":"結論","body":"水出しが向いています","subtitle":"まず結論","deepen":["産地を詳しく"]}\nまず結論です。\n'
       '@画面 table {"title":"比べ","columns":["a"],"rows":[["1"],["2"]],"highlight":[0]}\n1行目です。\n'
       '@画面 table {"title":"比べ","columns":["a"],"rows":[["1"],["2"]],"highlight":[1]}\n2行目です。')


def built(text):
    sc = scenes.parse(text)
    for s in sc:
        if s.kind:
            s.visual = {"kind": s.kind, "data": dict(s.params)}
    return deck.build(sc)


class ScriptTest(unittest.TestCase):
    def test_shape(self):
        s = built(TWO)
        self.assertEqual(set(s[0]), {"id", "index", "total", "title", "speech", "subtitle", "panel", "focus", "highlight", "deepen_candidates"})
        self.assertEqual(set(s[0]["panel"]), {"id", "type", "title", "body", "image", "link", "data"})
        self.assertEqual((s[0]["id"], s[0]["index"], s[0]["total"]), ("scene-1", 1, 3))
        self.assertEqual((s[0]["subtitle"], s[1]["subtitle"]), ("まず結論", "1行目です。"))  # 省いたら speech
        self.assertEqual((s[0]["panel"]["body"], s[0]["panel"]["data"], s[0]["highlight"]), ("水出しが向いています", None, None))
        self.assertEqual(s[0]["deepen_candidates"], ["産地を詳しく"])
        self.assertTrue(s[1]["deepen_candidates"])  # 書いてこなければ、種類ごとの候補
        self.assertNotIn("status", json.dumps(s))  # 状態は台本に入れない

    def test_same_panel_when_only_highlight_differs(self):
        s = built(TWO)
        self.assertEqual(s[1]["panel"], s[2]["panel"])
        self.assertEqual((s[1]["highlight"], s[2]["highlight"]), ([0], [1]))
        self.assertEqual(s[2]["focus"], s[1]["panel"]["id"])
        self.assertEqual(len(deck.panels(s)), 2)

    def test_existing_kinds_have_a_type(self):
        from ray import visuals
        for k in visuals.KINDS - {"confirm"}:
            self.assertIn(deck.TYPE_OF[k], deck.PANEL_TYPES)
        s = built('@画面 kakei {"month":"2026-12"}\n家計です。')
        self.assertEqual((s[0]["panel"]["type"], s[0]["panel"]["data"]["view"]), ("chart", "kakei"))

    def test_speech_only_scene_keeps_focus(self):
        s = built("前置きです。\n" + TWO)
        self.assertEqual((s[0]["panel"], s[0]["focus"]), (None, None))

    def test_links_must_be_http(self):
        s = built('@画面 web {"title":"x","url":"javascript:alert(1)"}\nページです。')
        self.assertIsNone(s[0]["panel"]["link"])

    def test_statuses(self):
        self.assertEqual(deck.statuses(3, 1, 1, True), ["done", "now", "todo"])
        self.assertEqual(deck.statuses(3, 0, 2, True), ["now", "done", "done"])  # 戻って話している
        self.assertEqual(deck.statuses(2, 1, 1, False), ["done", "done"])

    def test_json_round_trip(self):
        raw = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        got = deck.build(deck.from_json(raw))
        for a, b in zip(raw, got, strict=True):
            for k in ("id", "index", "total", "speech", "focus", "highlight", "panel", "deepen_candidates"):
                self.assertEqual(a[k], b[k], (a["id"], k))
            self.assertEqual(b["subtitle"], a["subtitle"] or a["speech"])

    def test_json_mistakes(self):
        ok = {"speech": "a", "panel": {"id": "p", "type": "text"}}
        for bad in ("{", [], [{}], [{**ok, "focus": "none"}], [{"speech": "a", "panel": {"id": "p", "type": "video"}}],
                    [{"speech": "a", "panel": {"id": "p", "type": "table", "data": [1]}}],
                    [{"speech": "a", "panel": {"id": "p", "type": "table", "data": {"view": "nothing"}}}]):
            with self.subTest(bad), self.assertRaises(ValueError):
                deck.from_json(bad)

    def test_local_image_stays_in_cmd(self):
        with tempfile.TemporaryDirectory() as d:
            root, out = Path(d) / "cmd", Path(d) / "out"
            root.mkdir()
            (root / "a.jpg").write_bytes(b"x")
            (root / "a.md").write_text("x")
            (Path(d) / "b.png").write_bytes(b"x")
            self.assertRegex(deck.local_image("a.jpg", root, out), r"^/shot/[0-9a-f]{16}\.jpg$")
            for bad in ("../b.png", str(Path(d) / "b.png"), "a.md", "none.png"):
                self.assertIsNone(deck.local_image(bad, root, out))


class DeepenWordsTest(unittest.TestCase):
    def ask(self, text, target="panel-2", asked=False):
        got = deck.deepen(built(TWO), target, text, asked)
        return got and got[1]["title"], got and got[0]

    def test_what_it_points_to(self):
        self.assertEqual(self.ask("そこ詳しく")[0], "比べ")
        self.assertEqual(self.ask("そこ、もう少し詳しく教えて。")[0], "比べ")
        self.assertEqual(self.ask("そこ詳しく", "panel-1")[0], "結論")
        self.assertEqual(self.ask("1番を詳しく")[0], "結論")
        self.assertEqual(self.ask("結論を詳しく")[0], "結論")
        self.assertEqual(self.ask("産地を詳しく"), ("結論", "さっきの説明の「結論」について、産地を詳しく教えて"))
        self.assertEqual(self.ask("「結論」の理由を詳しく"), ("結論", "さっきの説明の「結論」について、理由を詳しく教えて"))

    def test_short_words_only_right_after_asking(self):
        for t in ("1", "一番", "結論", "詳しく"):
            self.assertEqual(self.ask(t), (None, None), t)
            self.assertIsNotNone(self.ask(t, asked=True)[0], t)

    def test_plain_questions_are_left_alone(self):
        for t in ("明日の天気は？", "1番近い駅は？", "3分タイマー", "9番を詳しく", "結論から言うと何？", "これは何？"):
            self.assertEqual(self.ask(t, asked=True), (None, None), t)


class BoardTest(unittest.TestCase):
    setUp, tearDown, make = (test_screen.PresentTest.setUp, test_screen.PresentTest.tearDown, test_screen.PresentTest.make)

    def test_plays_then_asks_then_deepens(self):
        a, b, s, hub, shown = self.make([TWO, "理由はこうです。"])
        plays, orig = [], hub.set
        hub.set = lambda **kw: (orig(**kw), kw.get("play") and plays.append(kw["play"]))
        a.handle_text("お茶の選び方")
        self.assertEqual([p["status"] for p in plays[:3]], [["now"] + ["todo"] * 2, ["done", "now", "todo"], ["done", "done", "now"]])
        self.assertEqual([p["focus"] for p in plays[:3]], ["panel-1", "panel-2", "panel-2"])
        self.assertEqual(s.said[-1], app.ASK_DEEPEN)
        last = hub.state["play"]
        self.assertEqual((last["ask"], last["focus"], last["target"]), (True, None, "panel-2"))  # 全体を見せる
        self.assertEqual(len(hub.state["deck"]["scenes"]), 3)
        # 押したパネルが「そこ」になる
        self.assertTrue(a.pick_panel("panel-1"))
        self.assertFalse(a.pick_panel("nothing"))
        a.handle_text("はい")
        self.assertEqual(b.calls[-1]["text"], "さっきの説明の「結論」について、詳しく教えて")
        self.assertIsNone(hub.state["deck"])  # 新しい返事では、前のパネルを片づける

    def test_no_goes_back_to_talk(self):
        for word in ("いいえ", "大丈夫です", "通常の対話に戻る"):
            a, b, s, hub, shown = self.make([TWO])
            a.handle_text("お茶の選び方")
            a.handle_text(word)
            self.assertEqual((len(b.calls), hub.state["scene"], hub.state["deck"]), (1, None, None), word)

    def test_other_question_is_plain(self):
        a, b, s, hub, shown = self.make([TWO, "晴れです"])
        a.handle_text("お茶の選び方")
        a.handle_text("明日の天気は？")
        self.assertEqual(b.calls[-1]["text"], "明日の天気は？")

    def test_does_not_ask(self):
        a, b, s, hub, shown = self.make([TWO + "\nどちらにしますか？"])
        a.handle_text("お茶の選び方")
        self.assertNotIn(app.ASK_DEEPEN, s.said)
        a, b, s, hub, shown = self.make(['@画面 table {"title":"x","columns":["a"],"rows":[["1"]]}\nこうです。'])
        a.handle_text("お茶の選び方")  # パネル1つ
        self.assertNotIn(app.ASK_DEEPEN, s.said)
        a, b, s, hub, shown = self.make([TWO])
        with a.chatting():  # RayChat
            a.handle_text("お茶の選び方")
        self.assertNotIn(app.ASK_DEEPEN, s.said)

    def test_off_for_phone(self):
        a, b, s, hub, shown = self.make([TWO])
        a.board = False
        a.handle_text("お茶の選び方")
        self.assertIsNone(hub.state.get("deck"))
        self.assertIsNone(hub.state.get("play"))
        self.assertEqual([x[:2] for x in shown], [("text", 0), ("table", 1), ("table", 2)])
        self.assertNotIn(app.ASK_DEEPEN, s.said)

    def test_navigation_keeps_panels(self):
        a, b, s, hub, shown = self.make([TWO])
        a.handle_text("お茶の選び方")
        a.handle_text("戻って")
        self.assertEqual((hub.state["play"]["status"], hub.state["play"]["focus"]), (["done"] * 3, "panel-2"))
        a.handle_text("戻って")
        self.assertEqual(hub.state["play"]["focus"], "panel-1")

    def test_pick_while_speaking_stops_and_goes_there(self):
        a, b, s, hub, shown = self.make([])
        say = s.say

        def pick_on_third(text, on_start=None):
            say(text, on_start=on_start)
            if len(s.said) == 3:
                self.assertFalse(a.pick_panel(""))  # 余白を押しただけでは止めない
                self.assertTrue(a.pick_panel("conclusion"))
        s.say, a.brain = pick_on_third, None
        a.present(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(len(s.said), 3)  # 残りの場面も、深掘りの問いかけも話さない
        self.assertEqual((hub.state["state"], hub.state["play"]["focus"]), ("idle", "conclusion"))
        # 「続きから話す」：止めた場面の頭から、終わりまで話して、深掘りするかを聞く
        self.assertEqual(hub.state["play"]["resume"], "caffeine")
        self.assertTrue(a.pick_panel(""))  # 全体を見ても、続きは消えない
        self.assertEqual(hub.state["play"]["resume"], "caffeine")
        cut, s.say = s.said[2], say
        a.handle_text("続きから話す")
        self.assertEqual((s.said[3], len(s.said), s.said[-1]), (cut, 7, app.ASK_DEEPEN))
        self.assertEqual((hub.state["play"]["resume"], hub.state["play"]["ask"], hub.state["state"]), (None, True, "idle"))

    def test_nothing_to_resume_after_the_last_scene(self):
        a, b, s, hub, shown = self.make([])
        say = s.say

        def pick_on_ask(text, on_start=None):
            say(text, on_start=on_start)
            if text == app.ASK_DEEPEN:
                self.assertTrue(a.pick_panel("conclusion"))
        s.say, a.brain = pick_on_ask, None
        a.present(EXAMPLE.read_text(encoding="utf-8"))
        self.assertIsNone(hub.state["play"]["resume"])

    def test_resume_when_the_answer_was_cut_short(self):
        a, b, s, hub, shown = self.make([TWO])
        say = s.say

        def pick_on_second(text, on_start=None):
            say(text, on_start=on_start)
            if len(s.said) == 2:
                self.assertTrue(a.pick_panel("panel-1"))
        s.say = pick_on_second
        a.handle_text("お茶の選び方")
        self.assertEqual(hub.state["play"]["resume"], "panel-2")
        s.say = say
        a.handle_text("続けて")
        self.assertEqual(len(b.calls), 1)  # もう一度 AI に聞かない
        self.assertIn(app.PARTIAL_END, s.said)

    def test_missing_item_is_skipped_and_weather_can_be_retried(self):
        text = '@画面 note {"path":"Notes/ない.md"}\nノートの話です。\n' + TWO
        a, b, s, hub, shown = self.make([text])
        a.handle_text("お茶の選び方")
        self.assertEqual(s.said[:2], ["ノートが見つかりませんでした。この項目を飛ばします。", "まず結論です。"])
        self.assertNotIn("ない.md", json.dumps(hub.state["deck"], ensure_ascii=False))
        a, b, s, hub, shown = self.make(['@画面 note {"path":"Notes/ない.md"}\nノートはまだありません。'])
        a.handle_text("ノートを見せて")
        self.assertEqual(s.said, ["ノートはまだありません。"])  # それだけの返事なら、答えを話す
        from ray import visuals
        a, b, s, hub, shown = self.make(['@画面 weather {}\n天気です。\n' + TWO])
        with mock.patch.object(visuals, "weather", return_value={"error": "天気は取得できませんでした", "retry": True}):
            a.handle_text("天気とお茶")
            self.assertIn("天気です。", s.said)
            self.assertFalse(a.retry_panel("panel-1"))
        with mock.patch.object(visuals, "weather", return_value={"title": "天気", "hours": []}):
            self.assertTrue(a.retry_panel("panel-1"))
        self.assertNotIn("error", hub.state["deck"]["scenes"][0]["panel"]["data"])
        self.assertFalse(a.retry_panel("panel-2"))

    def test_example_plays_without_ai(self):
        a, b, s, hub, shown = self.make([])
        self.assertEqual(a.present(EXAMPLE.read_text(encoding="utf-8")), 5)
        self.assertEqual(len(s.said), 6)
        self.assertEqual(b.calls, [])

    def test_outside_image_is_not_loaded_for_owner_talk(self):
        a, *_ = self.make([])
        def image(asking):
            a.asking = asking
            sc = scenes.Scene(kind="image", params={"title": "写真", "image": "https://example.com/x.png"})
            a._prepare(sc)
            return deck.build([sc])[0]["panel"]
        self.assertEqual(image("富士山の写真")["image"], "https://example.com/x.png")
        p = image("今月の家計は？")
        self.assertEqual((p["image"], p["link"]), (None, "https://example.com/x.png"))


class InsideTest(unittest.TestCase):
    """持ち主のデータの画面の深掘りは、題だけでは持ち主の話と分からなくても、外の無料枠・Gemini・検索に渡さない"""

    def brain(self):
        c = cfg()
        b = local.HybridBrain(c, claude=mock.Mock())
        for n in ("_outside", "_private_outside", "_search", "_search_later"):
            setattr(b, n, mock.Mock(side_effect=AssertionError(n)))
        b.free.ask = b.gemini.ask = mock.Mock(side_effect=AssertionError("外"))
        b._codex_cmd_ready = lambda: True
        b._ask_codex = mock.Mock(return_value=brain.Result(answer="はい", by="codex_cmd"))
        return b

    def test_goes_only_to_codex(self):
        b = self.brain()
        text = "さっきの説明の「大きい支出」について、内訳を詳しく教えて"
        b.inside_next = True
        b.ask(text, lambda t: None)
        self.assertEqual(b._ask_codex.call_args.kwargs["where"], "cmd")
        self.assertFalse(b.inside_next)  # 1回だけ
        self.assertFalse(b._share_ok(text, "短い答え", "codex_cmd"))  # そのあとの話でも、外に渡さない

    def test_assistant_marks_owner_panels(self):
        c = cfg()
        for by, title, inside in (("groq", "お茶", False), ("codex_cmd", "今月の家計", True), ("ray", "お茶", True)):
            fake = FakeBrain([TWO.replace("結論", title), "はい。"])
            ask = fake.ask
            def named(*x, _ask=ask, _by=by, **k):
                r = _ask(*x, **k)
                r.by = _by
                return r
            fake.ask, fake.inside_next = named, False
            fake._share_ok = lambda q, a, b: True
            a = app.Assistant(c, fake, test_screen.FakeSpeaker(), StateHub(), log=lambda *x, **k: None)
            a.handle_text("お茶の選び方")
            a.handle_text("そこ詳しく")
            self.assertEqual(fake.inside_next, inside, by)


class PromptTest(unittest.TestCase):
    def test_multi_scene_rule_is_for_voice_only(self):
        c = {"ui": {"enabled": True}}
        self.assertIn(brain.LITE_MULTI, local.screen_lite(c))
        local.STYLE.chat = True
        try:
            self.assertNotIn(brain.LITE_MULTI, local.screen_lite(c))
        finally:
            local.STYLE.chat = False

    def test_new_kinds_are_known(self):
        for k in ("image", "timeline", "comparison"):
            self.assertIn(f"- {k} ", brain.SCREEN_PROMPT)
            self.assertTrue(scenes.has_directive(f'@{k} {{"title":"x"}}'))
            got = []
            s = local._Sentences(got.append)
            s.feed(f'@{k} {{"title":"x"}}\n話す文。')
            s.finish()
            self.assertTrue(got[0].startswith(f"@画面 {k}"), got)


class ErrorTest(unittest.TestCase):
    def test_raw_error_stays_in_the_log(self):
        from ray import visuals
        out = io.StringIO()
        with mock.patch.object(visuals, "_get", side_effect=OSError("HTTP Error 404")), contextlib.redirect_stdout(out):
            v = visuals.build("weather", {}, cfg())
        self.assertEqual((v["data"]["error"], v["data"]["title"]), ("天気は取得できませんでした", "天気"))
        self.assertIn("HTTP Error 404", out.getvalue())


class ApiTest(unittest.TestCase):
    def test_pick_from_the_page(self):
        got = []
        srv = serve(StateHub(), 0, local={"ask": print, "stop": print, "present": lambda p: got.append(p) or True, "retry": lambda p: got.append("retry:" + p) or True})
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/present", json.dumps({"panel": "a"}).encode(),
                                   {"Content-Type": "application/json", "X-Ray": "1"})
        with urllib.request.urlopen(r) as f:
            self.assertTrue(json.load(f)["ok"])
        r.data = json.dumps({"panel": "a", "retry": True}).encode()
        with urllib.request.urlopen(r) as f:
            self.assertTrue(json.load(f)["ok"])
        self.assertEqual(got, ["a", "retry:a"])


try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "playwright が無い")
class PageTest(unittest.TestCase):
    def inside(self, page, n):
        """どのパネルも、画面の外に切れない"""
        for i in range(n):
            box = page.locator(".bp").nth(i).bounding_box()
            self.assertTrue(box["x"] >= 0 and box["y"] >= 0 and box["x"] + box["width"] <= 1280 and box["y"] + box["height"] <= 800, box)

    def apart(self, page, n):
        """パネルどうしが重ならない"""
        b = [page.locator(".bp").nth(i).bounding_box() for i in range(n)]
        for i in range(n):
            for j in range(i):
                p, q = b[i], b[j]
                self.assertTrue(p["x"] + p["width"] <= q["x"] or q["x"] + q["width"] <= p["x"]
                                or p["y"] + p["height"] <= q["y"] or q["y"] + q["height"] <= p["y"], (p, q))

    def test_windows_move_on_the_page(self):
        """窓は、開く・縮む・消えるときに動き、終わると決まった場所に残る。動きを減らす設定なら動かない"""
        hub = StateHub()
        srv = serve(hub, 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        script = deck.build(deck.from_json(EXAMPLE.read_text(encoding="utf-8")))
        def at(pos, focus="same"):
            hub.set(state="speaking", scene={"kind": "text", "data": {}, "index": pos, "total": 5}, deck={"id": 1, "scenes": script},
                    play={"deck": 1, "status": deck.statuses(5, pos, pos, True), "focus": script[pos]["focus"] if focus == "same" else focus, "target": script[pos]["focus"], "ask": False})
        # 動いたものを全部覚えておく（途中の絵の早い遅いに左右されない）
        spy = """(() => { window.moved = []; const f = Element.prototype.animate; Element.prototype.animate = function (k, o) {
          if (this.closest('#stage')) moved.push({ panel: this.dataset.panel || '', keys: Object.keys(k[0]), pseudo: o.pseudoElement || '', end: (o.delay || 0) + o.duration }); return f.call(this, k, o); }; })()"""
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=CHROMIUM if Path(CHROMIUM).exists() else None)
            for calm in (False, True):
                page = b.new_page(viewport={"width": 1920, "height": 1080}, reduced_motion="reduce" if calm else "no-preference")
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.add_init_script(spy)
                hub.set(scene=None, deck=None, play=None)
                page.goto(f"http://127.0.0.1:{srv.server_address[1]}/", wait_until="domcontentloaded")
                at(0)
                page.wait_for_selector('.bp.now[data-panel="conclusion"]')
                at(1)
                page.wait_for_selector('.bp.now[data-panel="caffeine"]')
                page.wait_for_selector('.bp.win[data-panel="conclusion"]')
                still = "document.getAnimations().filter((a) => a.effect.target?.closest?.('#stage')).length === 0"
                page.wait_for_function(still)
                moved = page.evaluate("moved")
                if calm:
                    self.assertEqual(moved, [])
                else:
                    has = lambda panel, key: any(m["panel"] == panel and key in m["keys"] for m in moved)
                    self.assertTrue(has("caffeine", "clipPath"))  # 新しい窓は開く
                    self.assertTrue(has("conclusion", "height"))  # 前の窓は、縦も横もなめらかに縮む
                    self.assertTrue(any(m["pseudo"] == "::before" for m in moved))  # 四隅のカギが寄る
                    self.assertLessEqual(max(m["end"] for m in moved), 1100)  # 声を待たせない
                for row in (*script, {"panel": {"type": "text", "title": "まとめ"}}, {"panel": {"type": "text", "title": "話"}},
                            {"panel": {"type": "link", "title": "x"}}, {"panel": {"type": "chart", "title": "補足"}}):
                    for no in (1, 3):  # 効果音の向きは、画面の置き場所と同じ決まり
                        role = page.evaluate("([s, n]) => panelRole(s, n)", [row, no])
                        self.assertEqual(deck.side(row, no), role if role in ("left", "right") else "")
                self.apart(page, 2)
                self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('.bp.now')).clipPath"), "none")
                at(4, focus=None)
                page.wait_for_function("!document.querySelector('.bp.now')")
                page.wait_for_function(still)
                self.apart(page, 4)
                self.assertEqual(errors, [])
                page.close()
            b.close()

    # 字と、その後ろの面の、明るさの差（WCAG の比）が足りないものを集める
    LOW = """() => {
      const cv = new OffscreenCanvas(1, 1).getContext("2d", { willReadFrequently: true });
      const rgb = (c) => { cv.clearRect(0, 0, 1, 1); cv.fillStyle = c; cv.fillRect(0, 0, 1, 1); return [...cv.getImageData(0, 0, 1, 1).data]; };
      const lum = (c) => c.slice(0, 3).map((v) => { v /= 255; return v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; }).reduce((s, v, i) => s + v * [.2126, .7152, .0722][i], 0);
      const low = [];
      for (const e of document.querySelectorAll("body *")) {
        if (!e.checkVisibility() || e.closest("svg") || ![...e.childNodes].some((n) => n.nodeType === 3 && n.data.trim())) continue;
        let p = e, bg = null;
        while (p && !bg) { const c = rgb(getComputedStyle(p).backgroundColor); if (c[3] > 200) bg = c; p = p.parentElement; }
        bg = bg || rgb(getComputedStyle(document.documentElement).getPropertyValue("--bg"));
        const [x, y] = [lum(rgb(getComputedStyle(e).color)), lum(bg)].sort((a, b) => b - a), r = (x + .05) / (y + .05);
        if (r < 4.5) low.push(`${e.tagName}.${e.className} ${e.textContent.trim().slice(0, 12)} ${r.toFixed(2)}`);
      }
      return low; }"""

    def test_dark_blueprint(self):
        """blueprint-dark：形は blueprint のまま、色だけ暗い。どの画面でも字が読め、⌘⌥T で行き来できる"""
        hub = StateHub()
        hub.set(theme="blueprint-dark")
        srv = serve(hub, 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        script = deck.build(deck.from_json(EXAMPLE.read_text(encoding="utf-8")))
        ws = {"nodes": [{"id": "a", "t": "rect", "text": "a", "x": 0, "y": 0}, {"id": "b", "t": "rect", "text": "b", "x": 240, "y": 0}],
              "edges": [{"a": "a", "b": "b"}], "title": "図"}
        one = [("steps", {"title": "手順", "steps": ["準備", "混ぜる", "焼く"], "current": 1}),
               ("table", {"title": "表", "columns": ["名前", "値段"], "rows": [["緑茶", "100"], ["紅茶", "120"]], "highlight": [1]}),
               ("calc", {"expr": "1+1", "steps": ["1+1"], "result": "2"}), ("diagram", ws)]
        look = "[document.documentElement.dataset.theme, document.documentElement.dataset.tone]"
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=CHROMIUM if Path(CHROMIUM).exists() else None)
            page = b.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{srv.server_address[1]}/", wait_until="domcontentloaded")
            page.wait_for_function("document.documentElement.dataset.tone === 'dark'")
            self.assertEqual(page.evaluate(look), ["blueprint", "dark"])
            self.assertEqual(page.evaluate(self.LOW), [])
            for i, (kind, data) in enumerate(one):
                hub.set(state="speaking", text="説明しています。", scene={"kind": kind, "data": data, "index": 0, "total": 1})
                page.wait_for_function("t => document.querySelector('#stage h2')?.textContent.includes(t)", arg=data.get("title", "計算"))
                self.assertEqual(page.evaluate(self.LOW), [], kind)
            ink = "document.querySelector('.ws-svg [data-node] [stroke]')?.getAttribute('stroke')"
            page.wait_for_function(ink)
            dark = page.evaluate(ink)
            page.keyboard.press("t")  # T だけでは変わらない
            self.assertEqual(page.evaluate(look), ["blueprint", "dark"])
            page.keyboard.press("Meta+Alt+t")  # 暗い設計図風 → neon → 明るい設計図風。出ている図の線も塗り直す
            self.assertEqual(page.evaluate(look), ["neon", "dark"])
            page.keyboard.press("Meta+Alt+t")
            self.assertEqual(page.evaluate(look), ["blueprint", "light"])
            page.wait_for_function(f"({ink}) && ({ink}) !== '{dark}'")
            page.keyboard.press("Meta+Alt+t")
            self.assertEqual(page.evaluate(look), ["blueprint", "dark"])
            page.wait_for_function(f"({ink}) === '{dark}'")
            for pos in (1, 4):
                hub.set(scene={"kind": "text", "data": {}, "index": pos, "total": 5}, deck={"id": 1, "scenes": script},
                        play={"deck": 1, "status": deck.statuses(5, pos, pos, True), "focus": script[pos]["focus"], "target": script[pos]["focus"], "ask": False})
                page.wait_for_function("n => document.querySelectorAll('.bp').length === n", arg={1: 2, 4: 4}[pos])
                self.assertEqual(page.evaluate(self.LOW), [], pos)
            page.route("**/events", lambda r: r.abort())  # 次に開いた直後（まだ設定が届く前）から暗い
            page.reload(wait_until="domcontentloaded")
            self.assertEqual(page.evaluate(look), ["blueprint", "dark"])
            self.assertEqual(errors, [])
            b.close()

    def test_board_on_the_page(self):
        hub = StateHub()
        srv = serve(hub, 0)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        script = deck.build(deck.from_json(EXAMPLE.read_text(encoding="utf-8")))
        def at(pos, speaking=True, focus=None):
            hub.set(state="speaking" if speaking else "idle", scene={"kind": "text", "data": {}, "index": pos, "total": 5},
                    deck={"id": 1, "scenes": script},
                    play={"deck": 1, "status": deck.statuses(5, pos, pos, speaking), "focus": focus or (script[pos]["focus"] if speaking else None),
                          "target": script[pos]["focus"], "ask": not speaking})
        with sync_playwright() as p:
            b = p.chromium.launch(executable_path=CHROMIUM if Path(CHROMIUM).exists() else None)
            page = b.new_page(viewport={"width": 1280, "height": 800}, reduced_motion="reduce")
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto(f"http://127.0.0.1:{srv.server_address[1]}/", wait_until="domcontentloaded")
            for pos, n in ((0, 1), (2, 2), (4, 4)):  # 同じグラフの2場面は1枚。前のパネルは残る
                at(pos)
                page.wait_for_function(f"document.querySelectorAll('.bp').length === {n}")
                box = page.locator(".bp.now").bounding_box()
                self.assertTrue(.56 <= box["width"] / 1280 <= .69, box)  # いまのパネルは、画面の幅の約3分の2（文章だけなら約6割）
                body = page.evaluate("(() => { const n = document.querySelector('.bp.now'), h = n.querySelector('h2'); return parseFloat(getComputedStyle(h).fontSize) * n.z; })()")
                self.assertTrue(24 <= body <= 40, body)  # 題の字は大きすぎない
                self.apart(page, n)
                self.inside(page, n)
                cap = page.locator("#say").bounding_box()  # 字幕はパネルの真下で、中心がそろう
                self.assertLess(abs(cap["x"] + cap["width"] / 2 - box["x"] - box["width"] / 2), 2)
                self.assertEqual(page.locator("#page").inner_text(), "")
                for k in range(page.locator(".bp.chip").count()):  # 済んだパネルは、題と要点の札
                    chip = page.locator(".bp.chip").nth(k)
                    self.assertGreaterEqual(chip.bounding_box()["width"], 150)
                    self.assertTrue(chip.locator(".p").inner_text())
                    self.assertFalse(chip.locator(".pin").is_visible())
                self.assertGreaterEqual(cap["y"], box["y"] + box["height"])
                rows = page.locator(".toc button").all_inner_texts()  # 目次：全部のパネルの番号・題・状態
                self.assertEqual(len(rows), 4)
                self.assertIn("説明中", rows[n - 1])
                self.assertEqual(sum("次" in r.split("\n")[-1] for r in rows), 1 if n < 4 else 0)
                self.assertTrue(page.locator(".dbar").is_hidden())
            self.assertEqual(page.locator('.bp[data-panel="caffeine"] .p').inner_text(), "水出し 15mg")
            at(4, speaking=False)
            page.wait_for_selector(".dbar button")
            self.inside(page, 4)
            self.apart(page, 4)
            self.assertFalse(page.locator(".toc").is_visible())
            self.assertEqual(page.locator(".dbar .go").count(), 0)
            hub.set(play={**hub.state["play"], "focus": "conclusion", "ask": False, "resume": "caffeine"})  # 途中で目次を押した
            page.wait_for_selector(".dbar .go")
            self.assertIn("途中", page.locator('.toc button[data-to="caffeine"]').inner_text())
            self.assertEqual(page.locator(".bp.gone").count(), 0)  # 済んだパネルの札は、どれも隠れない
            self.apart(page, 4)
            page.set_viewport_size({"width": 1920, "height": 1080})  # 大きい画面では、字も大きく
            page.wait_for_function("parseFloat(getComputedStyle(document.querySelector('.toc button')).fontSize) > 19")
            page.wait_for_selector(".bp.win .bars i.on")  # 広い画面：済んだパネルは、中身の見える小窓
            page.wait_for_timeout(200)
            self.assertEqual(page.locator('.bp[data-panel="caffeine"] .n').inner_text(), "15mg")
            self.assertEqual(page.locator('.bp[data-panel="today"] .rows div.on').inner_text().split(), ["16:05", "飲める"])
            self.assertEqual(page.locator(".bp.gone").count(), 0)
            self.apart(page, 4)
            hub.set(play={**hub.state["play"], "focus": None, "ask": True, "resume": None})  # 広い画面の全体：格子にしない
            page.wait_for_function("!document.querySelector('.bp.now')")
            page.wait_for_timeout(200)
            self.apart(page, 4)
            boxes = [page.locator(".bp").nth(i).bounding_box() for i in range(4)]
            self.assertTrue(all(b["x"] >= 0 and b["x"] + b["width"] <= 1920 and b["y"] + b["height"] <= 1080 for b in boxes), boxes)
            self.assertGreaterEqual(len({(round(b["width"] / 40), round(b["height"] / 40)) for b in boxes}), 3, boxes)  # 大きさがばらばら
            page.set_viewport_size({"width": 1280, "height": 800})
            page.wait_for_function("innerWidth === 1280")
            hub.set(play={**hub.state["play"], "focus": None, "ask": True, "resume": None})
            page.wait_for_function("!document.querySelector('.dbar .go') && !document.querySelector('.bp.now')")
            low = max(b["y"] + b["height"] for b in (page.locator(".bp").nth(i).bounding_box() for i in range(4)))
            self.assertGreater(low, 560)  # 下半分も使う
            # 長い表：光らせる行の前後だけを大きく、全体は小さい一覧で。40行を超えても画面に収まる
            rows = [[str(i), "x"] for i in range(60)]
            long = deck.build(deck.from_json([{"speech": "a", "panel": {"id": "t", "type": "text", "body": "a"}},
                                              {"speech": "b", "highlight": [30], "panel": {"id": "l", "type": "table", "title": "表", "data": {"columns": ["a", "b"], "rows": rows}}}]))
            hub.set(state="speaking", scene={"kind": "table", "data": {}, "index": 1, "total": 2}, deck={"id": 2, "scenes": long},
                    play={"deck": 2, "status": ["done", "now"], "focus": "l", "target": "l", "ask": False})
            page.wait_for_selector(".txc")
            self.assertEqual(page.locator(".txc td:first-child").all_inner_texts(), ["28", "29", "30", "31", "32"])
            self.assertEqual(page.locator(".txc .more").inner_text(), "全60行のうち29〜33行")
            self.assertEqual(page.locator(".pbody.over").count(), 0)
            step = deck.build(deck.from_json([{"speech": "a", "panel": {"id": "t", "type": "text", "body": "a"}},
                                              {"speech": "b", "highlight": 1, "panel": {"id": "s", "type": "timeline", "title": "手順", "data": {"view": "steps", "steps": ["量る", "入れる", "待つ"]}}}]))
            hub.set(deck={"id": 3, "scenes": step}, play={"deck": 3, "status": ["done", "now"], "focus": "s", "target": "s", "ask": False})
            page.wait_for_selector(".bp.now .step.now")
            page.wait_for_function("document.querySelector('.bp.now').z >= 1.2")  # 短い中身は、大きい字で出る
            err = deck.build(deck.from_json([{"speech": "a", "panel": {"id": "t", "type": "text", "body": "a"}},
                                             {"speech": "b", "panel": {"id": "w", "type": "chart", "title": "天気", "data": {"view": "weather", "error": "天気は取得できませんでした", "retry": True}}}]))
            hub.set(deck={"id": 4, "scenes": err}, play={"deck": 4, "status": ["done", "now"], "focus": "w", "target": "w", "ask": False})
            page.wait_for_selector(".bp.now [data-retry]")
            box = page.locator(".bp.now").bounding_box()
            self.assertTrue(box["width"] <= 560 and box["height"] < 240, box)  # うまく出せなかったパネルは小さく
            hub.set(scene=None, deck=None, play=None)
            page.wait_for_function("!document.querySelector('.bp')")
            self.assertEqual(errors, [])
            b.close()


if __name__ == "__main__":
    unittest.main()
