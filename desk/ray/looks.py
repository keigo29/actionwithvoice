"""カメラモードの「身だしなみチェック」（ヘアセット・服装を見てもらう）

Cmd の Notes/音声連携.md「Gemini Live のカメラモード」の続き（2026-12-09 決定）。
- 身だしなみを見るときだけ、天気・今日の予定・持っている服（Notes/クローゼット.md）を Gemini に渡す（持ち主が許可した）。
  渡すのは Gemini が look_check の道具を呼んだときだけで、[live] look_context = false にすると渡さない
- OK が出た日の写真は、Cmd（GitHub）には入れず、この Mac の中（[live] look_dir）に置く。
  リポジトリは消してもふくらんだままになるので、写真は Mac に置き、新しいものから look_keep 枚だけ残す
- メモの写真も、[live] photo_store = "local"（既定）なら同じように Mac の中に置く（photo_keep 枚まで）
- 前回 OK だった写真は、比べるときだけ画面に出して Gemini に見せる
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
PHOTO_MAX = 400_000  # 写真1枚の大きさの上限（画面は幅768の JPEG を送る。ふつうは100KB以下）

# 見る所（身だしなみチェックの順番）。Gemini はこの順に見て、結論と直す所を言う
CHECKLIST = {
    "hair": ["寝ぐせ", "前髪", "左右の差", "横と後頭部（浮き・つぶれ）", "つやとまとまり"],
    "outfit": ["襟・首まわり", "しわ・汚れ・毛玉", "裾とサイズ", "色の組み合わせ", "靴", "天気と予定に合うか"],
}

LOOK_PROMPT = """
身だしなみ（ヘアセット・服装）を見てほしいと言われたら、次のように進める：
- まず look_check を呼ぶ（kind は hair・outfit・all）。見る所の一覧と、天気・今日の予定・持っている服が返る。見る所は一覧の順に、全部見る。
- 髪の横と後ろは、正面だけでは見えない。髪を見るとき・「3方向で見て」「後ろも見て」と言われたときは look_angles を呼ぶ。画面が「正面・横・後ろ」を案内して写真を3枚撮り、そのあとに3枚が届く。案内の間は黙って待つ。
- 服を見るときは、全身が映っているか画面が案内する（「（画面より：…）」の文字で届く）。足元や頭が切れている間は、見えている所だけで言い切らない。
- 見終わったら look_result を呼んで、結論（ok か fix）と、見た所ごとの結果を画面に出す。声では結論と、直す所を1つか2つだけ言う。
- 結論が ok のとき、画面がその写真を Mac の中に残す（持ち主のノートには文字だけ）。
- 「前と比べて」「前回と比べて」と言われたら look_compare を呼ぶ。前回 OK だった写真が届くので、違う所を具体的に言う。
- 「〇分後にもう一度見て」と言われたら recheck_later を呼ぶ（スプレーが乾いたあとなど）。時間になると「（〇分たちました…）」が届くので、もう一度見て結論を言う。
- 持ち主のデータは見えないが、身だしなみを見るときだけ、look_check で天気・今日の予定・持っている服が届く。
- 天気・予定・持っている服は、合うかどうかの判断と、代わりの服を言うときだけに使う。持っている服の中から代わりを言うときは、名前と色で言う。
- 映像が暗いときは「（画面より：映像が暗い）」が届く。そのときは明かりをつけるよう先に言う。"""

LOOK_TOOLS = [
    {"name": "look_check",
     "description": "身だしなみ（ヘアセット・服装）を見る前に呼ぶ。見る所の一覧と、天気・今日の予定・持っている服が返る。服を見るときは、画面が全身の入り方を案内しはじめる",
     "parameters": {"type": "OBJECT", "properties": {
         "kind": {"type": "STRING", "description": "hair（髪）・outfit（服）・all（両方）"}},
         "required": ["kind"]}},
    {"name": "look_angles",
     "description": "正面・横・後ろの3枚を撮る。画面が声で向きを案内し、3秒数えて撮る。撮り終わったら3枚の写真が届く。案内の間は黙って待つ",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "look_result",
     "description": "身だしなみを見た結果を画面に出す。結論が ok なら、画面がその写真を Mac の中に残す",
     "parameters": {"type": "OBJECT", "properties": {
         "verdict": {"type": "STRING", "description": "ok（そのままで大丈夫）か fix（直したほうがいい）"},
         "summary": {"type": "STRING", "description": "結論のひとこと（30字くらいまで）"},
         "items": {"type": "ARRAY", "description": "見た所ごとの結果（look_check の一覧の順）", "items": {"type": "OBJECT", "properties": {
             "part": {"type": "STRING", "description": "見た所（例：前髪）"},
             "ok": {"type": "BOOLEAN", "description": "そのままで大丈夫なら true"},
             "note": {"type": "STRING", "description": "直し方か、よい所（20字くらいまで）"}},
             "required": ["part", "ok"]}}},
         "required": ["verdict", "summary"]}},
    {"name": "look_compare",
     "description": "前回 OK だった身だしなみの写真を画面に並べて出し、あなたにも送る。「前と比べて」と言われたときに使う",
     "parameters": {"type": "OBJECT", "properties": {}}},
    {"name": "recheck_later",
     "description": "何分かあとに、もう一度身だしなみを見る（スプレーが乾いたあとなど）。その間はカメラモードを続ける",
     "parameters": {"type": "OBJECT", "properties": {
         "minutes": {"type": "INTEGER", "description": "何分後か（1〜15）"}},
         "required": ["minutes"]}},
]


# ---------------------------------------------------------------- 写真を Mac の中に置く

def _jpeg(data_b64: str) -> bytes:
    """base64 の JPEG を取り出す（JPEG でない・大きすぎるときは空）"""
    try:
        raw = base64.b64decode(str(data_b64).split(",")[-1], validate=False)
    except (binascii.Error, ValueError):
        return b""
    if not raw.startswith(b"\xff\xd8\xff") or len(raw) > PHOTO_MAX:
        return b""
    return raw


class LocalPhotos:
    """写真を Mac の中のフォルダに置き、新しいものから keep 枚だけ残す（Cmd には入れない）"""

    def __init__(self, folder: str | Path, keep: int = 30):
        self.dir = Path(folder).expanduser()
        self.keep = max(1, int(keep or 1))

    def add(self, data_b64: str, meta: dict | None = None, now: datetime | None = None) -> str:
        """写真を置いて、ファイルの名前を返す（置けなかったら空）。meta は同じ名前の .json に残す"""
        raw = _jpeg(data_b64)
        if not raw:
            return ""
        now = (now or datetime.now(JST)).astimezone(JST)
        self.dir.mkdir(parents=True, exist_ok=True)
        stem = now.strftime("%Y-%m-%d-%H%M%S")
        name, n = f"{stem}.jpg", 1
        while (self.dir / name).exists():  # 同じ秒に2枚きたとき
            n += 1
            name = f"{stem}-{n}.jpg"
        (self.dir / name).write_bytes(raw)
        if meta is not None:
            (self.dir / name).with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.prune()
        return name

    def names(self) -> list[str]:
        """置いてある写真の名前（新しい順）"""
        if not self.dir.is_dir():
            return []
        return sorted((p.name for p in self.dir.glob("*.jpg")), reverse=True)

    def prune(self) -> int:
        """多すぎる古い写真（と、その .json）を消す。消した枚数を返す"""
        gone = 0
        for name in self.names()[self.keep:]:
            for p in (self.dir / name, (self.dir / name).with_suffix(".json")):
                try:
                    p.unlink()
                except FileNotFoundError:
                    pass
            gone += 1
        return gone

    def latest(self) -> dict | None:
        """いちばん新しい写真（base64 と、残したときの meta）"""
        for name in self.names():
            p = self.dir / name
            try:
                meta = json.loads(p.with_suffix(".json").read_text(encoding="utf-8")) if p.with_suffix(".json").is_file() else {}
                return {"name": name, "photo": base64.b64encode(p.read_bytes()).decode("ascii"), "meta": meta}
            except (OSError, ValueError):
                continue
        return None


# ---------------------------------------------------------------- Gemini に渡す、身だしなみの参考

def weather_text(cfg: dict, today: date, weather=None) -> str:
    """今日の天気をひとことで（取れなければ空）"""
    from collections import Counter
    if weather is None:
        from . import visuals
        weather = visuals.weather
    try:
        w = weather(cfg, {"date": today.isoformat(), "every": 1})
    except Exception:  # 天気が取れなくても、身だしなみは見られる
        return ""
    if not isinstance(w, dict) or w.get("error"):
        return ""
    hours = w.get("hours") or []
    day = [h for h in hours if "06:00" <= h.get("time", "") <= "21:00"] or hours
    sky = Counter(h.get("sky") for h in day if h.get("sky")).most_common(1)
    pop = max((h.get("pop", 0) for h in day), default=0)
    parts = [f"{w.get('place', '')}は{sky[0][0] if sky else ''}", f"最高{w.get('max')}度・最低{w.get('min')}度", f"雨の確率は最大{pop}%"]
    return "、".join(p for p in parts if p and "None" not in p)


def schedule_lines(root: Path, today: date, collect=None) -> list[str]:
    """今日の予定（デイリーの ## 予定 など）を「HH:MM-HH:MM 内容」で。予定の中身も渡す（持ち主が許可した）"""
    if collect is None:
        from . import visuals
        collect = visuals.collect_events
    try:
        events = collect(root)
    except Exception:
        return []
    rows = []
    for e in sorted((e for e in events if e.get("date") == today.isoformat() and e.get("kind") == "event"),
                    key=lambda e: e.get("start", "")):
        t = e.get("start", "") + (f"-{e['end']}" if e.get("end") else "")
        rows.append(f"{t} {e.get('title', '')}".strip())
    return rows[:12]


ROW_RE = re.compile(r"^\|\s*([a-z]+-\d+)\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*([^|]*?)\s*\|")


def closet_items(root: Path, limit: int = 60) -> list[str]:
    """Notes/クローゼット.md の台帳から「種類：名前（色・季節）」を並べる（写真の場所やメモは渡さない）"""
    p = root / "Notes" / "クローゼット.md"
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return []
    items, kind = [], ""
    for line in text.splitlines():
        if line.startswith("## "):
            kind = line[3:].strip()
            continue
        m = ROW_RE.match(line)
        if m and kind and kind != "自分の写真":
            _, name, color, season = m.groups()
            extra = "・".join(x for x in (color, season) if x)
            items.append(f"{kind}：{name}" + (f"（{extra}）" if extra else ""))
    return items[:limit]


def context(cfg: dict, now: datetime | None = None, weather=None, collect=None) -> dict:
    """look_check で Gemini に返す、身だしなみの参考（[live] look_context = false なら渡さない）"""
    now = (now or datetime.now(JST)).astimezone(JST)
    if not cfg["live"].get("look_context", True):
        return {"note": "天気・予定・持っている服は、渡さない設定です"}
    root = Path(cfg["cmd_dir"]).expanduser()
    out = {"now": now.strftime("%Y-%m-%d %H:%M")}
    w = weather_text(cfg, now.date(), weather)
    if w:
        out["weather"] = w
    plans = schedule_lines(root, now.date(), collect)
    out["schedule"] = plans or ["今日の予定は書かれていません"]
    clothes = closet_items(root)
    if clothes:
        out["closet"] = clothes
    return out


def checklist(kind: str) -> list[str]:
    k = str(kind or "all").lower()
    if k in CHECKLIST:
        return list(CHECKLIST[k])
    return CHECKLIST["hair"] + CHECKLIST["outfit"]


def note_line(verdict: str, summary: str, items: list) -> str:
    """Cmd の「カメラで相談.md」に残す1行（文字だけ。写真は Mac の中）"""
    head = "身だしなみ OK" if verdict == "ok" else "身だしなみ 直す所あり"
    label = "気になった所" if verdict == "ok" else "直す所"
    fixes = [f"{i.get('part', '')}：{i.get('note', '')}".strip("：") for i in items
             if isinstance(i, dict) and not i.get("ok") and i.get("part")]
    s = f"{head}：{' '.join(str(summary).split())[:60]}"
    if fixes:
        s += f"（{label}：" + "、".join(f[:30] for f in fixes[:4]) + "）"
    return s
