"""自作のカメラモード：Gemini Live を使わずに、手元を見て答える（[live] engine = "ray"）

Gemini Live（声と映像を流しっぱなしにする方式）の代わりに、Ray のいつもの部品を組み合わせる。
- 聞く：画面（ブラウザ）が、話し始めと話し終わりを音の大きさで見分け、1回分の声を Mac に送る → Mac の Whisper で文字に
- 見る：話し終わったときの映像を1枚だけ添える（流しっぱなしにしない）
- 考える：ふつうの画像AI（Gemini の generateContent か、OpenAI 互換の chat/completions。[live.own] で選ぶ）
- 話す：VOICEVOX（ふだんの Ray の声）。画面が鳴らすので、こだま消しが効く
- 道具（point_at・save_memo・身だしなみチェックなど）は Gemini Live のときと同じものを、同じ形で使う

よいところ：時間の上限がない・料金が安い・AI を入れかえられる。
苦手なところ：返事が1〜3秒遅い・話の途中で割りこめない・黙って見張り続けるのは苦手。
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request

API = "https://generativelanguage.googleapis.com"

OWN_PROMPT = """
（このモードについて）持ち主が話し終えるたびに、聞き取った言葉の文字と、そのときの映像が1枚だけ届きます（動画ではありません）。
聞き取りの文字には、聞きまちがいがあることがあります。意味が通らないときは、見えている物から考えるか、短く聞き返してください。
返事はそのまま声で読み上げます。記号・箇条書き・絵文字は使わず、話し言葉で答えてください。"""

MAX_TOOL_ROUNDS = 4   # 1回の話しかけで、道具を続けて使ってよい回数（使いすぎて止まらないように）
MAX_TEXT = 2000       # 1回に送る文字の上限
MAX_IMAGES = 3        # 1回に送る写真の上限


def own_cfg(cfg: dict) -> dict:
    """[live.own] の設定（無ければ既定）"""
    c = dict(cfg.get("live", {}).get("own") or {})
    c.setdefault("provider", "gemini")
    c.setdefault("model", "")
    c.setdefault("url", "")
    c.setdefault("key_env", "")
    c.setdefault("api_key", "")
    c.setdefault("turns", 8)
    c.setdefault("timeout", 30)
    c.setdefault("temperature", 0.4)
    return c


def model_of(cfg: dict) -> str:
    """使うモデル。空なら [gemini] の model（Gemini のとき）"""
    c = own_cfg(cfg)
    if c["model"]:
        return c["model"]
    return (cfg.get("gemini", {}).get("model") or "gemini-flash-lite-latest") if c["provider"] == "gemini" else ""


def key_of(cfg: dict, env: dict | None = None) -> str:
    """鍵。Gemini なら [gemini] と同じ鍵。OpenAI 互換なら [live.own] の api_key か key_env の環境変数"""
    env = os.environ if env is None else env
    c = own_cfg(cfg)
    if c["api_key"]:
        return c["api_key"]
    if c["provider"] == "gemini":
        return cfg.get("gemini", {}).get("api_key") or env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY") or ""
    return env.get(c["key_env"], "") if c["key_env"] else ""


def missing(cfg: dict, env: dict | None = None) -> str:
    """使えない理由（使えるなら空）"""
    c = own_cfg(cfg)
    if c["provider"] not in ("gemini", "openai"):
        return "自作のカメラモードの provider は gemini か openai にしてください"
    if c["provider"] == "openai" and not (c["url"] and c["model"]):
        return "自作のカメラモードの url と model を config.toml に書いてください"
    if not key_of(cfg, env):
        return "自作のカメラモードで使う AI の鍵がありません"
    return ""


# ------------------------------------------------------------ 道具の形を、OpenAI 互換の形に直す

def lower_schema(s):
    """Gemini の型（OBJECT・STRING…）を、JSON Schema の型（object・string…）に直す"""
    if isinstance(s, dict):
        return {k: (v.lower() if k == "type" and isinstance(v, str) else lower_schema(v)) for k, v in s.items()}
    if isinstance(s, list):
        return [lower_schema(x) for x in s]
    return s


def openai_tools(tools: list) -> list:
    out = []
    for d in (tools[0]["functionDeclarations"] if tools else []):
        params = lower_schema(d.get("parameters") or {"type": "OBJECT", "properties": {}})
        out.append({"type": "function", "function": {"name": d["name"], "description": d.get("description", ""),
                                                     "parameters": params}})
    return out


# ------------------------------------------------------------ 会話

class OwnChat:
    """1回のカメラモードの会話。やり取りは Mac の中に持ち、写真は最新の1枚だけ送る

    history の1つ：
      {"role": "user", "text": str, "images": [b64...]}
      {"role": "model", "text": str, "calls": [{"id", "name", "args"}], "raw": Gemini の parts（そのまま返す）}
      {"role": "tool", "results": [{"id", "name", "response"}]}
    """

    def __init__(self, cfg: dict, prompt: str, tools: list, urlopen=urllib.request.urlopen, env: dict | None = None):
        self.cfg = cfg
        self.c = own_cfg(cfg)
        self.prompt = prompt + OWN_PROMPT
        self.tools = tools
        self.urlopen = urlopen
        self.env = env
        self.history: list[dict] = []
        self.rounds = 0
        self.n = 0
        self.made: set[str] = set()  # こちらで付けた道具の番号（Gemini には返さない）
        self.lock = threading.Lock()  # 画面から2つ同時に来ても、順に1つずつ
        self.calls = 0  # AI に聞いた回数（ログ用）

    # --- 画面からの1回分
    def user(self, text: str, images: list[str] | None = None) -> dict:
        text = " ".join(str(text or "").split())[:MAX_TEXT]
        imgs = [str(i).split(",")[-1] for i in (images or []) if i][:MAX_IMAGES]
        if not text and not imgs:
            return {"ok": False, "error": "空です"}
        with self.lock:
            self._close_calls()
            self.history.append({"role": "user", "text": text or "（映像を見てください）", "images": imgs})
            self.rounds = 0
            return self._reply()

    def tool(self, results: list) -> dict:
        rows = []
        for r in results or []:
            if isinstance(r, dict) and r.get("name"):
                resp = r.get("response")
                rows.append({"id": str(r.get("id") or ""), "name": str(r["name"]),
                             "response": resp if isinstance(resp, dict) else {"result": resp}})
        with self.lock:
            last = self.history[-1] if self.history else None
            if not (last and last["role"] == "model" and last.get("calls")):
                return {"ok": True, "text": "", "calls": []}  # もう答えた道具（話しかけで打ち切った）
            want = {c["id"] for c in last["calls"]}
            rows = [r for r in rows if r["id"] in want] or [{"id": c["id"], "name": c["name"], "response": {"result": "済みました"}}
                                                           for c in last["calls"]]
            got = {r["id"] for r in rows}
            rows += [{"id": c["id"], "name": c["name"], "response": {"result": "済みました"}} for c in last["calls"] if c["id"] not in got]
            self.history.append({"role": "tool", "results": rows})
            self.rounds += 1
            return self._reply(tools=self.rounds < MAX_TOOL_ROUNDS)

    def _close_calls(self) -> None:
        """道具を頼まれたまま次の話しかけが来た：道具は「打ち切り」として答えておく（AI は答えのない道具を嫌う）"""
        last = self.history[-1] if self.history else None
        if last and last["role"] == "model" and last.get("calls"):
            self.history.append({"role": "tool", "results": [
                {"id": c["id"], "name": c["name"], "response": {"error": "持ち主が話しかけたので打ち切りました"}}
                for c in last["calls"]]})

    def _trim(self) -> list[dict]:
        """古いやり取りを落とす（話しかけ turns 回分まで）。写真は最新の1回分だけ残す"""
        users = [i for i, h in enumerate(self.history) if h["role"] == "user"]
        keep = max(1, int(self.c["turns"]))
        start = users[-keep] if len(users) > keep else 0
        h = self.history[start:]
        last_img = max((i for i, x in enumerate(h) if x["role"] == "user" and x.get("images")), default=-1)
        out = []
        for i, x in enumerate(h):
            if x["role"] == "user" and x.get("images") and i != last_img:
                x = {**x, "images": [], "text": x["text"] + "（このときの映像は省きました）"}
            out.append(x)
        return out

    def _reply(self, tools: bool = True) -> dict:
        h = self._trim()
        try:
            if self.c["provider"] == "openai":
                text, calls, raw = self._openai(h, tools)
            else:
                text, calls, raw = self._gemini(h, tools)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            print(f"自作のカメラモード：AI がエラーを返しました（{e.code}）{detail}")
            return {"ok": False, "error": "上限に当たりました。少し待ってください" if e.code == 429 else "AI がエラーを返しました"}
        except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
            print(f"自作のカメラモード：AI につながりませんでした：{e}")
            return {"ok": False, "error": "AI につながりませんでした"}
        self.calls += 1
        for c in calls:
            if not c["id"]:
                self.n += 1
                c["id"] = f"c{self.n}"
                self.made.add(c["id"])
        self.history.append({"role": "model", "text": text, "calls": calls, "raw": raw})
        return {"ok": True, "text": text, "calls": [{"id": c["id"], "name": c["name"], "args": c["args"]} for c in calls]}

    # --- Gemini（generateContent）
    def gemini_body(self, h: list[dict], tools: bool = True) -> dict:
        contents = []
        for x in h:
            if x["role"] == "user":
                parts = [{"text": x["text"]}] + [{"inlineData": {"mimeType": "image/jpeg", "data": d}} for d in x.get("images", [])]
                contents.append({"role": "user", "parts": parts})
            elif x["role"] == "model":
                parts = x.get("raw") or ([{"text": x["text"]}] if x["text"] else []) + [
                    {"functionCall": {"name": c["name"], "args": c["args"]}} for c in x.get("calls", [])]
                contents.append({"role": "model", "parts": parts or [{"text": "…"}]})
            else:
                contents.append({"role": "user", "parts": [
                    {"functionResponse": {**({"id": r["id"]} if r["id"] not in self.made else {}),
                                          "name": r["name"], "response": r["response"]}} for r in x["results"]]})
        body = {"systemInstruction": {"parts": [{"text": self.prompt}]}, "contents": contents,
                "generationConfig": {"temperature": self.c["temperature"]}}
        if self.tools:
            body["tools"] = self.tools
            if not tools:
                body["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
        return body

    def _gemini(self, h: list[dict], tools: bool) -> tuple[str, list, list]:
        model = model_of(self.cfg)
        model = model[len("models/"):] if model.startswith("models/") else model
        req = urllib.request.Request(f"{API}/v1beta/models/{model}:generateContent",
                                     json.dumps(self.gemini_body(h, tools)).encode(),
                                     headers={"Content-Type": "application/json", "x-goog-api-key": key_of(self.cfg, self.env)})
        with self.urlopen(req, timeout=self.c["timeout"]) as r:
            data = json.loads(r.read())
        parts = data["candidates"][0].get("content", {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        calls = [{"id": str(p["functionCall"].get("id") or ""), "name": p["functionCall"]["name"],
                  "args": p["functionCall"].get("args") or {}} for p in parts if p.get("functionCall")]
        return text, calls, parts

    # --- OpenAI 互換（chat/completions）
    def openai_body(self, h: list[dict], tools: bool = True) -> dict:
        msgs = [{"role": "system", "content": self.prompt}]
        for x in h:
            if x["role"] == "user":
                if x.get("images"):
                    content = [{"type": "text", "text": x["text"]}] + [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{d}"}} for d in x["images"]]
                else:
                    content = x["text"]
                msgs.append({"role": "user", "content": content})
            elif x["role"] == "model":
                m = {"role": "assistant", "content": x["text"] or None}
                if x.get("calls"):
                    m["tool_calls"] = [{"id": c["id"], "type": "function",
                                        "function": {"name": c["name"], "arguments": json.dumps(c["args"], ensure_ascii=False)}}
                                       for c in x["calls"]]
                msgs.append(m)
            else:
                for r in x["results"]:
                    msgs.append({"role": "tool", "tool_call_id": r["id"], "content": json.dumps(r["response"], ensure_ascii=False)})
        body = {"model": model_of(self.cfg), "messages": msgs, "temperature": self.c["temperature"]}
        if self.tools:
            body["tools"] = openai_tools(self.tools)
            if not tools:
                body["tool_choice"] = "none"
        return body

    def _openai(self, h: list[dict], tools: bool) -> tuple[str, list, None]:
        req = urllib.request.Request(self.c["url"], json.dumps(self.openai_body(h, tools)).encode(),
                                     headers={"Content-Type": "application/json", "User-Agent": "ray-desk-assistant/1.0",
                                              "Authorization": f"Bearer {key_of(self.cfg, self.env)}"})
        with self.urlopen(req, timeout=self.c["timeout"]) as r:
            data = json.loads(r.read())
        msg = data["choices"][0]["message"]
        calls = []
        for t in msg.get("tool_calls") or []:
            f = t.get("function") or {}
            try:
                args = json.loads(f.get("arguments") or "{}")
            except ValueError:
                args = {}
            calls.append({"id": str(t.get("id") or ""), "name": str(f.get("name") or ""), "args": args if isinstance(args, dict) else {}})
        return (msg.get("content") or "").strip(), [c for c in calls if c["name"]], None
