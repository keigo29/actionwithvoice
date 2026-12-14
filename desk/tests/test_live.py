"""カメラモード（Gemini Live）：Mac 側の係（合鍵・最初の設定・メモ・終わりの記録）と、画面からの受け口"""

import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from ray import live
from ray.app import Assistant
from ray.ui import StateHub, serve
from tests.test_ray import FakeBrain, FakeSpeaker, cfg


class FakeResp(io.BytesIO):
    pass


class FakeApi:
    """urlopen の代わり。auth_tokens に合鍵を返す（code を入れると、そのエラー）"""

    def __init__(self, name="auth_tokens/abc", code=None):
        self.name, self.code, self.reqs = name, code, []

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        if self.code:
            raise urllib.error.HTTPError(req.full_url, self.code, "err", {}, None)
        return FakeResp(json.dumps({"name": self.name}).encode())


def live_cfg(tmp, **over):
    c = cfg(cmd_dir=tmp)
    c["gemini"]["api_key"] = "real-key"
    c["live"].update(look_dir=str(Path(tmp) / "looks"), photo_dir=str(Path(tmp) / "photos"),
                     usage_file=str(Path(tmp) / "live-usage.json"),
                     locate_miss_dir=str(Path(tmp) / "locate-miss"), form_history=str(Path(tmp) / "form.jsonl"))  # ~/.ray に書かない
    c["live"].update(over)
    return c


class StartPhraseTest(unittest.TestCase):
    def test_phrases(self):
        for q in ["カメラで見て", "かめらで見て", "かめらモード", "カメラモード", "レイ、カメラつけて", "これ見て", "手元を見てて", "カメラで見てくれる？", "カメラを起動して。"]:
            self.assertTrue(live.START_RE.match(q), q)
        for q in ["カメラの値段を調べて", "これを見てから予定を決めたい", "カメラで見てどう思うか教えて", "見ててくれた？"]:
            self.assertFalse(live.START_RE.match(q), q)  # 普通の頼みは、いつもの Ray へ


class ProtocolTest(unittest.TestCase):
    def test_token_request(self):
        api = FakeApi()
        now = datetime(2026, 12, 3, 1, 0, tzinfo=timezone.utc)
        self.assertEqual(live.create_token("k", urlopen=api, now=now), "auth_tokens/abc")
        req = api.reqs[0]
        self.assertEqual(req.full_url, "https://generativelanguage.googleapis.com/v1alpha/auth_tokens")
        self.assertEqual(req.get_header("X-goog-api-key"), "k")
        body = json.loads(req.data)
        self.assertEqual(body, {"uses": 1, "expireTime": "2026-12-03T01:30:00Z", "newSessionExpireTime": "2026-12-03T01:01:00Z"})

    def test_token_must_look_like_one(self):
        with self.assertRaises(ValueError):
            live.create_token("k", urlopen=FakeApi(name=""))

    def test_ws_url_uses_access_token_on_constrained_v1alpha(self):
        self.assertEqual(live.ws_url("auth_tokens/x"),
                         "wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1alpha."
                         "GenerativeService.BidiGenerateContentConstrained?access_token=auth_tokens/x")

    def test_setup(self):
        with tempfile.TemporaryDirectory() as d:
            s = live.setup_message(live_cfg(d, voice="Kore"), handle="h1")["setup"]
        self.assertEqual(s["model"], "models/gemini-3.1-flash-live-preview")
        self.assertEqual(s["generationConfig"]["responseModalities"], ["AUDIO"])
        self.assertEqual(s["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"], "Kore")
        self.assertEqual(s["generationConfig"]["mediaResolution"], "MEDIA_RESOLUTION_LOW")
        self.assertEqual([f["name"] for f in s["tools"][0]["functionDeclarations"]], ["save_memo", "point_at", "show_steps", "add_todo", "find_object",
                          "look_check", "look_angles", "look_result", "look_compare", "recheck_later", "form_check", "end_session"])
        self.assertIn("point_at", s["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(s["contextWindowCompression"], {"slidingWindow": {}})  # 映像つきでも長く続ける
        self.assertEqual(s["sessionResumption"], {"handle": "h1"})
        self.assertIn("inputAudioTranscription", s)
        self.assertIn("日本語だけ", s["systemInstruction"]["parts"][0]["text"])

    def test_no_tool_reads_cmd(self):
        # 予定や家計を読む道具は渡さない（add_todo は Inbox に書くだけ、find_object は画面側で探すだけ）
        names = [f["name"] for f in live.TOOLS[0]["functionDeclarations"]]
        self.assertEqual(names, ["save_memo", "point_at", "show_steps", "add_todo", "find_object", "end_session"])
        # 予定・クローゼットを渡すのは身だしなみチェックだけ（2026-12-09 に許可）。looks を切れば道具ごと消える
        with tempfile.TemporaryDirectory() as d:
            off = [f["name"] for f in live.tools_for(live_cfg(d, looks=False, form=False))[0]["functionDeclarations"]]
        self.assertEqual(off, names)
        box = live.TOOLS[0]["functionDeclarations"][1]["parameters"]["properties"]["items"]["items"]["properties"]["box_2d"]
        self.assertEqual(box["items"], {"type": "INTEGER"})


class MemoTest(unittest.TestCase):
    def test_note_in_day_folder_with_tags(self):
        with tempfile.TemporaryDirectory() as d:
            now = datetime(2026, 12, 3, 21, 5, tzinfo=live.JST)
            p = live.write_memo(d, "ネジは  短い方から\n締める", now=now)
            live.write_memo(d, "接着剤は5分待つ", now=now)
            self.assertEqual(p, Path(d) / "2026/12/03/カメラで相談.md")
            text = p.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\ntags: [プライベート, カメラ]\n---\n# カメラで相談"))
        self.assertIn("- 21:05 ネジは 短い方から 締める\n", text)
        self.assertIn("- 21:05 接着剤は5分待つ\n", text)


class DeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub, self.sp, self.logs, self.saved = StateHub(), FakeSpeaker(), [], []
        self.api = FakeApi()

    def tearDown(self):
        self.tmp.cleanup()

    def desk(self, **over):
        return live.LiveDesk(live_cfg(self.tmp.name, **over), self.hub, self.sp,
                             log=lambda c, q, a, extra=None: self.logs.append((q, a, extra)),
                             urlopen=self.api, save=lambda p, m: self.saved.append(p), env={})

    def wait_live(self):
        for _ in range(50):
            if (self.hub.state.get("live") or {}).get("on"):
                return
            time.sleep(.02)

    def test_start_says_then_opens(self):
        d = self.desk()
        d.start("カメラで見て")
        self.wait_live()
        self.assertEqual(self.hub.state["live"], {"on": True, "id": 1, "form": False})
        self.assertIn("カメラで見ますね", self.sp.said[0])
        self.assertTrue(d.active)

    def test_no_key(self):
        c = cfg(cmd_dir=self.tmp.name)
        c["gemini"]["api_key"] = ""
        d = live.LiveDesk(c, self.hub, self.sp, env={})
        d.start("カメラで見て")
        self.assertIn("鍵が無い", self.sp.said[0])
        self.assertNotIn("live", self.hub.state)
        self.assertFalse(d.handle("token", {})["ok"])

    def test_token(self):
        r = self.desk().handle("token", {"handle": "h"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["url"].endswith("access_token=auth_tokens/abc"))
        self.assertEqual(r["setup"]["setup"]["sessionResumption"], {"handle": "h"})
        self.assertNotIn("real-key", json.dumps(r))  # 本物の鍵は画面に渡さない
        self.assertEqual((r["fps"], r["idle_sec"], r["max_sec"]), (1, 180, 1800))
        self.assertEqual((r["vision"], r["mirror"]), (False, True))  # 見つける枠の準備が無ければ、枠なし

    def test_token_error(self):
        self.api.code = 403
        r = self.desk().handle("token", {})
        self.assertEqual(r, {"ok": False, "error": "Gemini につながりませんでした"})

    def test_memo(self):
        d = self.desk()
        r = d.handle("memo", {"text": "板は木目に沿って切る"})
        self.assertEqual(r, {"ok": True, "photo": False, "result": "ノートに残しました"})
        time.sleep(.05)
        self.assertEqual(len(self.saved), 1)
        self.assertIn("板は木目に沿って切る", self.saved[0].read_text(encoding="utf-8"))
        self.assertFalse(d.handle("memo", {"text": " "})["ok"])

    def test_end_logs_once_and_goes_idle(self):
        d = self.desk()
        d.start("カメラで見て")
        self.wait_live()
        body = {"id": 1, "reason": "user", "seconds": 95,
                "turns": [{"q": "次はどこを付ける？", "a": "右の板です。"}, {"q": "終わり", "a": "おつかれさまでした。"}]}
        self.assertTrue(d.handle("end", body)["ok"])
        d.handle("end", body)  # 同じ回の2度目は記録しない
        self.assertEqual(len(self.logs), 1)
        q, a, extra = self.logs[0]
        self.assertEqual(q, "次はどこを付ける？\n終わり")
        self.assertEqual(a, "右の板です。\nおつかれさまでした。")
        self.assertEqual(extra["brain"], "gemini-live")
        self.assertEqual((extra["live"]["seconds"], extra["live"]["turns"], extra["live"]["reason"]), (95, 2, "user"))
        self.assertEqual(self.hub.state["live"]["on"], False)
        self.assertEqual(self.hub.state["state"], "idle")
        self.assertFalse(d.active)
        self.assertEqual(len(self.sp.said), 1)  # 自分で終えたときは黙って戻る

    def test_idle_end_says_why(self):
        d = self.desk()
        d.handle("end", {"id": 1, "reason": "idle", "turns": []})
        self.assertIn("しばらく話がなかった", self.sp.said[-1])

    def test_stop_from_mac(self):
        d = self.desk()
        d.start("カメラで見て")
        self.wait_live()
        d.stop("key")
        self.assertEqual(self.hub.state["live"], {"on": False, "id": 1, "reason": "key"})


class VisionFlagTest(DeskTest):
    def test_token_says_vision_ready(self):
        class V:
            status = "ready"
            object_model = "efficientdet_lite2.tflite"
        d = live.LiveDesk(live_cfg(self.tmp.name, mirror=False), self.hub, self.sp, urlopen=self.api, env={}, vision=V())
        r = d.handle("token", {})
        self.assertEqual((r["vision"], r["mirror"], r["vision_model"]), (True, False, "efficientdet_lite2.tflite"))

    def test_token_passes_camera_name(self):
        # Mac で使うカメラの名前（連係カメラの iPhone など）。空なら既定、長すぎる名前は切る
        d = live.LiveDesk(live_cfg(self.tmp.name), self.hub, self.sp, urlopen=self.api, env={})
        self.assertEqual(d.handle("token", {})["camera"], "")
        d = live.LiveDesk(live_cfg(self.tmp.name, camera="iPhone"), self.hub, self.sp, urlopen=self.api, env={})
        self.assertEqual(d.handle("token", {})["camera"], "iPhone")
        d = live.LiveDesk(live_cfg(self.tmp.name, camera="x" * 100), self.hub, self.sp, urlopen=self.api, env={})
        self.assertEqual(len(d.handle("token", {})["camera"]), 60)


class AssistantTest(unittest.TestCase):
    def test_phrase_starts_live_without_brain_and_key_stops_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            hub, sp, b = StateHub(), FakeSpeaker(), FakeBrain(["使わない"])
            a = Assistant(live_cfg(tmp), b, sp, hub, log=lambda *x, **k: None)
            a.live = live.LiveDesk(live_cfg(tmp), hub, sp, log=lambda *x, **k: None, urlopen=FakeApi(), env={})
            a.handle_text("カメラで見て")
            self.assertEqual(b.calls, [])  # 振り分け（頭脳）を通らない
            for _ in range(50):
                if (hub.state.get("live") or {}).get("on"):
                    break
                time.sleep(.02)
            self.assertTrue(a.live.active)
            a.interrupt()  # Ray を呼ぶキー：カメラモードを終えて、いつもの Ray で聞く
            self.assertFalse(a.live.active)
            self.assertEqual(hub.state["live"]["on"], False)
            self.assertEqual(hub.state["state"], "listening")


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.got = []
        self.srv = serve(StateHub(), 0, local={"ask": lambda t: None, "stop": lambda: None,
                                               "live": lambda what, body: self.got.append((what, body)) or {"ok": True, "url": "wss://x"}})
        self.port = self.srv.server_address[1]

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def post(self, path, body, headers):
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=json.dumps(body).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(r, timeout=3) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, {}

    def test_only_this_macs_page(self):
        code, d = self.post("/api/live/token", {"handle": "h"}, {"X-Ray": "1", "Content-Type": "application/json"})
        self.assertEqual((code, d["url"]), (200, "wss://x"))
        self.assertEqual(self.got, [("token", {"handle": "h"})])
        self.assertEqual(self.post("/api/live/token", {}, {})[0], 403)  # 決まったヘッダーが無い
        self.assertEqual(self.post("/api/live/memo", {"text": "a"}, {"X-Ray": "1", "Host": "evil.example"})[0], 403)

    def test_say_returns_audio(self):
        said = []
        srv = serve(StateHub(), 0, local={"ask": lambda t: None, "stop": lambda: None, "live": lambda w, b: {"ok": True},
                                          "live_say": lambda t: said.append(t) or (("audio/mp4", b"m4a") if t else None)})
        try:
            def post(body, h):
                r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/live/say", data=json.dumps(body).encode(),
                                           headers=h, method="POST")
                try:
                    with urllib.request.urlopen(r, timeout=3) as resp:
                        return resp.status, resp.headers["Content-Type"], resp.read()
                except urllib.error.HTTPError as e:
                    return e.code, "", b""
            self.assertEqual(post({"text": "回して。"}, {"X-Ray": "1"}), (200, "audio/mp4", b"m4a"))
            self.assertEqual(post({"text": ""}, {"X-Ray": "1"})[0], 503)
            self.assertEqual(post({"text": "a"}, {})[0], 403)  # この Mac の画面からだけ
            self.assertEqual(said, ["回して。", ""])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_not_on_remote_or_without_live(self):
        srv = serve(StateHub(), 0, local={"ask": lambda t: None, "stop": lambda: None})
        try:
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/live/token", data=b"{}",
                                       headers={"X-Ray": "1"}, method="POST")
            with self.assertRaises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(r, timeout=3)
            self.assertEqual(e.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()


class VoicevoxTest(unittest.TestCase):
    """カメラモードの声を、ふだんの Ray の声（VOICEVOX）にする"""

    class Voice:
        def __init__(self, up=True):
            self.up, self.texts = up, []

        def ready(self):
            return self.up

        def make(self, text):
            self.texts.append(text)
            return "n"

        def get(self, name):
            return ("audio/mp4", b"m4a")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def desk(self, voice, **over):
        return live.LiveDesk(live_cfg(self.tmp.name, **over), StateHub(), FakeSpeaker(),
                             log=lambda *a, **k: None, urlopen=FakeApi(), env={}, voice=voice)

    def test_speaker_follows_tts_engine(self):
        c = live_cfg(self.tmp.name)
        c["tts"]["engine"] = "voicevox"
        self.assertEqual(live.speaker_of(c), "voicevox")
        c["live"]["speaker"] = "gemini"
        self.assertEqual(live.speaker_of(c), "gemini")
        c["tts"]["engine"], c["live"]["speaker"] = "say", ""
        self.assertEqual(live.speaker_of(c), "gemini")

    def test_token_says_which_voice(self):
        for voice, want in ((self.Voice(), "voicevox"), (self.Voice(up=False), "gemini"), (None, "gemini")):
            d = self.desk(voice)
            d.cfg["tts"]["engine"] = "voicevox"
            self.assertEqual(d.handle("token", {})["voice"], want)

    def test_say(self):
        v = self.Voice()
        d = self.desk(v)
        self.assertIsNone(d.say("こんにちは"))  # カメラモードの外では作らない
        d.active = True
        self.assertEqual(d.say("ネジを 右に 回して ください。"), ("audio/mp4", b"m4a"))
        self.assertEqual(v.texts, ["ネジを右に回してください。"])  # 書き起こしの字の間のすきまを詰める
        self.assertIsNone(d.say("  "))


if __name__ == "__main__":
    unittest.main()


class TidyTest(unittest.TestCase):
    def test_spaces(self):
        self.assertEqual(live.tidy("うん 、 そっ から 見え てる よ 。 マジ か ?"), "うん、そっから見えてるよ。マジか?")
        self.assertEqual(live.tidy("MX Master の 名前"), "MX Master の名前")  # 英語との間は残す

    def test_log_is_tidy(self):
        with tempfile.TemporaryDirectory() as tmp:
            logs = []
            d = live.LiveDesk(live_cfg(tmp), StateHub(), FakeSpeaker(), log=lambda c, q, a, extra=None: logs.append((q, a)),
                              urlopen=FakeApi(), env={})
            d.handle("end", {"id": 1, "turns": [{"q": "これ 何 だ と 思う ?", "a": "マウス ですね。"}]})
            self.assertEqual(logs[0], ("これ何だと思う?", "マウスですね。"))


class PromptTest(unittest.TestCase):
    def test_asks_for_honest_feedback(self):
        p = live.setup_message(live_cfg("/tmp"))["setup"]["systemInstruction"]["parts"][0]["text"]
        for word in ("本音", "何を聞かれても", "同意せず", "下着", "外に出てよいか", "具体的"):
            self.assertIn(word, p)
