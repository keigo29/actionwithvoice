"""体の記録（気分・体重・睡眠）の、読み取りと言い直し

言い方ごとのルールを足し続けても、知らない言い方が来るたびに間違える（2026-12-30：「5段階で4」を5と書き、「4ね」を雑談にした）。
- はっきりした文（数の候補が1つに決まる）だけ、ルール（templates.record）ですぐ書く
- あいまいなら、学習に使わない無料枠の AI に「値だけ」を返させる。書くのは Ray。範囲と、その数を本当に言ったかを、ここで確かめる
- 確かめきれなければ「気分は4でよいですか？」と聞く。書いたすぐあとの言い直しも、直前の記録を渡して同じ形で読む
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata

from . import templates
from .route import WRITE_CMD_RE

FIX_SEC = 180     # 記録してから、言い直しを受ける秒数
DOWN = {"type": "down"}  # 読み取りの AI が使えなかった
MAX_CHARS = 120   # これより長い文は、記録や言い直しではなく話
AGAIN = "気分は、1から5の数で教えてください。"
NAMES = {"mood": "気分", "weight": "体重", "sleep": "睡眠"}
TOPIC_RE = re.compile(r"気分|体重|睡眠|寝|眠|起き")
# 言い直しかもしれない：数か、打ち消しの言葉がある（無ければ AI に聞かない）
MAYBE_FIX_RE = re.compile(r"\d|[一二三四五六七八九十]|違|ちが|じゃな|ではな|間違|まちが|訂正|(?:^|[、。\s])(?:いち|に|さん|よん|し|ご)(?:$|[、。\sでだね])")
NEGATE_RE = re.compile(r"違|ちが|いや|じゃな|ではな|間違|まちが|訂正|直して")
_AGREE_RE = re.compile(r"で(?:いい|よい|良い|大丈夫)(?:です|よ|ね)*(?:[。.!、\s]|$|(?=\d))")
_bare_len = re.compile(r"[、。.!\s]")
_REQUEST_RE = re.compile(r"[?？]|教え|見せ|何|なに|(?<![あこそど])いつ|どこ|どう|なぜ|なんで|誰|だれ|いくら|どれ|とは|について|天気|予定|やること|タスク|アラーム|タイマー"
                         r"|オン|オフ|モード|レイ|Ray|気分|体重|睡眠|お願い|ください|下さい|ほしい|って$|[てで][。.!]?$|は[。.!]?$", re.I)
_KANJI = {c: i for i, c in enumerate("〇一二三四五六七八九")}
_KANA = {"いち": 1, "さん": 3, "よん": 4, "ろく": 6, "なな": 7, "はち": 8, "きゅう": 9, "じゅう": 10}
_KANA_ALONE = {"に": 2, "し": 4, "ご": 5}

PROMPT = """あなたは、声の文字起こしから体の記録の値を抜き出す係です。JSON を1つだけ返します。説明は書きません。

今：{now}
{context}持ち主の言葉：「{text}」

返す形：
{{"type": "record か fix か none", "mood": 数か null, "weight": 数か null, "bed": "HH:MM" か null, "wake": "HH:MM" か null, "hours": 数か null, "date": "YYYY-MM-DD", "sure": true か false}}

決まり
- mood は気分で、1から5までの5段階。「5段階で」「5点満点で」「5分の」の5は、ものさしなので値ではない
- weight は体重（キロ）、bed は寝た時刻、wake は起きた時刻、hours は眠った時間の長さ（時刻を言わず、長さだけ言ったとき）
- 言い直していたら、最後に落ちついた値だけにする（「3かな、いや4」は 4）
- 言っていない値は null。推測で埋めない。date は、日を言っていなければ今日
- type は、持ち主が自分の気分・体重・睡眠の値を伝えていれば record、直前の記録を直していれば fix、それ以外（質問・別の頼み・計算・時刻の予約・雑談）は none
- 直前の記録があり、値を短く言っただけなら（「4ね」「70.5だよ」）fix。直す項目だけを入れ、ほかは null
- どの値か迷うときは sure を false にする"""


def said_numbers(text: str) -> set[float]:
    """文の中で本当に言った数（漢字・かなも）。AI が作った数を書かないための照らし合わせに使う"""
    t = unicodedata.normalize("NFKC", text)
    out = {float(x) for x in re.findall(r"\d+(?:\.\d+)?", t)}
    for m in re.findall(r"[〇一二三四五六七八九十]+", t):
        if "十" in m:
            a, _, b = m.partition("十")
            out.add(float(_KANJI.get(a, 1) * 10 + _KANJI.get(b, 0)))
        else:
            out.add(float("".join(str(_KANJI[c]) for c in m)))
    out |= {float(v) for k, v in _KANA.items() if k in t}
    bare = re.sub(r"[。、！？!?\s]|かな|です|くらい|ぐらい|だよ|ね$", "", t)
    if bare in _KANA_ALONE:
        out.add(float(_KANA_ALONE[bare]))
    return out


def _time(v) -> str | None:
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(v or "").strip())
    return f"{int(m[1]) % 24}:{m[2]}" if m and int(m[1]) <= 24 and int(m[2]) < 60 else None


def _num(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def check(d: dict, text: str, today: dt.date, last: dict | None = None) -> dict | None:
    """AI の返した値を確かめる → {"type", "slots", "sure"}。記録でも言い直しでもなければ None"""
    kind = str(d.get("type") or "")
    if kind not in ("record", "fix") or (kind == "fix" and not last):
        return None
    said, sure, slots = said_numbers(text), d.get("sure") is not False, {}
    mood, weight, hours = _num(d.get("mood")), _num(d.get("weight")), _num(d.get("hours"))
    if mood is not None and 1 <= mood <= 5:
        slots["mood"] = min(5, int(mood + 0.5))  # 記録は1〜5の整数
        sure = sure and any(int(x + 0.5) == slots["mood"] for x in said)
    if weight is not None and 20 <= weight <= 300:
        slots["weight"] = f"{weight:g}"
        sure = sure and weight in said
    bed, wake = _time(d.get("bed")), _time(d.get("wake"))
    for t in (bed, wake):
        if t:  # 「11時に寝た」は 23:00 になる
            sure = sure and int(t.split(":")[0]) % 12 in {int(x) % 12 for x in said}
    if kind == "fix" and (bed or wake) and last:  # 片方だけ直した：もう片方は、直前の記録のまま
        bed, wake = bed or last.get("bed"), wake or last.get("wake")
    if bed and wake:
        slots.update(bed=bed, wake=wake, hours=templates.sleep_hours(bed, wake))
    elif hours is not None and 0 < hours <= 24:
        slots["hours"] = f"{hours:g}"
        sure = sure and (hours in said or hours - 0.5 in said)  # 「7時間半」
    if not slots:
        return None
    try:
        day = dt.date.fromisoformat(str(d.get("date") or ""))
    except ValueError:
        day = today
    if day > today or (today - day).days > 31:
        day, sure = today, False
    slots["date"] = last["date"] if kind == "fix" else day.isoformat()
    return {"type": kind, "slots": slots, "sure": sure}


def say(slots: dict) -> str:
    out = []
    if "weight" in slots:
        out.append(f"体重は{slots['weight']}キロ")
    if "mood" in slots:
        out.append(f"気分は{slots['mood']}")
    if "bed" in slots:
        out.append(f"睡眠は{_say_time(slots['bed'])}から{_say_time(slots['wake'])}まで")
    elif "hours" in slots:
        out.append(f"睡眠は{slots['hours']}時間")
    return "、".join(out)


def _say_time(t: str) -> str:
    h, m = t.split(":")
    return f"{int(h)}時" + ("" if m == "00" else "半" if m == "30" else f"{int(m)}分")


def wanted(text: str) -> bool:
    """体の記録を書く頼みらしいか（「体重の記録を見せて」は入らない）"""
    t = unicodedata.normalize("NFKC", text)
    return len(t) <= MAX_CHARS and bool(TOPIC_RE.search(t) and WRITE_CMD_RE.search(t) and said_numbers(t))


def maybe_fix(text: str) -> bool:
    t = unicodedata.normalize("NFKC", text)
    return len(t) <= MAX_CHARS and bool(MAYBE_FIX_RE.search(t))


def agrees(text: str, slots: dict) -> bool:
    """「気分は4でよいですか？」への「4でいいです」か。4で→「読んで」の聞き違いと、聞き返した声が混ざったのも受ける
    （2026-12-31：「気分は読んでよいですか?読んでいいです…」を、記録を読む頼みにした）"""
    t = unicodedata.normalize("NFKC", text)
    if slots.get("mood") == 4:
        t = re.sub(r"読んで(?=いい|よい|良い|大丈夫)", "4で", t)
    if "読んで" in t:
        return False  # 4 と聞いていないのに「読んでいい」：記録を読む話かもしれない
    if not _AGREE_RE.search(t) or NEGATE_RE.search(t):
        return False
    said = said_numbers(t)
    return not said or ("mood" in slots and said == {float(slots["mood"])})


def aside(text: str) -> bool:
    """Ray が聞いた答えでも、頼み・質問でもない話（まわりの会話を拾った）らしいか。短い言葉と、頼みらしい文は入れない"""
    t = unicodedata.normalize("NFKC", text).strip()
    return len(_bare_len.sub("", t)) >= 6 and not _REQUEST_RE.search(t)


def read(free, text: str, now: dt.datetime, asked: str = "", last: dict | None = None) -> dict | None:
    """AI に値だけを読ませる。asked：Ray が聞いたこと。last：直前の記録。記録でも言い直しでもなければ None、AI が使えなければ DOWN"""
    if free is None or not hasattr(free, "plain"):
        return DOWN
    context = f"レイが聞いたこと：「{asked}」（持ち主の言葉は、その答えのことが多い）\n" if asked else ""
    if last:
        context += f"直前の記録（さっきレイが書いた）：{say(last)}（{last['date']}）\n"
    out = free.plain(PROMPT.format(now=now.strftime("%Y-%m-%d %H:%M"), context=context, text=text.replace("「", "").replace("」", "")))
    m = re.search(r"\{.*\}", out or "", re.S)
    try:
        d = json.loads(m[0]) if m else None
    except ValueError:
        d = None
    return check(d, text, now.date(), last) if isinstance(d, dict) else DOWN


def guess_mood(text: str, today: dt.date) -> dict | None:
    """AI が使えないときの、気分の見当（最後に言った数）。かならず聞き返してから書く"""
    n = [int(x) for x in re.findall(r"(?<![\d.])[1-5](?![\d.時分])", unicodedata.normalize("NFKC", text))]
    return {"type": "record", "slots": {"mood": n[-1], "date": today.isoformat()}, "sure": False} if n and len(text) <= 40 else None
