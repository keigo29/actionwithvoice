"""チャットの Ray（RayChat）：同じ頭・同じ会話を、文字だけで使う"""
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ray import server
from ray.app import Assistant
from ray.talklog import TalkLog
from ray.ui import StateHub, serve, session_value
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

TOKEN = "t" * 20


def get(base, path, data=None, headers=None):
    r = urllib.request.Request(base + path, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(r, timeout=3) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class QuietTest(unittest.TestCase):
    def test_chat_answers_in_text_only_and_keeps_the_conversation(self):
        hub, sp = StateHub(), FakeSpeaker()
        a = Assistant(cfg(), FakeBrain(["一つ目です。", "二つ目です。"]), sp, hub, log=lambda *x, **k: None)
        server.RemoteRay(a)._run("こんにちは", quiet=True)
        self.assertEqual(sp.said, [])                    # 声にしない
        self.assertEqual(hub.state["answer"], "一つ目です。")  # 画面には出る
        self.assertIs(a.speaker, sp)                     # 終わったら、いつもの声に戻す
        server.RemoteRay(a)._run("続けて")
        self.assertEqual(sp.said, ["二つ目です。"])
        self.assertEqual(a.brain.calls[1]["session_id"], "sess")  # 声とチャットで、同じ話の続き

    def test_nested_quiet_restores_the_voice(self):
        sp = FakeSpeaker()
        a = Assistant(cfg(), FakeBrain([]), sp, StateHub(), log=lambda *x, **k: None)
        with a.quietly():
            with a.quietly():
                self.assertIsNot(a.speaker, sp)
            self.assertIsNot(a.speaker, sp)
        self.assertIs(a.speaker, sp)


class ChatPageTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        (d / "index.html").write_text("<html><head></head><body>chat</body></html>")
        (d / "app.js").write_text("1")
        (d / ".secret.js").write_text("x")
        self.talk = TalkLog()
        self.talk.add("🎙 今日の予定は？", "09:00:00")
        self.asked = []

    def tearDown(self):
        self.dir.cleanup()

    def test_desk_ray(self):
        srv = serve(StateHub(), 0, chat=self.dir.name, local={
            "ask": lambda t, quiet=False: self.asked.append((t, quiet)), "stop": lambda: None, "log": self.talk.since})
        base = f"http://localhost:{srv.server_address[1]}"
        try:
            code, body = get(base, "/chat")
            self.assertEqual(code, 200)
            self.assertIn(b"window.RAY_BOOT", body)
            self.assertNotIn(b"RAY_REMOTE", body)
            self.assertEqual(get(base, "/chat/app.js")[0], 200)
            for bad in ("/chat/.secret.js", "/chat/..%2Fx.js", "/chat/nothing.js", "/chat/index.toml"):
                self.assertEqual(get(base, bad)[0], 404, bad)
            h = {"X-Ray": "1", "Content-Type": "application/json"}
            self.assertEqual(get(base, "/api/ask", json.dumps({"text": "やあ", "quiet": True}).encode(), h)[0], 202)
            self.assertEqual(get(base, "/api/ask", json.dumps({"text": "声で", "quiet": "yes"}).encode(), h)[0], 202)
            self.assertEqual(self.asked, [("やあ", True), ("声で", False)])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_missing_clone_says_where_to_set_it(self):
        srv = serve(StateHub(), 0, chat=Path(self.dir.name) / "none", local={"ask": None, "stop": None})
        try:
            code, body = get(f"http://localhost:{srv.server_address[1]}", "/chat")
            self.assertEqual(code, 404)
            self.assertIn("chat_dir".encode(), body)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_phone_ray_needs_login(self):
        srv = serve(StateHub(), 0, chat=self.dir.name, remote={"token": TOKEN, "ask": None, "stop": None, "log": self.talk.since})
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, body = get(base, "/chat")
            self.assertIn("合言葉".encode(), body)
            self.assertIn(b"/chat.webmanifest", body)  # ホーム画面には「Ray チャット」として置ける
            self.assertEqual(get(base, "/api/log")[0], 401)
            self.assertEqual(json.loads(get(base, "/chat.webmanifest")[1])["start_url"], "/chat")
            cookie = {"Cookie": f"ray_session={session_value(TOKEN)}"}
            code, body = get(base, "/chat", headers=cookie)
            self.assertIn(b"window.RAY_REMOTE = true", body)
            self.assertEqual(get(base, "/api/log", headers=cookie)[0], 401)  # 決まったヘッダーも要る
            code, body = get(base, "/api/log?after=0", headers={**cookie, "X-Ray": "1"})
            self.assertEqual(json.loads(body)["items"][0]["text"], "今日の予定は？")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()


class ChatRouteTest(unittest.TestCase):
    """チャットの間だけの振り分け：無料枠をぜんぶ試す・チャット用の書き方・選んだ頭"""

    def setUp(self):
        from ray import local
        self.local = local
        local.STYLE.chat = True

    def tearDown(self):
        self.local.STYLE.chat = False

    def test_chat_tries_every_free_tier_before_claude(self):
        from tests.test_freetier import FakeGeminiHttp, FakeHttp, hybrid
        http = FakeHttp({"groq": [500], "mistral": [500], "cloudflare": [["クラウドフレアです。"]]})
        h, claude = hybrid(FakeGeminiHttp([503]), http)
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual(res.by, "cloudflare")  # 声なら2段で Claude（test_voice_answers_try_at_most_two_tiers）
        self.assertEqual(claude.calls, [])
        system = http.calls[0][1]["messages"][0]["content"]
        self.assertIn("チャットの画面", system)
        self.assertNotIn("読み上げられます", system)
        self.assertNotIn("@画面", system.split("書き方")[0])

    def test_pick_claude_skips_free_tiers(self):
        from tests.test_freetier import FakeGeminiHttp, FakeHttp, hybrid
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http)
        h.pick = "claude"
        self.assertEqual(h.ask("フランスの首都は？", lambda t: None).by, "claude")
        self.assertEqual(http.calls, [])
        self.assertIn("チャットの画面から", claude.calls[0]["text"] if isinstance(claude.calls[0], dict) else str(claude.calls[0]))

    def test_pick_gemini_goes_first(self):
        from tests.test_freetier import FakeGeminiHttp, FakeHttp, hybrid
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["パリです。"]]), http)
        h.pick = "gemini"
        self.assertEqual(h.ask("フランスの首都は？", lambda t: None).by, "gemini")
        self.assertEqual(http.calls, [])
        self.assertEqual(h.pick_note, "")

    def test_picked_outside_never_gets_private_talk(self):
        from tests.test_freetier import FakeGeminiHttp, FakeHttp, cfg, hybrid, training
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http, c=training(cfg(), "groq"))
        h.pick = "groq"
        res = h.ask("今月の家計の残高は？", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(http.calls, [])
        self.assertIn("いつもの振り分け", h.pick_note)

    def test_picked_safe_tier_reads_records_first(self):
        """学習しない段（既定の Groq）を選んでいれば、記録の質問も、記録を渡して先に聞く"""
        from tests.test_freetier import FakeGeminiHttp, FakeHttp, hybrid
        http = FakeHttp({"groq": [["予定は1件です。"]], "cloudflare": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http)
        h.pick = "groq"
        self.assertEqual(h.ask("今日の予定は？", lambda t: None).by, "groq")
        self.assertEqual([c[0] for c in http.calls], ["groq"])
        self.assertEqual(h.pick_note, "")

    def test_choices(self):
        from tests.test_freetier import FakeGeminiHttp, FakeHttp, cfg, hybrid, training
        h, _ = hybrid(FakeGeminiHttp([]), FakeHttp({}))
        ids = [c["id"] for c in h.choices()]
        self.assertEqual(ids, ["auto", "groq", "gemini", "chatgpt", "claude"])

    def test_voice_is_unchanged_outside_chat(self):
        self.local.STYLE.chat = False
        self.assertIn("読み上げ", self.local.for_chat(self.local.GEMINI_PROMPT))
        self.assertEqual(self.local.speak_rules(), self.local.SPEAK_RULES)


class AnswerLineTest(unittest.TestCase):
    def test_full_answer_with_brain_reaches_the_chat(self):
        import contextlib
        import io
        from ray.talklog import parse
        out = io.StringIO()
        a = Assistant(cfg(), FakeBrain(["一行目です。\n- 二行目"]), FakeSpeaker(), StateHub(), log=lambda *x, **k: None)
        with contextlib.redirect_stdout(out):
            with a.chatting(quiet=True, pick="claude"):
                a.handle_text("教えて")
        line = next(ln for ln in out.getvalue().splitlines() if ln.startswith("💬"))
        item = parse(line)
        self.assertEqual(item["kind"], "answer")
        self.assertIn("- 二行目", item["text"])
        from ray import local
        self.assertFalse(local.STYLE.chat)  # 終わったら声の書き方に戻す


class ChatsTest(unittest.TestCase):
    """RayChat のチャット（ChatGPT のように話ごとに分ける）"""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        from ray.chats import Chats
        self.chats = Chats(Path(self.dir.name) / "chats")

    def tearDown(self):
        self.dir.cleanup()

    def test_store(self):
        c = self.chats.create()
        self.assertEqual(c["title"], "新しいチャット")
        self.chats.add(c["id"], "you", "添付画像を確認して、質問に答えてください。画像の場所：/x.png。質問：この花の名前は？")
        self.chats.add(c["id"], "ray", "ツバキです。", state={"session_id": "s1"}, by="gemini", note="")
        got = self.chats.get(c["id"])
        self.assertEqual(got["title"], "この花の名前は？")  # 最初の頼みが題になる
        self.assertEqual([m["role"] for m in got["messages"]], ["you", "ray"])
        self.assertEqual(got["messages"][1]["by"], "gemini")
        self.assertNotIn("note", got["messages"][1])
        self.assertEqual(self.chats.state(c["id"]), {"session_id": "s1"})
        self.assertTrue(self.chats.rename(c["id"], "花"))
        self.assertEqual(self.chats.list()[0]["title"], "花")
        self.assertIsNone(self.chats.get("../../etc"))
        self.assertTrue(self.chats.delete(c["id"]))
        self.assertEqual(self.chats.list(), [])

    def test_each_chat_keeps_its_own_conversation(self):
        hub, sp = StateHub(), FakeSpeaker()
        b = FakeBrain(["一つ目。", "二つ目。", "三つ目。", "四つ目。"])
        a = Assistant(cfg(), b, sp, hub, log=lambda *x, **k: None)
        ray = server.RemoteRay(a)
        ray.chats = self.chats
        x, y = self.chats.create()["id"], self.chats.create()["id"]
        ray._run("声の話", quiet=False)                     # 声の Ray の会話
        ray._run("Xの話", quiet=True, chat=True, thread=x)  # 新しいチャット：前の会話を持ち込まない
        self.assertIsNone(b.calls[1]["session_id"])
        ray._run("Xの続き", quiet=True, chat=True, thread=x)
        self.assertEqual(b.calls[2]["session_id"], "sess")  # 同じチャットの続き
        ray._run("Yの話", quiet=True, chat=True, thread=y)
        self.assertIsNone(b.calls[3]["session_id"])
        self.assertEqual(a.session_id, "sess")              # 声の Ray の会話の続きは、そのまま
        msgs = self.chats.get(x)["messages"]
        self.assertEqual([(m["role"], m["text"]) for m in msgs],
                         [("you", "Xの話"), ("ray", "二つ目。"), ("you", "Xの続き"), ("ray", "三つ目。")])
        self.assertEqual(sp.said, ["一つ目。"])             # チャットは声にしない
        self.assertEqual(hub.state["thread"], "")

    def test_api(self):
        srv = serve(StateHub(), 0, local={"ask": lambda *a, **k: None, "stop": None, "chats": self.chats})
        base = f"http://localhost:{srv.server_address[1]}"
        h = {"X-Ray": "1", "Content-Type": "application/json"}
        try:
            code, body = get(base, "/api/chats", b"{}", h)
            cid = json.loads(body)["id"]
            self.assertEqual(json.loads(get(base, "/api/chats", headers=h)[1])["chats"][0]["id"], cid)
            self.assertEqual(get(base, f"/api/chats/{cid}/rename", json.dumps({"title": "買い物"}).encode(), h)[0], 200)
            self.assertEqual(json.loads(get(base, f"/api/chats/{cid}", headers=h)[1])["title"], "買い物")
            self.assertEqual(get(base, "/api/chats/xyz", headers=h)[0], 404)
            self.assertEqual(get(base, "/api/chats")[0], 403)  # 決まったヘッダーが要る
            self.assertEqual(get(base, "/api/ask", json.dumps({"text": "a", "chat": True, "thread": "../x"}).encode(), h)[0], 400)
            self.assertEqual(get(base, f"/api/chats/{cid}/delete", b"{}", h)[0], 200)
            self.assertEqual(get(base, f"/api/chats/{cid}", headers=h)[0], 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_phone_can_add_icon_before_login(self):
        srv = serve(StateHub(), 0, chat=self.dir.name, remote={"token": TOKEN, "ask": None, "stop": None, "chats": self.chats})
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            code, body = get(base, "/chat/icon-512.png")  # RayChat のアイコンが無ければ Ray のアイコン
            self.assertEqual((code, body[:4]), (200, b"\x89PNG"))
            self.assertEqual(get(base, "/api/chats", headers={"X-Ray": "1"})[0], 401)
            m = json.loads(get(base, "/chat.webmanifest")[1])
            self.assertIn("/chat/icon-512.png", m["icons"][-1]["src"])
        finally:
            srv.shutdown()
            srv.server_close()
