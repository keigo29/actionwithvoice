"""自作のカメラモード（[live] engine = "ray"）：Gemini Live を使わず、Whisper ＋ 写真1枚 ＋ ふつうの画像AI で答える"""

import io
import json
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from ray import live, ownlive
from ray.ui import StateHub, serve
from tests.test_live import live_cfg
from tests.test_ray import FakeSpeaker


class Resp(io.BytesIO):
    pass


class FakeAI:
    """urlopen の代わり。answers を順に返し、送られた中身を bodies に残す"""

    def __init__(self, *answers, code=None):
        self.answers, self.code, self.reqs, self.bodies = list(answers), code, [], []

    def __call__(self, req, timeout=None):
        self.reqs.append(req)
        self.bodies.append(json.loads(req.data) if req.data else None)
        if self.code:
            raise urllib.error.HTTPError(req.full_url, self.code, "err", {}, io.BytesIO(b"{}"))
        return Resp(json.dumps(self.answers.pop(0)).encode())


def gem(*parts):
    return {"candidates": [{"content": {"role": "model", "parts": list(parts)}}]}


def own_cfg(tmp, **own):
    c = live_cfg(tmp, engine="ray")
    c["live"]["own"].update(own)
    return c


class EngineTest(unittest.TestCase):
    def test_engine_names(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(live.engine_of(live_cfg(d)), "gemini_live")  # 既定は今までどおり
            for e in ("ray", "own", "self", "RAY"):
                self.assertEqual(live.engine_of(live_cfg(d, engine=e)), "ray")

    def test_model_and_key_follow_gemini(self):
        with tempfile.TemporaryDirectory() as d:
            c = own_cfg(d)
            c["gemini"]["model"] = "gemini-flash-lite-latest"
            self.assertEqual(ownlive.model_of(c), "gemini-flash-lite-latest")
            self.assertEqual(ownlive.key_of(c, {}), "real-key")
            self.assertEqual(ownlive.missing(c, {}), "")

    def test_openai_needs_url_model_and_key(self):
        with tempfile.TemporaryDirectory() as d:
            c = own_cfg(d, provider="openai")
            self.assertIn("url と model", ownlive.missing(c, {}))
            c = own_cfg(d, provider="openai", url="https://api.groq.com/openai/v1/chat/completions", model="m", key_env="GROQ_API_KEY")
            self.assertIn("鍵", ownlive.missing(c, {}))
            self.assertEqual(ownlive.missing(c, {"GROQ_API_KEY": "k"}), "")


class GeminiChatTest(unittest.TestCase):
    def chat(self, ai, **own):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        c = own_cfg(self.tmp.name, **own)
        return ownlive.OwnChat(c, live.prompt_for(c), live.tools_for(c), urlopen=ai, env={})

    def test_text_and_photo_go_to_generate_content(self):
        ai = FakeAI(gem({"text": "ネジは右から締めます。"}))
        r = self.chat(ai, model="gemini-flash-latest").user("どこから締める？", ["data:image/jpeg;base64,QUJD"])
        self.assertEqual(r, {"ok": True, "text": "ネジは右から締めます。", "calls": []})
        req, body = ai.reqs[0], ai.bodies[0]
        self.assertTrue(req.full_url.endswith("/v1beta/models/gemini-flash-latest:generateContent"))
        self.assertEqual(req.get_header("X-goog-api-key"), "real-key")
        self.assertEqual(body["contents"][0]["parts"], [{"text": "どこから締める？"},
                                                       {"inlineData": {"mimeType": "image/jpeg", "data": "QUJD"}}])
        self.assertIn("映像が1枚だけ", body["systemInstruction"]["parts"][0]["text"])  # 自作のモードだと分かるように
        names = [f["name"] for f in body["tools"][0]["functionDeclarations"]]
        self.assertIn("point_at", names)  # 道具は Gemini Live と同じもの

    def test_tool_round_trip_keeps_raw_parts(self):
        call = {"functionCall": {"name": "point_at", "args": {"items": [{"label": "ネジ", "box_2d": [1, 2, 3, 4]}]}},
                "thoughtSignature": "sig"}
        ai = FakeAI(gem({"text": "ここです。"}, call), gem({"text": "枠で示しました。"}))
        ch = self.chat(ai)
        r = ch.user("ネジはどれ？", ["QUJD"])
        self.assertEqual(r["text"], "ここです。")
        self.assertEqual(r["calls"], [{"id": "c1", "name": "point_at", "args": call["functionCall"]["args"]}])
        r2 = ch.tool([{"id": "c1", "name": "point_at", "response": {"result": "1個を枠で示しました"}}])
        self.assertEqual(r2, {"ok": True, "text": "枠で示しました。", "calls": []})
        contents = ai.bodies[1]["contents"]
        self.assertEqual(contents[1]["parts"][1]["thoughtSignature"], "sig")  # Gemini の返事はそのまま返す
        self.assertEqual(contents[2]["parts"], [{"functionResponse": {"name": "point_at", "response": {"result": "1個を枠で示しました"}}}])

    def test_only_latest_photo_is_sent(self):
        ai = FakeAI(gem({"text": "a"}), gem({"text": "b"}))
        ch = self.chat(ai)
        ch.user("1回目", ["OLD"])
        ch.user("2回目", ["NEW"])
        parts = [p for c in ai.bodies[1]["contents"] for p in c["parts"]]
        datas = [p["inlineData"]["data"] for p in parts if "inlineData" in p]
        self.assertEqual(datas, ["NEW"])
        self.assertIn("映像は省きました", ai.bodies[1]["contents"][0]["parts"][0]["text"])

    def test_old_turns_are_dropped(self):
        ai = FakeAI(*[gem({"text": str(i)}) for i in range(4)])
        ch = self.chat(ai, turns=2)
        for i in range(4):
            ch.user(f"話{i}")
        texts = [c["parts"][0].get("text") for c in ai.bodies[-1]["contents"]]
        self.assertEqual(texts, ["話2", "2", "話3"])

    def test_talking_over_a_tool_closes_it(self):
        call = {"functionCall": {"name": "show_steps", "args": {"steps": ["a"]}}}
        ai = FakeAI(gem(call), gem({"text": "はい。"}))
        ch = self.chat(ai)
        ch.user("手順を出して")
        ch.user("やっぱりいい")  # 道具の答えを待たずに話しかけた
        roles = [(c["role"], list(c["parts"][0])[0]) for c in ai.bodies[1]["contents"]]
        self.assertEqual(roles, [("user", "text"), ("model", "functionCall"), ("user", "functionResponse"), ("user", "text")])
        self.assertEqual(ch.tool([{"id": "c1", "name": "show_steps", "response": {}}]), {"ok": True, "text": "", "calls": []})

    def test_too_many_tool_rounds_turn_tools_off(self):
        call = gem({"functionCall": {"name": "point_at", "args": {"items": []}}})
        ai = FakeAI(*([call] * (ownlive.MAX_TOOL_ROUNDS + 1)))
        ch = self.chat(ai)
        r = ch.user("どこ？")
        for _ in range(ownlive.MAX_TOOL_ROUNDS):
            r = ch.tool([{"id": c["id"], "name": c["name"], "response": {"error": "x"}} for c in r["calls"]])
        self.assertEqual(ai.bodies[-1]["toolConfig"], {"functionCallingConfig": {"mode": "NONE"}})
        self.assertNotIn("toolConfig", ai.bodies[-2])

    def test_errors_do_not_raise(self):
        self.assertEqual(self.chat(FakeAI(code=429)).user("a")["error"], "上限に当たりました。少し待ってください")
        self.assertFalse(self.chat(FakeAI({"candidates": []})).user("a")["ok"])
        self.assertFalse(self.chat(FakeAI()).user("")["ok"])


class OpenAIChatTest(unittest.TestCase):
    def test_body_and_tool_calls(self):
        ans1 = {"choices": [{"message": {"content": "", "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "save_memo", "arguments": "{\"text\": \"右から締める\"}"}}]}}]}
        ans2 = {"choices": [{"message": {"content": "残しました。"}}]}
        ai = FakeAI(ans1, ans2)
        with tempfile.TemporaryDirectory() as d:
            c = own_cfg(d, provider="openai", url="https://example.test/v1/chat/completions", model="vision-m", key_env="K")
            ch = ownlive.OwnChat(c, "指示", live.tools_for(c), urlopen=ai, env={"K": "sk"})
            r = ch.user("メモして", ["QUJD"])
            self.assertEqual(r["calls"], [{"id": "t1", "name": "save_memo", "args": {"text": "右から締める"}}])
            self.assertEqual(ch.tool([{"id": "t1", "name": "save_memo", "response": {"result": "ok"}}])["text"], "残しました。")
        req, b = ai.reqs[1], ai.bodies[1]
        self.assertEqual(req.get_header("Authorization"), "Bearer sk")
        self.assertEqual(b["model"], "vision-m")
        self.assertEqual(b["messages"][1]["content"][1], {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}})
        self.assertEqual(b["messages"][2]["tool_calls"][0]["function"]["name"], "save_memo")
        self.assertEqual(b["messages"][3], {"role": "tool", "tool_call_id": "t1", "content": "{\"result\": \"ok\"}"})
        fn = next(t["function"] for t in b["tools"] if t["function"]["name"] == "point_at")
        self.assertEqual(fn["parameters"]["type"], "object")
        self.assertEqual(fn["parameters"]["properties"]["items"]["items"]["properties"]["box_2d"]["items"], {"type": "integer"})


class DeskTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.hub, self.sp, self.heard = StateHub(), FakeSpeaker(), []

    def tearDown(self):
        self.tmp.cleanup()

    def desk(self, ai=None, transcribe=True, **own):
        def tr(wav, cfg):
            self.heard.append(wav)
            return "ネジ は どこ ？"
        return live.LiveDesk(own_cfg(self.tmp.name, **own), self.hub, self.sp, log=lambda *a, **k: None,
                             urlopen=ai or FakeAI(), save=lambda p, m: None, env={}, transcribe=tr if transcribe else None)

    def start(self, d):
        d.start("カメラで見て")
        for _ in range(50):
            if (self.hub.state.get("live") or {}).get("on"):
                return
            time.sleep(.02)

    def test_needs_transcribe(self):
        self.assertIn("声を文字に", self.desk(transcribe=False).available())
        self.assertEqual(self.desk().available(), "")

    def test_token_makes_no_gemini_live_token(self):
        ai = FakeAI()
        d = self.desk(ai)
        r = d.handle("token", {})
        self.assertTrue(r["ok"])
        self.assertEqual((r["engine"], r["url"], r["setup"], r["voice"]), ("ray", "", None, "browser"))
        self.assertEqual(ai.reqs, [])  # 合鍵を作りに行かない
        self.assertIsNotNone(d.own)

    def test_hear_then_turn(self):
        ai = FakeAI(gem({"text": "右の箱の中です。"}))
        d = self.desk(ai)
        self.start(d)
        d.handle("token", {})
        self.assertEqual(d.hear(b"\x00\x00" * 8000), {"ok": True, "text": "ネジはどこ？"})
        self.assertEqual(d.hear(b"\x00\x00" * 100), {"ok": True, "text": ""})  # 短すぎる音
        self.assertEqual(len(self.heard), 1)
        r = d.handle("turn", {"text": "ネジはどこ？", "images": ["QUJD"]})
        self.assertEqual(r["text"], "右の箱の中です。")
        d.handle("end", {"id": d.id, "turns": [], "reason": "user"})
        self.assertIsNone(d.own)
        self.assertFalse(d.handle("turn", {"text": "まだ？"})["ok"])

    def test_not_active(self):
        d = self.desk()
        self.assertFalse(d.hear(b"\x00\x00" * 8000)["ok"])
        self.assertFalse(d.handle("turn", {"text": "a"})["ok"])


class HttpTest(unittest.TestCase):
    def test_hear_takes_raw_pcm(self):
        got = []
        srv = serve(StateHub(), 0, local={"ask": lambda t: None, "stop": lambda: None, "live": lambda w, b: {"ok": True},
                                          "live_hear": lambda pcm: got.append(len(pcm)) or {"ok": True, "text": "はい"}})
        try:
            def post(data, h):
                r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/live/hear", data=data, headers=h, method="POST")
                try:
                    with urllib.request.urlopen(r, timeout=3) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as e:
                    return e.code, {}
            self.assertEqual(post(b"\x00\x00" * 10, {"X-Ray": "1"}), (200, {"ok": True, "text": "はい"}))
            self.assertEqual(post(b"\x00" * 3, {"X-Ray": "1"})[0], 400)  # 16ビットになっていない
            self.assertEqual(post(b"\x00\x00", {})[0], 403)  # この Mac の画面からだけ
            self.assertEqual(got, [20])
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
