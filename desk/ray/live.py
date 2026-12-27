"""カメラモード：机の上の作業を、カメラと声で Gemini Live に見てもらう

「カメラで見て」と言ったときだけ入る、自分で選ぶモード（Cmd の Notes/音声連携.md「Gemini Live のカメラモード」）。
- その間は、ふだんの振り分け（ローカル → Gemini → Claude）を通らず、映像と声がそのまま Google に届く。
  画面の色を変え、カメラの映像も小さく出して、何が送られているか分かるようにする
- カメラ・マイク・スピーカーは Ray の画面（ブラウザ）が扱う。ブラウザの「こだま消し」でスピーカーの声をマイクが拾わない
- Gemini の鍵はブラウザに渡さない。Mac の Ray が、1回だけ使える短い合鍵（ephemeral token）を作って渡す
- Gemini に持たせる道具：メモに残す（写真つき）・物を枠で示す・手順を画面に出す・やることを Inbox に足す・見えた物の場所を答える・終わる。
  どれも Cmd への「書き足し」だけで、予定や家計を読む道具は渡さない。
  例外は「過去のカメラ相談を思い出す」（recall_past）。カメラで相談.md の行だけを Google に渡すので、[live] recall = true にしたときだけ使える（既定は false）
- 手の形（👍 次・✋ 待って・👎 もう一度）は画面の中で見分け、Gemini には短い指示の文字だけを送る（映像は増やさない）
- 画面では、Mac の中の MediaPipe（vision.py）が物と手を見つけて枠を出す（外には送らない）
- 終わりは「終わり」と言う／しばらく黙る／キー（Ray を呼ぶキー・画面の Esc）
- [live] engine = "ray" なら Gemini Live を使わない自作のカメラモード（ownlive.py）：声は Mac の Whisper で文字にし、
  話し終えたときの映像1枚と一緒に、ふつうの画像AIに聞く。道具と画面は同じものを使う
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

from . import cmdlog, form, looks, ownlive, speech

JST = timezone(timedelta(hours=9))
API = "https://generativelanguage.googleapis.com"
WS = "wss://generativelanguage.googleapis.com"

# 入る言葉（「カメラで見て」「カメラモード」「これ見て」など）
START_RE = re.compile(
    r"^(?:ねえ|ねぇ)?[、,\s]*(?:レイ[、,\s]*)?"
    r"(?:(?:カメラ|かめら)(?:で|を)?(?:見て|みて|つけて|オンにして|オン|起動して|起動)|(?:カメラ|かめら)モード(?:にして|で|開始)?|これ(?:を)?見てて?|手元(?:を)?見てて?"
    r"|フォーム(?:を)?(?:見て|みて|チェック(?:して)?)|フォームチェック(?:して)?)"
    r"(?:ください|くれる|もらえる|ほしい|欲しい|よ|ね)?[。！!？?\s]*$")  # その言葉だけのとき（「これを見てから…」は普通の頼み）

LIVE_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。今はカメラモードで、持ち主の手元の映像と声が届いています。
持ち主のことは「オペレーター」と呼ぶ（「さん」は付けない）。声でも文字でも「持ち主」「けいごさん」とは言わない。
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
持ち主が「メモして」「残して」と言ったら、save_memo で作り方や気づいたことを短く残す（そのときの映像も1枚つく。言葉だけで足りるなら photo を false に）。
作り方や直し方を順に教えるときは、show_steps で手順を画面に出す（4〜8個）。いまの手順が進んだら、同じ手順で current だけ変えてもう一度呼ぶ。終わったら steps を空にして消す。
持ち主が「あとでやる」「忘れないように」と言ったときだけ、add_todo でやることを足す。勝手に足さない。
持ち主が「〇〇どこ？」と聞いたら、find_object で最後に見えた場所を調べて答える（見えていなければ、そう言う）。
持ち主が手で合図したときは、「（持ち主の合図：…）」という文字が届く。次へ＝次の手順を教える、待って＝黙って次の合図を待つ、もう一度＝別の言い方で言い直す。
持ち主が「終わり」「ありがとう、もういいよ」と言ったら、ひとこと返してから end_session を呼ぶ。
持ち主の予定・お金・メモ・ファイルなどのデータは、あなたには見えません。聞かれたら「それはいつものレイで聞いてください」と答える。
（recall_past の道具があるときだけ）「前に〇〇で何を話したっけ」と聞かれたら、recall_past で過去のカメラ相談のメモを探して答える。"""

TOOLS = [{"functionDeclarations": [
    {"name": "save_memo",
     "description": "作り方の手順や気づいたことを、持ち主のノート（Cmd）に1つ残す。持ち主が残してと言ったときだけ使う。既定では、そのときの映像を1枚、写真として添える",
     "parameters": {"type": "OBJECT", "properties": {
         "text": {"type": "STRING", "description": "残す内容。日本語で短く。数字や名前はそのまま"},
         "photo": {"type": "BOOLEAN", "description": "映像を写真で添えるか。既定は true。言葉だけで足りるときは false"}},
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
    {"name": "show_steps",
     "description": "作り方や直し方の手順を、映像の横に番号つきで出す。いまの手順を光らせる。進んだら current だけ変えてもう一度呼ぶ。steps を空にすると消える",
     "parameters": {"type": "OBJECT", "properties": {
         "title": {"type": "STRING", "description": "何の手順か（短く）"},
         "steps": {"type": "ARRAY", "description": "手順（4〜8個。1つは40字くらいまで）", "items": {"type": "STRING"}},
         "current": {"type": "INTEGER", "description": "いまの手順の番号（0 から）"}},
         "required": ["steps"]}},
    {"name": "add_todo",
     "description": "持ち主が「あとでやる」「忘れないように」と言ったやることを、持ち主の Inbox に1つ足す。言われたときだけ使う",
     "parameters": {"type": "OBJECT", "properties": {
         "text": {"type": "STRING", "description": "やること。日本語で短く"}},
         "required": ["text"]}},
    {"name": "find_object",
     "description": "「〇〇どこ？」と聞かれたときに、画面の中で最後に見えた場所を調べる。いま見えていれば枠でも示す",
     "parameters": {"type": "OBJECT", "properties": {
         "name": {"type": "STRING", "description": "探す物の名前（日本語。例：ハサミ）"}},
         "required": ["name"]}},
    {"name": "end_session",
     "description": "カメラモードを終わる。持ち主が終わりと言ったときに使う",
     "parameters": {"type": "OBJECT", "properties": {}}},
]}]

RECALL_TOOL = {"name": "recall_past",
               "description": "過去のカメラ相談のメモ（カメラで相談.md）から、言葉の近い行を探す。「前に〇〇で何を話したっけ」と聞かれたときだけ使う",
               "parameters": {"type": "OBJECT", "properties": {
                   "query": {"type": "STRING", "description": "探す言葉（日本語。例：基板 はんだ）"}},
                   "required": ["query"]}}


FORM_RE = re.compile(r"フォーム")


def wants_form(question: str) -> bool:
    """「フォーム見て」で入ったか（入ったらすぐ、フォームチェックを始める）"""
    return bool(FORM_RE.search(question or ""))


def tools_for(cfg: dict) -> list:
    """Gemini に渡す道具。過去のメモを渡す recall_past は、[live] recall = true のときだけ。
    身だしなみチェックの道具（looks.py）は [live] looks = true（既定）のとき"""
    decls = list(TOOLS[0]["functionDeclarations"])
    if cfg["live"].get("recall"):
        decls.insert(-1, RECALL_TOOL)  # end_session の前に
    if cfg["live"].get("looks", True):
        decls[-1:-1] = looks.LOOK_TOOLS
    if cfg["live"].get("form", True):  # 筋トレのフォームチェック（form.py）
        decls[-1:-1] = form.FORM_TOOLS
    return [{"functionDeclarations": decls}]


def prompt_for(cfg: dict) -> str:
    """Gemini への指示。身だしなみチェックを使うときは、その進め方を足す"""
    return (LIVE_PROMPT + (looks.LOOK_PROMPT if cfg["live"].get("looks", True) else "")
            + (form.FORM_PROMPT if cfg["live"].get("form", True) else ""))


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


def engine_of(cfg: dict) -> str:
    """カメラモードの仕組み：gemini_live（既定。Gemini Live に声と映像を流す）／ray（自作。ownlive.py）"""
    e = str(cfg["live"].get("engine") or "gemini_live").lower()
    return "ray" if e in ("ray", "own", "self") else "gemini_live"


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


# Live の枠（おおよその位置）は渡さない：渡すと、写真を見ずにその数字を写して返すことがあった（2026-12-09）。
# 当てはまる物をぜんぶ答えてもらい、Live の枠にいちばん近いものを、こちらで選ぶ
LOCATE_PROMPT = """画像の中の「{label}」の位置を、[{{"box_2d": [上, 左, 下, 右]}}, ...]（それぞれ 0〜1000）の JSON の配列で答えてください。
当てはまる物が複数あれば、ぜんぶ。見えていなければ []。"""


def _nearest(boxes: list[list[int]], hint: list | None) -> list[int]:
    if not boxes:
        return []
    if not (hint and len(hint) == 4):
        return boxes[0]
    hy, hx = (hint[0] + hint[2]) / 2, (hint[1] + hint[3]) / 2
    return min(boxes, key=lambda b: ((b[0] + b[2]) / 2 - hy) ** 2 + ((b[1] + b[3]) / 2 - hx) ** 2)


def locate(key: str, image_b64: str, label: str, hint: list | None = None, model: str = "gemini-flash-lite-latest",
           urlopen=urllib.request.urlopen, timeout: float = 8, raw: list | None = None) -> list[int]:
    """カメラモードの枠の取り直し（2026-12-09）：Gemini Live の位置は粗いので、細かい写真1枚をふつうの Gemini に見せて、
    物の位置を [上, 左, 下, 右]（0〜1000）で聞き直す。見つからなければ []"""
    body = {"contents": [{"role": "user", "parts": [{"inlineData": {"mimeType": "image/jpeg", "data": image_b64}},
                                                    {"text": LOCATE_PROMPT.format(label=label[:40])}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    req = urllib.request.Request(f"{API}/v1beta/models/{model}:generateContent", json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "x-goog-api-key": key})
    with urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    text = "".join(p.get("text", "") for p in (d.get("candidates") or [{}])[0].get("content", {}).get("parts", []))
    if raw is not None:
        raw.append(text)  # 見つからなかったときに、何と答えたかを残す（確かめ用）
    got = json.loads(text or "[]")
    found = []
    for it in got if isinstance(got, list) else [got]:  # {"box_2d": [...]} 1つだけの形でも返ってくる
        b = it.get("box_2d") if isinstance(it, dict) else it if isinstance(it, list) else None  # [上, 左, 下, 右] だけで返すこともある
        if not (isinstance(b, list) and len(b) == 4 and all(isinstance(x, (int, float)) for x in b)):
            continue
        b = [max(0, min(1000, int(round(x)))) for x in b]
        if b[2] > b[0] and b[3] > b[1]:
            found.append(b)
    return _nearest(found, hint)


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
        "systemInstruction": {"parts": [{"text": prompt_for(cfg)}]},
        "tools": tools_for(cfg),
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


NOTE_HEAD = ("---\ntags: [プライベート, カメラ]\n---\n# カメラで相談\n\n"
             "Ray のカメラモードで、Gemini に手元を見てもらったときのメモ。\n\n")
PHOTO_MAX = 400_000  # 写真1枚の大きさの上限（画面は幅768の JPEG を送る。ふつうは100KB以下）


def _ensure_note(p: Path) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text(NOTE_HEAD, encoding="utf-8")


def save_photo(cmd_dir: str | Path, data_b64: str, now: datetime | None = None) -> str:
    """メモに添える写真を、その日のフォルダの「カメラ」に置く。ノートからの相対の名前を返す（JPEG 以外・大きすぎるときは空）"""
    import base64
    import binascii
    now = (now or datetime.now(JST)).astimezone(JST)
    try:
        raw = base64.b64decode(str(data_b64).split(",")[-1], validate=False)
    except (binascii.Error, ValueError):
        return ""
    if not raw.startswith(b"\xff\xd8\xff") or len(raw) > PHOTO_MAX:
        return ""
    d = memo_path(cmd_dir, now).parent / "カメラ"
    d.mkdir(parents=True, exist_ok=True)
    name = f"{now.strftime('%H%M%S')}.jpg"
    n = 1
    while (d / name).exists():  # 同じ秒に2枚きたとき
        n += 1
        name = f"{now.strftime('%H%M%S')}-{n}.jpg"
    (d / name).write_bytes(raw)
    return f"カメラ/{name}"


def write_memo(cmd_dir: str | Path, text: str, now: datetime | None = None, photo: str = "") -> Path:
    """その日のフォルダの「カメラで相談.md」に1行足す（無ければ作る）。photo は save_photo が返した名前"""
    now = (now or datetime.now(JST)).astimezone(JST)
    p = memo_path(cmd_dir, now)
    _ensure_note(p)
    line = " ".join(str(text).split())[:500]
    with p.open("a", encoding="utf-8") as f:
        f.write(f"- {now.strftime('%H:%M')} {line}\n")
        if photo:
            f.write(f"  ![{now.strftime('%H:%M')} の手元]({photo})\n")
    return p


def add_inbox_todo(cmd_dir: str | Path, text: str) -> str:
    """Inbox.md の終わりに「- [ ] 内容」を足す。同じ行が未完了ですでにあれば足さない。足した行（または空）を返す"""
    t = " ".join(str(text).split())[:200]
    t = re.sub(r"^[-*]\s*(\[[ xX]\]\s*)?", "", t).strip()
    if not t:
        return ""
    line = f"- [ ] {t}"
    p = Path(cmd_dir).expanduser() / "Inbox.md"
    body = p.read_text(encoding="utf-8") if p.exists() else "# Inbox\n\n"
    if line in body.splitlines():
        return ""
    with p.open("w", encoding="utf-8") as f:
        f.write(body if body.endswith("\n") else body + "\n")
        f.write(line + "\n")
    return line


def _first_sentence(text: str, limit: int = 60) -> str:
    t = tidy(text).replace("\n", " ")
    m = re.match(r"(.+?[。！？!?])", t)
    t = m.group(1) if m else t
    return t if len(t) <= limit else t[:limit - 1] + "…"


def summary_text(turns: list, objects: list, seconds: int, memos: int, todos: int, now: datetime) -> str:
    """終わったときの「振り返り」。Gemini の返事の最初の1文を、順に並べるだけ（ここでは外に何も送らない）"""
    said = []
    for t in turns:
        a = _first_sentence(t.get("a", "")) if isinstance(t, dict) else ""
        if a and a not in said:
            said.append(a)
    if not said:
        return ""
    head = f"## 振り返り {now.strftime('%H:%M')}（{max(1, round(seconds / 60))}分）"
    lines = [head, "", "- やり取り：" + "／".join(said[:6])]
    objs = [str(o)[:20] for o in objects if str(o).strip()][:12]
    if objs:
        lines.append("- 見えた物：" + "、".join(objs))
    extra = [f"メモ{memos}件" if memos else "", f"やること{todos}件" if todos else ""]
    extra = [x for x in extra if x]
    if extra:
        lines.append("- 残したもの：" + "、".join(extra))
    return "\n".join(lines) + "\n"


def write_summary(cmd_dir: str | Path, turns: list, objects: list, seconds: int, memos: int, todos: int,
                  now: datetime | None = None) -> Path | None:
    now = (now or datetime.now(JST)).astimezone(JST)
    text = summary_text(turns, objects, seconds, memos, todos, now)
    if not text:
        return None
    p = memo_path(cmd_dir, now)
    _ensure_note(p)
    with p.open("a", encoding="utf-8") as f:
        f.write("\n" + text + "\n")
    return p


def _bigrams(s: str) -> set:
    s = re.sub(r"\s+", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)} or ({s} if s else set())


def recall(cmd_dir: str | Path, query: str, limit: int = 5) -> list[str]:
    """過去の「カメラで相談.md」から、言葉の近い行を探す（新しい日が先。2文字ずつの一致で数える）。写真の行・見出しは除く"""
    q = _bigrams(str(query))
    if not q:
        return []
    root = Path(cmd_dir).expanduser()
    hits = []
    for p in sorted(root.glob("*/*/*/カメラで相談.md"), reverse=True)[:200]:
        day = "-".join(p.parts[-4:-1])
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            continue
        for ln in lines:
            if not ln.startswith("- "):
                continue
            score = len(q & _bigrams(ln))
            if score:
                hits.append((score, day, " ".join(ln[2:].split())[:200]))
    hits.sort(key=lambda h: (-h[0], [-ord(c) for c in h[1]]))  # 近い順、同じなら新しい日が先
    return [f"{d} {t}" for _, d, t in hits[:limit]]


class LiveDesk:
    """机の Ray のカメラモードの、Mac 側の係（入る・合鍵を渡す・メモを書く・終わりを記録する）"""

    def __init__(self, cfg: dict, hub, speaker, log=cmdlog.log_async, urlopen=urllib.request.urlopen,
                 save: Callable | None = None, env: dict | None = None, voice=None, vision=None, transcribe=None):
        self.cfg = cfg
        self.env = env
        self.transcribe = transcribe  # 自作のカメラモード：声を文字にする（app の Whisper）
        self.own: ownlive.OwnChat | None = None  # 自作のカメラモードの、今の回の会話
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
        self.todos = 0
        c = cfg["live"]
        self.photos = looks.LocalPhotos(c.get("photo_dir") or "~/.ray/photos", c.get("photo_keep", 200))
        from .liveusage import LiveUsage
        self.gemini = None  # ふつうの Ray の GeminiBrain（枠の取り直しの回数を、同じ無料枠に数える。__main__・server がつなぐ）
        self.usage = LiveUsage(c.get("usage_file") or "~/.ray/live-usage.json", reset_hour=cfg.get("gemini", {}).get("reset_hour", 17))  # 今日どれだけ使ったか（状態の画面に出す）
        self.looks = looks.LocalPhotos(c.get("look_dir") or "~/.ray/looks", c.get("look_keep", 30))
        self.form_history = form.History(c.get("form_history") or "~/.ray/form-history.jsonl")  # 前回と比べる数字（Mac の中）

    def available(self) -> str:
        """使えない理由（使えるなら空）"""
        if not self.cfg["live"].get("enabled", True):
            return "カメラモードは止めてあります"
        if engine_of(self.cfg) == "ray":
            if not self.transcribe:
                return "声を文字にする仕組みが無いので、自作のカメラモードは使えません"
            return ownlive.missing(self.cfg, self.env)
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
            n, self.active, self.memos, self.todos = self.id, True, 0, 0
        said = "カメラで見ますね。終わるときは、終わりと言ってください"
        self.hub.set(state="thinking", question=question, text="カメラモードを始めます…", scene=None)
        print(f"🔊 {said}")  # ログとチャットの会話にも残す（2026-12-07：言っていたのに、ログでは無言に見えた）
        self.speaker.say(said)

        def go():
            self.speaker.wait(timeout=15)
            if self.active and self.id == n:
                self.hub.set(live={"on": True, "id": n, "form": wants_form(question)}, state="listening", text="カメラで見ています")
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
        """画面からの頼み（/api/live/token・memo・todo・recall・look・locate・box・end）"""
        if what == "token":
            return self._token(str(body.get("handle") or ""))
        if what == "memo":
            return self._memo(str(body.get("text") or ""), str(body.get("photo") or ""))
        if what == "todo":
            return self._todo(str(body.get("text") or ""))
        if what == "recall":
            return self._recall(str(body.get("query") or ""))
        if what == "look":
            return self._look(str(body.get("kind") or "all"))
        if what == "look_save":
            return self._look_save(body)
        if what == "look_last":
            return self._look_last()
        if what == "form":  # 筋トレのフォームチェック（カメラモードの道具・あとで見せる動画）
            return self._form(body)
        if what == "locate":
            return self._locate(body)
        if what == "box":  # Gemini の枠と Mac の枠を並べた記録（位置のずれを測る。boxes.py）
            from . import boxes
            return boxes.save(body)
        if what == "turn":
            return self._turn(body)
        if what == "end":
            return self._end(body)
        return {"ok": False, "error": "知らない頼みです"}

    def _token(self, handle: str) -> dict:
        why = self.available()
        if why:
            return {"ok": False, "error": why}
        c = self.cfg["live"]
        if engine_of(self.cfg) == "ray":  # 自作：合鍵は作らない。会話は Mac の中に持つ
            if not handle or self.own is None:
                self.own = ownlive.OwnChat(self.cfg, prompt_for(self.cfg), tools_for(self.cfg), urlopen=self.urlopen, env=self.env)
            print(f"（自作のカメラモード：{ownlive.own_cfg(self.cfg)['provider']} の {ownlive.model_of(self.cfg)} に聞きます）")
            head = {"engine": "ray", "url": "", "setup": None, "voice": "voicevox" if self.voice else "browser"}
        else:
            try:
                token = create_token(self.key, urlopen=self.urlopen)
            except (OSError, ValueError, urllib.error.URLError) as e:
                print(f"カメラモードの合鍵を作れませんでした：{e}")
                self.usage.add(error=str(e))
                return {"ok": False, "error": "Gemini につながりませんでした"}
            if not handle:  # 約10分ごとのつなぎ直し（handle あり）は、同じ回として数えない
                self.usage.add(sessions=1)
            head = {"engine": "gemini_live", "url": ws_url(token), "setup": setup_message(self.cfg, handle), "voice": self._speaker()}
        return {"ok": True, **head,
                "fps": c.get("fps", 1), "idle_sec": c.get("idle_sec", 180), "max_sec": c.get("max_minutes", 30) * 60,
                "vision": bool(self.vision and self.vision.status == "ready"), "locate": bool(c.get("locate", True)), "mirror": bool(c.get("mirror", True)),
                "camera": str(c.get("camera") or "")[:60],  # Mac：使いたいカメラの名前の一部（連係カメラの iPhone・デスクビューなど）
                "recall": bool(c.get("recall")),  # 過去のメモを Google に渡す道具を使うか（画面に「渡します」と出す）
                "gesture": bool(self.cfg.get("gesture", {}).get("enabled", True)),  # 手の合図で次へ・待って・もう一度
                "vision_model": getattr(self.vision, "object_model", "efficientdet_lite2.tflite")}

    def _locate(self, body: dict) -> dict:
        """枠の取り直し（画面が、細かい写真と物の名前を送ってくる）"""
        c = self.cfg["live"]
        image, label = str(body.get("image") or ""), str(body.get("label") or "").strip()
        if not (self.active and c.get("locate", True) and self.key and image and label):
            return {"ok": False, "error": "取り直せません"}
        model = c.get("locate_model", "gemini-flash-lite-latest")
        if self.gemini is not None and not self.gemini.spend(model):  # ふつうの Ray と同じ Flash-Lite の枠なら、そちらにも数える
            return {"ok": False, "error": "Gemini の今日の無料枠を使い切りました"}
        hint = body.get("hint") if isinstance(body.get("hint"), list) else None
        try:
            raw: list = []
            box = locate(self.key, image, label, hint, model=model, urlopen=self.urlopen, raw=raw)
            self.usage.add(locate=1)
            if not box:
                self._locate_miss(label, image, raw[0] if raw else "")
        except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, urllib.error.URLError) as e:
            print(f"カメラモードの枠を取り直せませんでした：{e}")
            if getattr(e, "code", None) == 429 and self.gemini is not None and model == self.gemini.c.get("model"):
                self.gemini.hit_limit()
            return {"ok": False, "error": "取り直せませんでした"}
        return {"ok": bool(box), "box": box}

    def _locate_miss(self, label: str, image: str, text: str) -> None:
        """取り直しで見つからなかった回を、確かめ用に残す（この Mac の中。写真は新しい5枚まで）"""
        import base64
        d = Path(self.cfg["live"].get("locate_miss_dir") or "~/.ray/locate-miss").expanduser()
        try:
            d.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(JST).strftime("%Y%m%d-%H%M%S-%f")
            (d / f"{stamp}.jpg").write_bytes(base64.b64decode(image))
            with (d / "misses.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": stamp, "label": label, "answer": text[:500]}, ensure_ascii=False) + "\n")
            for old in sorted(d.glob("*.jpg"))[:-5]:
                old.unlink()
        except (OSError, ValueError) as e:
            print(f"取り直しの記録を残せませんでした：{e}")
        print(f"（カメラモード：「{label}」の位置を取り直せませんでした。答え：{text[:80]}）")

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

    def hear(self, pcm: bytes) -> dict:
        """自作のカメラモード：画面が録った1回分の声（16kHz・モノラル・16ビット）を、Mac の Whisper で文字にする"""
        if not (self.active and self.transcribe):
            return {"ok": False, "error": "カメラモードではありません"}
        if len(pcm) < 16000 * 2 * 0.3:  # 0.3秒より短い音は、物音とみなす
            return {"ok": True, "text": ""}
        import tempfile

        from .audio import save_wav
        try:
            with tempfile.TemporaryDirectory() as d:
                text = self.transcribe(save_wav(Path(d) / "live.wav", pcm[:16000 * 2 * 30]), self.cfg)
        except Exception as e:  # 聞き取りの失敗で、カメラモードごと止めない
            print(f"自作のカメラモード：聞き取りのエラー：{e}")
            return {"ok": False, "error": "聞き取れませんでした"}
        return {"ok": True, "text": tidy(text)}

    def _turn(self, body: dict) -> dict:
        """自作のカメラモード：話しかけ（文字と写真）か、道具の答えを AI に渡し、返事（文と道具の頼み）を返す"""
        if not (self.active and self.own):
            return {"ok": False, "error": "カメラモードではありません"}
        if isinstance(body.get("results"), list):
            return self.own.tool(body["results"])
        imgs = [i for i in (body.get("images") or []) if isinstance(i, str)]
        return self.own.user(str(body.get("text") or ""), imgs)

    def _memo(self, text: str, photo_b64: str = "") -> dict:
        text = text.strip()
        if not text:
            return {"ok": False, "error": "空のメモです"}
        try:
            now = datetime.now(JST)
            c = self.cfg["live"]
            photo, kept = "", ""
            if photo_b64 and c.get("photo", True):
                if c.get("photo_store", "local") == "cmd":  # 前のやり方：Cmd の、その日のフォルダに置く（リポジトリがふくらむ）
                    photo = save_photo(self.cfg["cmd_dir"], photo_b64, now)
                else:  # 既定：この Mac の中に置き、古いものから消す（Cmd には文字だけ）
                    kept = self.photos.add(photo_b64, {"memo": text[:200]}, now)
            p = write_memo(self.cfg["cmd_dir"], text + (f"（写真はこの Mac に保存：{kept}）" if kept else ""), now, photo)
            self.memos += 1
            files = [p] + ([p.parent / photo] if photo else [])
            photo = photo or kept
            msg = f"Ray のカメラモードのメモ {p.parent.name}"
            threading.Thread(target=lambda: [self.save(f, msg) for f in files], daemon=True).start()
            print(f"（カメラモードのメモを残しました：{text[:40]}{'・写真つき' if photo else ''}）")
            return {"ok": True, "photo": bool(photo), "result": "写真つきでノートに残しました" if photo else "ノートに残しました"}
        except OSError as e:
            return {"ok": False, "error": f"残せませんでした：{e}"}

    def _todo(self, text: str) -> dict:
        """「あとでやる」を Inbox.md に足す（書き足すだけ。Inbox の中身は Gemini に返さない）"""
        try:
            line = add_inbox_todo(self.cfg["cmd_dir"], text)
            if not line:
                return {"ok": True, "result": "すでにあるか、空だったので足しませんでした"}
            self.todos += 1
            p = Path(self.cfg["cmd_dir"]).expanduser() / "Inbox.md"
            threading.Thread(target=self.save, args=(p, "Ray のカメラモードから Inbox にやることを足した"), daemon=True).start()
            print(f"（カメラモードから Inbox に足しました：{line[6:46]}）")
            return {"ok": True, "result": "やることに足しました"}
        except OSError as e:
            return {"ok": False, "error": f"足せませんでした：{e}"}

    def _recall(self, query: str) -> dict:
        """過去のカメラ相談メモから探す。[live] recall = true のときだけ（探した行は Google に渡る）"""
        if not self.cfg["live"].get("recall"):
            return {"ok": False, "error": "過去のメモを探す設定が切ってあります"}
        rows = recall(self.cfg["cmd_dir"], query)
        print(f"（カメラモードが過去のメモを探しました：{len(rows)}件 → Google に渡します）")
        return {"ok": True, "result": rows or "近い過去のメモは見つかりませんでした"}

    def _look(self, kind: str) -> dict:
        """身だしなみチェックの始め：見る所の一覧と、天気・今日の予定・持っている服（持ち主が許可した分）"""
        ctx = looks.context(self.cfg)
        sent = [k for k in ("weather", "schedule", "closet") if k in ctx]
        print(f"（身だしなみチェック：{kind}。Google に渡すもの：{'・'.join(sent) or 'なし'}）")
        return {"ok": True, "result": {"checklist": looks.checklist(kind), **ctx}}

    def _look_save(self, body: dict) -> dict:
        """結論が OK の写真を Mac の中に残し、Cmd の「カメラで相談.md」には文字だけ残す"""
        verdict = "ok" if str(body.get("verdict") or "") == "ok" else "fix"
        summary = " ".join(str(body.get("summary") or "").split())[:100]
        items = [i for i in (body.get("items") or []) if isinstance(i, dict)][:12]
        now = datetime.now(JST)
        name = ""
        if verdict == "ok" and body.get("photo"):
            name = self.looks.add(str(body["photo"]), {"date": now.strftime("%Y-%m-%d %H:%M"), "summary": summary,
                                                       "items": items, "kind": str(body.get("kind") or "")[:10]}, now)
        try:
            p = write_memo(self.cfg["cmd_dir"], looks.note_line(verdict, summary, items), now)
            threading.Thread(target=self.save, args=(p, f"Ray のカメラモードの身だしなみチェック {p.parent.name}"), daemon=True).start()
        except OSError as e:
            return {"ok": False, "error": f"残せませんでした：{e}"}
        return {"ok": True, "saved": bool(name), "result": "写真をこの Mac に残しました" if name else "結果をノートに残しました"}

    def _look_last(self) -> dict:
        """前回 OK だった写真（いちばん新しいもの）"""
        last = self.looks.latest()
        if not last:
            return {"ok": True, "found": False, "result": "前回 OK だった写真はまだありません"}
        meta = last.get("meta") or {}
        return {"ok": True, "found": True, "photo": last["photo"], "date": str(meta.get("date") or last["name"][:10]),
                "summary": str(meta.get("summary") or "")}

    def _form(self, body: dict) -> dict:
        """画面が測った骨組みの点で、フォームを見る。結果を Cmd（文字）と Mac（数字）に残す。
        speak = true（机の画面の動画）なら、結果をいつもの Ray の声で言う"""
        if not self.cfg["live"].get("form", True):
            return {"ok": False, "error": "フォームチェックは止めてあります"}

        def save(p, msg):
            threading.Thread(target=self.save, args=(p, msg), daemon=True).start()
        r = form.check(self.cfg, body, self.form_history, save=save)
        if body.get("speak") and r.get("say"):
            self.speaker.say(r["say"])
        return r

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
        objs = [tidy(o) for o in (body.get("objects") or []) if isinstance(o, str)][:30]
        secs = int(body.get("seconds") or 0)
        try:  # 今日どれだけ使ったか（トークンは、画面が Live の usageMetadata を足したもの）。自作（engine = "ray"）は Live を使わないので数えない
            if engine_of(self.cfg) != "ray":
                self.usage.add(error=str(body.get("error") or ""), seconds=max(0, secs), tokens=max(0, int(body.get("tokens") or 0)),
                               peak_tpm=max(0, int(body.get("peak_tpm") or 0)))
                raw = body.get("usage_raw")
                if isinstance(raw, list) and raw:  # Live が返したトークンの数そのもの（数え方を確かめる用。新しい 50 回分）
                    self.usage.keep_raw(raw[:60])
        except (TypeError, ValueError):
            pass
        try:  # 終わりの「振り返り」を、その日のノートに足す（Mac の中でまとめるだけ。外には送らない）
            sp = write_summary(self.cfg["cmd_dir"], turns, objs, secs, self.memos, self.todos)
            if sp:
                threading.Thread(target=self.save, args=(sp, f"Ray のカメラモードの振り返り {sp.parent.name}"), daemon=True).start()
        except OSError as e:
            print(f"カメラモードの振り返りを書けませんでした：{e}")
        own = engine_of(self.cfg) == "ray"
        calls = self.own.calls if own and self.own else 0
        if n == self.id:
            self.own = None
        self.log(self.cfg, q, a, extra={"brain": "ray-live" if own else "gemini-live", "live": {
            "model": ownlive.model_of(self.cfg) if own else self.cfg["live"]["model"], **({"calls": calls} if own else {}), "seconds": int(body.get("seconds") or 0),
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
