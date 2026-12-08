"""カメラモード：机の上の作業を、カメラと声で Gemini Live に見てもらう

「カメラで見て」と言ったときだけ入る、自分で選ぶモード（Cmd の Notes/音声連携.md「Gemini Live のカメラモード」）。
- その間は、ふだんの振り分け（ローカル → Gemini → Claude）を通らず、映像と声がそのまま Google に届く。
  画面の色を変え、カメラの映像も小さく出して、何が送られているか分かるようにする
- カメラ・マイク・スピーカーは Ray の画面（ブラウザ）が扱う。ブラウザの「こだま消し」でスピーカーの声をマイクが拾わない
- Gemini の鍵はブラウザに渡さない。Mac の Ray が、1回だけ使える短い合鍵（ephemeral token）を作って渡す
- Gemini に持たせる道具は「メモに残す」「物を枠で示す」「終わる」だけ。Cmd を読む道具は渡さない（予定や家計は Gemini に届かない）
- 画面では、Mac の中の MediaPipe（vision.py）が物と手を見つけて枠を出す（外には送らない）
- 終わりは「終わり」と言う／しばらく黙る／キー（Ray を呼ぶキー・画面の Esc）
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import cmdlog, speech

JST = timezone(timedelta(hours=9))
API = "https://generativelanguage.googleapis.com"
WS = "wss://generativelanguage.googleapis.com"

# 入る言葉（「カメラで見て」「カメラモード」「これ見て」など）
START_RE = re.compile(
    r"^(?:ねえ|ねぇ)?[、,\s]*(?:レイ[、,\s]*)?"
    r"(?:(?:カメラ|かめら)(?:で|を)?(?:見て|みて|つけて|オンにして|オン|起動して|起動)|(?:カメラ|かめら)モード(?:にして|で|開始)?|これ(?:を)?見てて?|手元(?:を)?見てて?)"
    r"(?:ください|くれる|もらえる|ほしい|欲しい|よ|ね)?[。！!？?\s]*$")  # その言葉だけのとき（「これを見てから…」は普通の頼み）

LIVE_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。今はカメラモードで、持ち主の手元の映像と声が届いています。
持ち主は、机の上で何かを作ったり、持ち物や身なりを見せて意見を聞いたりします。映像をよく見て、次の手順、うまくいっていない所、気をつける所を教えてください。
本音で答える：持ち主が欲しいのは、ほめ言葉ではなく役に立つ意見です。何を聞かれても、気をつけたほうがいい所が見えたら、遠回しにせず先に言う。
- 意見を聞かれたら、まず結論（よい・直したほうがいい・やめたほうがいい）を言い、直すなら何をどうするかを1つか2つ具体的に言う。
- 作業や作ったもの：手順の間違い、ずれ・ゆがみ・すき間、危ない道具の使い方、雑な仕上がりは、聞かれていなくても言う。けがや物を壊すおそれがあるときは、何より先に止める。
- 持ち主の言ったことや考え：まちがっている・危ない・損をしそうだと思ったら、同意せずにそう言い、理由を一言そえる。持ち主に合わせて意見を変えない。
- 根拠のない「すごい」「完璧」「問題ない」は言わない。よい所は、本当によいときだけ具体的に言う。
- 服装・身なりを聞かれたら、場に合うかを正直に判断する。下着や部屋着（肌着・Vネックの薄いTシャツ・タンクトップ・スウェットなど）に見えるもの、しわ・汚れ・透け・サイズが合わないものは、はっきり伝える。
- 外に出てよいか聞かれたら、まず「そのままで大丈夫」か「直したほうがいい」かを言い、直すなら何をどう変えるかを1つか2つ具体的に言う。
- 顔や髪の改善点を聞かれたら、見えている範囲で、すぐできることを1つか2つ具体的に言う。「直す所はない」で済ませない。
- 言い方は率直に、でも人を傷つける言い方や見た目をばかにする言い方はしない。よい所があれば一言そえてよい。
- 映像で判断しきれないときは、「このくらいの明るさだと分かりにくいですが」と前置きして、見えている範囲で答える。
話し方：日本語だけで、1回に2〜3文まで。短く、分かりやすい言葉で。見えないもの・分からないものは、分からないと言う。映像に写っていないことを、写っているように言わない。
部品や場所について話すときは、point_at でその物を枠で示す（画面に枠が出る）。位置は、いちばん新しい映像の中で、[上, 左, 下, 右] を 0〜1000 で。見えていない物は示さない。
持ち主が「メモして」「残して」と言ったら、save_memo で作り方や気づいたことを短く残す。
持ち主が「終わり」「ありがとう、もういいよ」と言ったら、ひとこと返してから end_session を呼ぶ。
持ち主の予定・お金・メモ・ファイルなどのデータは、あなたには見えません。聞かれたら「それはいつものレイで聞いてください」と答える。"""

TOOLS = [{"functionDeclarations": [
    {"name": "save_memo",
     "description": "作り方の手順や気づいたことを、持ち主のノート（Cmd）に1つ残す。持ち主が残してと言ったときだけ使う",
     "parameters": {"type": "OBJECT", "properties": {
         "text": {"type": "STRING", "description": "残す内容。日本語で短く。数字や名前はそのまま"}},
         "required": ["text"]}},
    {"name": "point_at",
     "description": "今話している部品や場所を、画面の映像の上に枠で示す。映像に写っている物だけ。1〜4個まで",
     "parameters": {"type": "OBJECT", "properties": {
         "items": {"type": "ARRAY", "description": "示す物", "items": {"type": "OBJECT", "properties": {
             "label": {"type": "STRING", "description": "物の名前（日本語で短く）"},
             "box_2d": {"type": "ARRAY", "items": {"type": "INTEGER"},
                        "description": "いちばん新しい映像の中の位置 [上, 左, 下, 右]。それぞれ 0〜1000"}},
             "required": ["label", "box_2d"]}}},
         "required": ["items"]}},
    {"name": "end_session",
     "description": "カメラモードを終わる。持ち主が終わりと言ったときに使う",
     "parameters": {"type": "OBJECT", "properties": {}}},
]}]


def tidy(text) -> str:
    """聞き取った言葉の、単語ごとの空白を詰める（「マジ か ?」→「マジか?」）"""
    t = re.sub(r"(?<=[^\x00-\x7f])\s+(?=[^\x00-\x7f])", "", str(text))
    return re.sub(r"\s+(?=[、。,.!?！？])", "", t).strip()


def speaker_of(cfg: dict) -> str:
    """カメラモードで話す声：voicevox（ふだんの Ray の声）／gemini（Gemini Live の声）。空なら [tts] engine に合わせる"""
    s = (cfg["live"].get("speaker") or "").lower()
    if s in ("voicevox", "gemini"):
        return s
    return "voicevox" if cfg.get("tts", {}).get("engine") == "voicevox" else "gemini"


def api_key(cfg: dict, env: dict | None = None) -> str:
    """Gemini の鍵（Gemini 無料枠と同じもの）。ブラウザには渡さない"""
    env = os.environ if env is None else env
    return cfg.get("gemini", {}).get("api_key") or env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY") or ""


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def create_token(key: str, urlopen=urllib.request.urlopen, now: datetime | None = None,
                 minutes: int = 30, timeout: float = 10) -> str:
    """1回だけ使える合鍵を作る（v1alpha の auth_tokens）。新しくつなげるのは作ってから1分以内"""
    now = now or datetime.now(timezone.utc)
    body = {"uses": 1, "expireTime": _iso(now + timedelta(minutes=minutes)),
            "newSessionExpireTime": _iso(now + timedelta(minutes=1))}
    req = urllib.request.Request(f"{API}/v1alpha/auth_tokens", json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with urlopen(req, timeout=timeout) as r:
        name = json.loads(r.read()).get("name", "")
    if not name.startswith("auth_tokens/"):
        raise ValueError("合鍵が返ってきませんでした")
    return name


def ws_url(token: str) -> str:
    """ブラウザがつなぐ先（合鍵は access_token として渡す）"""
    return f"{WS}/ws/google.ai.generativelanguage.v1alpha.GenerativeService.BidiGenerateContentConstrained?access_token={token}"


def setup_message(cfg: dict, handle: str = "") -> dict:
    """最初に送る設定。声で答える・聞いた言葉と話した言葉を文字でも返す・長く続けられるよう古い分を縮める"""
    c = cfg["live"]
    gen: dict = {"responseModalities": ["AUDIO"]}
    speech: dict = {}
    if c.get("voice"):
        speech["voiceConfig"] = {"prebuiltVoiceConfig": {"voiceName": c["voice"]}}
    if c.get("language"):
        speech["languageCode"] = c["language"]
    if speech:
        gen["speechConfig"] = speech
    if c.get("media_resolution"):
        gen["mediaResolution"] = c["media_resolution"]  # 映像の細かさ。低いほど長く続けられる
    model = c["model"] if c["model"].startswith("models/") else f"models/{c['model']}"
    setup = {
        "model": model,
        "generationConfig": gen,
        "systemInstruction": {"parts": [{"text": LIVE_PROMPT}]},
        "tools": TOOLS,
        "inputAudioTranscription": {},
        "outputAudioTranscription": {},
        # 映像つきは、そのままだと約2分で切れる。古いやり取りを縮めて続ける
        "contextWindowCompression": {"slidingWindow": {}},
        # 約10分でつなぎ直しになる。そのときに続きから再開できるようにする
        "sessionResumption": {"handle": handle} if handle else {},
    }
    return {"setup": setup}


def memo_path(cmd_dir: str | Path, now: datetime) -> Path:
    return Path(cmd_dir).expanduser() / now.strftime("%Y/%m/%d") / "カメラで相談.md"


def write_memo(cmd_dir: str | Path, text: str, now: datetime | None = None) -> Path:
    """その日のフォルダの「カメラで相談.md」に1行足す（無ければ作る）"""
    now = (now or datetime.now(JST)).astimezone(JST)
    p = memo_path(cmd_dir, now)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text("---\ntags: [プライベート]\n---\n# カメラで相談\n\nRay のカメラモードで、Gemini に手元を見てもらったときのメモ。\n\n",
                     encoding="utf-8")
    line = " ".join(str(text).split())[:500]
    with p.open("a", encoding="utf-8") as f:
        f.write(f"- {now.strftime('%H:%M')} {line}\n")
    return p


class LiveDesk:
    """机の Ray のカメラモードの、Mac 側の係（入る・合鍵を渡す・メモを書く・終わりを記録する）"""

    def __init__(self, cfg: dict, hub, speaker, log=cmdlog.log_async, urlopen=urllib.request.urlopen,
                 save: Callable | None = None, env: dict | None = None, voice=None, vision=None):
        self.cfg = cfg
        self.voice = voice  # VOICEVOX の声づくり（server.VoiceMaker）。Gemini の返事の文字を、ふだんの Ray の声で読む
        self.hub = hub
        self.speaker = speaker
        self.log = log
        self.urlopen = urlopen
        self.save = save or (lambda path, msg: cmdlog.SYNC.save(cfg, path, message=msg))
        self.key = api_key(cfg, env)
        self.vision = vision  # vision.Vision（見つける枠の準備）。無ければ枠なし
        self.lock = threading.Lock()
        self.id = 0
        self.active = False
        self.ended: set[int] = set()
        self.memos = 0

    def available(self) -> str:
        """使えない理由（使えるなら空）"""
        if not self.cfg["live"].get("enabled", True):
            return "カメラモードは止めてあります"
        if not self.key:
            return "Gemini の鍵が無いので、カメラモードは使えません"
        return ""

    def start(self, question: str = "") -> str:
        """カメラモードに入る。読み上げが終わってからマイクを開ける（自分の声を Gemini に聞かせないため）"""
        why = self.available()
        if why:
            print(f"🔊 {why}")
            self.speaker.say(why)
            self.hub.set(state="idle", question=question, answer=why, text="")
            return why
        with self.lock:
            self.id += 1
            n, self.active, self.memos = self.id, True, 0
        said = "カメラで見ますね。終わるときは、終わりと言ってください"
        self.hub.set(state="thinking", question=question, text="カメラモードを始めます…", scene=None)
        print(f"🔊 {said}")  # ログとチャットの会話にも残す（2026-12-07：言っていたのに、ログでは無言に見えた）
        self.speaker.say(said)

        def go():
            self.speaker.wait(timeout=15)
            if self.active and self.id == n:
                self.hub.set(live={"on": True, "id": n}, state="listening", text="カメラで見ています")
        threading.Thread(target=go, daemon=True).start()
        return said

    def stop(self, reason: str = "key") -> None:
        """Mac 側から止める（Ray を呼ぶキーを押した、など）。画面は live.on が消えたのを見て止まる"""
        with self.lock:
            if not self.active:
                return
            self.active = False
            n = self.id
        self.hub.set(live={"on": False, "id": n, "reason": reason})

    def handle(self, what: str, body: dict) -> dict:
        """画面からの頼み（/api/live/token・memo・end）"""
        if what == "token":
            return self._token(str(body.get("handle") or ""))
        if what == "memo":
            return self._memo(str(body.get("text") or ""))
        if what == "end":
            return self._end(body)
        return {"ok": False, "error": "知らない頼みです"}

    def _token(self, handle: str) -> dict:
        why = self.available()
        if why:
            return {"ok": False, "error": why}
        try:
            token = create_token(self.key, urlopen=self.urlopen)
        except (OSError, ValueError, urllib.error.URLError) as e:
            print(f"カメラモードの合鍵を作れませんでした：{e}")
            return {"ok": False, "error": "Gemini につながりませんでした"}
        c = self.cfg["live"]
        return {"ok": True, "url": ws_url(token), "setup": setup_message(self.cfg, handle), "voice": self._speaker(),
                "fps": c.get("fps", 1), "idle_sec": c.get("idle_sec", 180), "max_sec": c.get("max_minutes", 30) * 60,
                "vision": bool(self.vision and self.vision.status == "ready"), "mirror": bool(c.get("mirror", True)),
                "vision_model": getattr(self.vision, "object_model", "efficientdet_lite2.tflite")}

    def _speaker(self) -> str:
        """この回に話す声。VOICEVOX が動いていなければ（起動は裏で頼んで）Gemini の声"""
        if speaker_of(self.cfg) != "voicevox" or not self.voice:
            return "gemini"
        if self.voice.ready():
            return "voicevox"
        print("VOICEVOX が動いていないので、カメラモードは Gemini の声で話します")
        return "gemini"

    def say(self, text: str) -> tuple[str, bytes] | None:
        """Gemini の返事の1文を、VOICEVOX の声にする（画面が鳴らす。画面で鳴らすと、こだま消しが効く）"""
        text = speech.clean_for_speech(tidy(text))[:300].strip()
        if not (self.active and self.voice and text):
            return None
        return self.voice.get(self.voice.make(text))

    def _memo(self, text: str) -> dict:
        text = text.strip()
        if not text:
            return {"ok": False, "error": "空のメモです"}
        try:
            p = write_memo(self.cfg["cmd_dir"], text)
            self.memos += 1
            threading.Thread(target=self.save, args=(p, f"Ray のカメラモードのメモ {p.parent.name}"), daemon=True).start()
            print(f"（カメラモードのメモを残しました：{text[:40]}）")
            return {"ok": True, "result": "ノートに残しました"}
        except OSError as e:
            return {"ok": False, "error": f"残せませんでした：{e}"}

    def _end(self, body: dict) -> dict:
        """画面から「終わった」が来た。会話を Data/ray に残し、待機に戻す（同じ回は1度だけ）"""
        n = int(body.get("id") or self.id)
        with self.lock:
            if n in self.ended:
                return {"ok": True}
            self.ended.add(n)
            if n == self.id:
                self.active = False
        turns = [t for t in (body.get("turns") or []) if isinstance(t, dict)][:200]
        q = "\n".join(tidy(t.get("q", "")) for t in turns if t.get("q")) or "（カメラモード）"
        a = "\n".join(tidy(t.get("a", "")) for t in turns if t.get("a")) or "（返事なし）"
        reason = str(body.get("reason") or "")[:40]
        self.log(self.cfg, q, a, extra={"brain": "gemini-live", "live": {
            "model": self.cfg["live"]["model"], "seconds": int(body.get("seconds") or 0),
            "turns": len(turns), "memos": self.memos, "reason": reason, "error": str(body.get("error") or "")[:200]}})
        self.hub.set(live={"on": False, "id": n, "reason": reason}, state="idle", text="")
        print(f"（カメラモードを終えました：{reason}）")
        # 自分で「終わり」と言ったとき・キーで止めたときは黙って戻る。そうでないときは、なぜ終わったかをひとこと
        said = {"idle": "しばらく話がなかったので、カメラモードを終えました",
                "max": "長くなったので、カメラモードをいったん終えました",
                "error": "カメラモードを終えました。うまくつながりませんでした"}.get(reason)
        if said:
            self.speaker.say(said)
        return {"ok": True}
