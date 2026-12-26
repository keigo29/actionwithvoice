import contextlib
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ray import server
from ray.app import Assistant
from ray.ui import StateHub, serve, session_value
from tests.test_ray import FakeBrain, cfg

TOKEN = "t" * 20


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class RemoteSpeakerTest(unittest.TestCase):
    def test_sentence_carries_its_scene_and_stop_cuts(self):
        hub = StateHub()
        sp = server.RemoteSpeaker(hub)
        sp.say("一つ目。", on_start=lambda: hub.set(scene={"kind": "todos"}))
        self.assertEqual(hub.state["utter"], {"id": 1, "text": "一つ目。", "scene": {"kind": "todos"}})
        sp.say("", on_start=lambda: hub.set(scene={"kind": "habits"}))  # 声のない場面：画面だけ変える
        self.assertEqual(hub.state["utter"]["id"], 1)
        sp.stop()
        self.assertEqual(hub.state["cut"], 1)
        self.assertTrue(sp.wait())

    def test_answer_goes_to_phone_not_speaker(self):
        hub = StateHub()
        a = Assistant(cfg(), FakeBrain(["@画面 todos\n今日のやることです。"]), server.RemoteSpeaker(hub), hub,
                      log=lambda *x, **k: None)
        server.RemoteRay(a)._run("やることは？")
        self.assertEqual(hub.state["utter"]["text"], "今日のやることです。")
        self.assertEqual(hub.state["utter"]["scene"]["kind"], "todos")
        self.assertEqual(hub.state["state"], "idle")
        self.assertFalse(a.busy.is_set())


def voice(synth, up=lambda c: True, popen=lambda *a, **k: None):
    c = cfg()
    c["tts"]["echo"] = {"enabled": False}
    return server.VoiceMaker(c, synth=synth, up=up, popen=popen, which=lambda n: None)


class VoiceMakerTest(unittest.TestCase):
    def test_sentence_carries_its_voice(self):
        def synth(text, path, c):
            Path(path).write_bytes(b"RIFF" + text.encode())
            return True
        hub, v = StateHub(), voice(synth)
        server.RemoteSpeaker(hub, v).say("はい。")
        name = hub.state["utter"]["audio"].rsplit("/", 1)[1]
        self.assertEqual(v.get(name), ("audio/wav", b"RIFF" + "はい。".encode()))
        self.assertIsNone(v.get("ない"))

    def test_falls_back_when_voicevox_fails_or_is_down(self):
        def broken(*a):
            raise OSError("だめ")
        v = voice(broken)
        self.assertIsNone(v.get(v.make("はい。")))
        v = voice(broken, up=lambda c: False)
        self.assertIsNone(v.get(v.make("はい。")))

    def test_cancel_drops_waiting_voices(self):
        go, made = threading.Event(), []

        def slow(text, path, c):
            go.wait(3)
            made.append(text)
            return False
        v = voice(slow)
        a, b = v.make("1"), v.make("2")
        time.sleep(0.2)
        v.cancel()
        go.set()
        self.assertIsNone(v.get(a))
        self.assertIsNone(v.get(b))
        self.assertEqual(made, ["1"])


class AudioHttpTest(unittest.TestCase):
    def test_voice_and_sounds_need_login(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "ack.wav"
            f.write_bytes(b"RIFFack")
            srv = serve(StateHub(), 0, remote={
                "token": TOKEN, "ask": None, "stop": None, "sfx": {"ack": f}.get,
                "voice": {"a": ("audio/mp4", b"voice")}.get})
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                def get(path, login=True):
                    r = urllib.request.Request(base + path, headers={"Cookie": f"ray_session={session_value(TOKEN)}"} if login else {})
                    try:
                        with urllib.request.urlopen(r, timeout=3) as x:
                            return x.status, x.read()
                    except urllib.error.HTTPError as e:
                        return e.code, b""
                self.assertEqual(get("/voice/a"), (200, b"voice"))
                self.assertEqual(get("/sfx/ack"), (200, b"RIFFack"))
                for path in ("/voice/a", "/sfx/ack"):
                    self.assertEqual(get(path, login=False)[0], 401)
                for path in ("/voice/x", "/sfx/..%2f..%2fconfig.toml", "/sfx/../../config.toml"):
                    self.assertEqual(get(path)[0], 404)
            finally:
                srv.shutdown()
                srv.server_close()


class AppTest(unittest.TestCase):
    def test_home_screen_files_open_without_login(self):
        srv = serve(StateHub(), 0, remote={"token": TOKEN, "ask": None, "stop": None})
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with urllib.request.urlopen(base + "/manifest.webmanifest", timeout=3) as r:
                m = json.loads(r.read())
            self.assertEqual((m["display"], m["scope"], m["start_url"]), ("standalone", "/", "/"))
            for icon in m["icons"]:
                with urllib.request.urlopen(base + icon["src"], timeout=3) as r:
                    self.assertTrue(r.read().startswith(b"\x89PNG"))
            with urllib.request.urlopen(base + "/login", timeout=3) as r:
                self.assertIn(b"manifest.webmanifest", r.read())
        finally:
            srv.shutdown()
            srv.server_close()


class HttpTest(unittest.TestCase):
    def test_phone_failure_is_logged(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.req("/api/diag", data="mic record: NotAllowedError\n声".encode(), headers={"X-Ray": "1"})[0], 202)
        self.assertEqual(out.getvalue(), "📱 mic record: NotAllowedError??\n")
        self.assertEqual(self.req("/api/diag", data=b"x", headers={"X-Ray": "1"}, cookie=False)[0], 401)

    def test_recorded_voice(self):
        heard = []
        srv = serve(StateHub(), 0, remote={"token": TOKEN, "ask": None, "stop": None, "audio": heard.append})
        base, self.base = self.base, f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            self.assertEqual(self.req("/api/audio", data=b"\0\0" * 70000, headers={"X-Ray": "1"})[0], 202)
            self.assertEqual(self.req("/api/audio", data=b"\0", headers={"X-Ray": "1"})[0], 400)
            self.assertEqual(self.req("/api/audio", data=b"\0\0")[0], 401)
            self.assertEqual(self.req("/api/audio", data=b"\0\0", headers={"X-Ray": "1"}, cookie=False)[0], 401)
            self.assertEqual([len(x) for x in heard], [140000])
        finally:
            self.base = base
            srv.shutdown()
            srv.server_close()

    def test_phone_wake_audio(self):
        heard = []
        srv = serve(StateHub(), 0, remote={"token": TOKEN, "ask": None, "stop": None, "wake": heard.append})
        base, self.base = self.base, f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            self.assertIn(b"window.RAY_WAKE = true", self.req("/")[2])
            self.assertEqual(self.req("/api/wake", data=b"\0\0" * 4000, headers={"X-Ray": "1"})[0], 202)
            self.assertEqual(self.req("/api/wake", data=b"\0", headers={"X-Ray": "1"})[0], 400)
            self.assertEqual(self.req("/api/wake", data=b"\0\0", headers={"X-Ray": "1"}, cookie=False)[0], 401)
            self.assertEqual([len(x) for x in heard], [8000])
        finally:
            self.base = base
            srv.shutdown()
            srv.server_close()
        self.assertIn(b"window.RAY_WAKE = false", self.req("/")[2])  # 呼び名を使えないサーバー
        self.assertEqual(self.req("/api/wake", data=b"\0\0", headers={"X-Ray": "1"})[0], 404)

    def setUp(self):
        self.asked, self.stopped = [], []
        self.srv = serve(StateHub(), 0, remote={"token": TOKEN, "ask": self.asked.append, "stop": lambda: self.stopped.append(1)})
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.cookie = f"ray_session={session_value(TOKEN)}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def req(self, path, data=None, headers=None, cookie=True):
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = self.cookie
        r = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if data is not None else "GET")
        try:
            with urllib.request.build_opener(NoRedirect).open(r, timeout=3) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_page_needs_login(self):
        code, h, body = self.req("/", cookie=False)  # 別のアドレスへは移らない（ホーム画面のアプリで枠が出ないように）
        self.assertEqual(code, 200)
        self.assertIn("合言葉".encode(), body)
        self.assertNotIn(b"window.RAY_REMOTE", body)
        self.assertIn(b"window.RAY_REMOTE", self.req("/login")[2])  # /login を追加した人も、そのまま使える
        for path in ("/events", "/vendor/diagram-draw.js", "/shot/a.png"):
            self.assertEqual(self.req(path, cookie=False)[0], 401, path)
        code, _, body = self.req("/")
        self.assertEqual(code, 200)
        self.assertIn(b"window.RAY_REMOTE = true", body)

    def test_login(self):
        t0 = time.monotonic()
        code, _, body = self.req("/login", data=b"token=wrong", cookie=False)
        self.assertEqual(code, 401)
        self.assertIn("合言葉が違います", body.decode())
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)  # 総当たりを遅くする
        code, h, _ = self.req("/login", data=f"token={TOKEN}".encode(), cookie=False)
        self.assertEqual(code, 303)
        self.assertIn(session_value(TOKEN), h["Set-Cookie"])
        self.assertNotIn(TOKEN, h["Set-Cookie"])  # 合言葉そのものは cookie に入れない
        self.assertIn("HttpOnly", h["Set-Cookie"])
        self.assertIn("SameSite=Strict", h["Set-Cookie"])

    def test_location_is_coarse_before_it_reaches_ray(self):
        body = json.dumps({"text": "近くのラーメン（現在地の緯度35.4437081、経度139.6380264）"}).encode()
        self.assertEqual(self.req("/api/ask", data=body, headers={"X-Ray": "1"})[0], 202)
        self.assertEqual(self.asked, ["近くのラーメン（現在地の緯度35.44、経度139.64）"])

    def test_ask_and_stop(self):
        body = json.dumps({"text": "今日の予定は？"}).encode()
        self.assertEqual(self.req("/api/ask", data=body, headers={"X-Ray": "1"})[0], 202)
        self.assertEqual(self.asked, ["今日の予定は？"])
        self.assertEqual(self.req("/api/ask", data=body)[0], 401)                              # 決まったヘッダーが無い
        self.assertEqual(self.req("/api/ask", data=body, headers={"X-Ray": "1"}, cookie=False)[0], 401)  # ログインしていない
        self.assertEqual(self.req("/api/ask", data=b'{"text": " "}', headers={"X-Ray": "1"})[0], 400)
        self.assertEqual(self.req("/api/stop", data=b"{}", headers={"X-Ray": "1"})[0], 202)
        self.assertEqual(self.stopped, [1])
        self.assertEqual(len(self.asked), 1)

    def test_desk_ray_is_unchanged(self):
        srv = serve(StateHub(), 0)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{srv.server_address[1]}/", timeout=3) as r:
                body = r.read()
            self.assertNotIn(b"window.RAY_REMOTE = true", body)
        finally:
            srv.shutdown()
            srv.server_close()


class StartTest(unittest.TestCase):
    def test_refuses_short_token(self):
        c = cfg()
        c["server"]["token"] = "short"
        with self.assertRaises(SystemExit):
            server.run(c)


if __name__ == "__main__":
    unittest.main()


class ServerSelfImproveTest(unittest.TestCase):
    def test_iphone_can_edit_ray_unless_turned_off(self):
        # iPhone のチャットからも Ray のコードを直せる（2026-12-06）。[server] self_improve = false で元どおり切れる
        from ray import brain
        c = cfg()
        server.limit_self_improve(c)
        self.assertIsNotNone(brain.self_dir(c))
        c["server"]["self_improve"] = False
        server.limit_self_improve(c)
        self.assertIsNone(brain.self_dir(c))
        self.assertEqual(brain.code_dirs(c), [])  # チャットの画面のフォルダも書かせない
