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
