"""予定とその日のメモを足す頼み：AI は言葉を分けるだけ、書くのは Ray（2027-01-01）

「あしたの10時、あ、違う、11時に打ち合わせを入れて」のような頼みは、前は全部 Codex がファイルを開いて書いていた。
- 学習に使わない無料枠の AI に「予定かメモか・日付・時刻・中身」だけを返させる（bodylog.py と同じ分け方）
- 日付・時刻・言葉を本当に言ったかを、ここで確かめる。言っていないものがあれば、書く前に「〜でよいですか？」と聞く
- 足りなければ聞き返す。書くのは actions.Actions.jot（決まった形で、その日のデイリーに足すだけ。書きかえ・削除はしない）
- 受け持ちの外（やること・プロジェクト・書きかえ・前の話を指す頼み）と、AI が使えないときは、これまでどおり Codex → Claude
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata

from . import facecheck
from .bodylog import said_numbers
from .route import PERSONAL_ID_RE, said_dates

MAX_CHARS = 200   # これより長い頼みは、まとめが要ることが多い：Codex へ
MAX_ITEMS = 5
MAX_ASKS = 2      # 続けて聞き返すのは、ここまで
SORRY = "すみません、読み取れませんでした。日にちと時刻と内容を、続けて言ってください。"
WEEK = "月火水木金土日"

_ADD = r"(?:入れ(?:て|と)|追加|登録|足し(?:て|と)|書い(?:て|と)|書き込|書きこ|記録し)"
_TIME = r"(?:[\d一二三四五六七八九十]+時|\d{1,2}:\d{2})"
EVENT_RE = re.compile(rf"(?:予定|カレンダー|スケジュール).*{_ADD}|{_ADD}.*(?:予定|カレンダー|スケジュール)|{_TIME}.*{_ADD}")
MEMO_RE = re.compile(r"メモ(?:して|しと|っと|っといて|に.*(?:書|残|足|入れ|追加|記録))|デイリー.*(?:書|残|足し|入れ|追加|記録)|観察.*(?:書|残|メモ|記録)")
# ほかの係か Codex の仕事。中身にこの言葉があるだけのこともあるが、そのときも Codex が書けるので広めに外す
OTHER_RE = re.compile(
    r"アラーム|タイマー|リマインド|起こして|知らせて|プロジェクト|ナレッジ|ノート|やること|タスク|to ?do|インボックス|inbox|期限|締め?切"
    r"|変更|変え|書き?[換替か]え|直して|修正|ずらし|消して|消しと|削除|取り?消|完了|終わった|チェック|体重|気分|睡眠|寝て|寝た|起きた|家計|食事|食べた|リスト"
    r"|メール|google|グーグル|アプリ|コード|ソース|悩み|思いついた|まとめ|要点|要約|議事録|調べ|検索|画面|プロンプト|報告|マークダウン|作って|[\d一二三四五]行"
    r"|予約を?(?:入れ|し|取|と)|[？?]\s*$|ですか|ますか|たっけ|だっけ", re.I)
# 前の話・見ているものを指す：中身が文の外にある。やり取りを読める Codex へ
POINT_RE = re.compile(r"これ|それ|あれ|この|その|あの|ここ|そこ|さっき|先ほど|今の|いまの|上の|前の話|以上")
# 無料枠には、学習しない段でも渡さない
SECRET_RE = re.compile(r"パスワード|暗証|口座番号|マイナンバー|合言葉|api ?キー|秘密鍵|カード番号", re.I)

_PAST_DAY = re.compile(r"昨日|きのう|一昨日|おととい|先週|夕べ|ゆうべ|昨夜")
_TODAY = re.compile(r"今日|きょう|今夜|今晩|今朝|このあと|本日")
_DAY_WORD = re.compile(r"今週|来週|週末|今月|来月|月末|月初|年末|年始|来年|曜|日後|日に|日の|日は|日、|週間後")
_PM = re.compile(r"午後|夜|夕方|今晩|晩に|昼の[1-5一二三四五]時")
_AM = re.compile(r"午前|朝")
_NEG = re.compile(r"ない|なかっ|ません|なくて|ずに")

PROMPT = """あなたは、声の頼みから予定とメモを抜き出す係です。JSON を1つだけ返します。説明は書きません。ファイルに書くのは別の係です。

今：{now}（{week}曜日）
{context}持ち主の言葉：「{text}」

返す形：
{{"items": [{{"do": "event か memo か ask か pass", "date": "YYYY-MM-DD か null", "time": "HH:MM か null", "end": "HH:MM か null", "text": "中身"}}]}}

do の種類
- event：カレンダーに予定を足す。日にち・始まりの時刻・中身の3つが要る
- memo：その日のメモを足す。中身が要る。date は、日を言っていなければ null
- ask：event か memo だが、日にち・時刻・中身のどれかが足りない、いくつにも取れる、ありえない日付。text に、足りないことだけを聞く短い文（「何時からですか？」）
- pass：それ以外（質問・変更・削除・完了・やることリスト・体重や気分・機械の操作・予約や送信の代行・雑談）

決まり
- 頼みが2つあれば items に2つ。1つでも決められなければ ask を1つだけ
- 時刻は24時間。言い直していたら、最後に落ちついたほうだけ
- 推測で日にち・時刻を作らない。「来週のどこか」は日にちが足りない
- text は、持ち主の言葉のまま。頼みの言葉（「入れて」「メモして」）・日にち・時刻だけを外す。まとめない、言いかえない、足さない
- 「観察として」と言ったメモは「観察：やったこと → 起きたこと」の形にする"""


def _n(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def wanted(text: str) -> bool:
    """予定かメモを足す頼みらしいか（言葉だけで決める。違えば AI が pass を返す）"""
    t = _n(text).strip()
    if not t or len(t) > MAX_CHARS or "\n" in t or t.startswith("添付画像"):
        return False
    if OTHER_RE.search(t) or POINT_RE.search(t) or not may_send(t):
        return False
    if MEMO_RE.search(t):
        rest = re.sub(r"(?:今日の?|デイリーの?|に|を|へ|と|って|、|。|レイ)*(?:メモ|デイリー)\S*?(?:して|しと\S*|っと\S*|書\S*|残\S*|ください|お願い\S*)[。.!]?", "", t)
        return len(rest) >= 3 or bool(EVENT_RE.search(t))  # 「メモして」だけ：中身は前の話にある
    return bool(EVENT_RE.search(t))


def may_send(text: str) -> bool:
    return not (PERSONAL_ID_RE.search(text) or SECRET_RE.search(text) or facecheck.TOPIC_RE.search(text))


def prompt(text: str, now: dt.datetime, before: str = "", asked: str = "") -> str:
    """before・asked：聞き返したときの、はじめの頼みと、レイが聞いたこと"""
    quote = str.maketrans("", "", "「」")
    context = f"はじめの頼み：「{before.translate(quote)}」\nレイが聞いたこと：「{asked.translate(quote)}」\n（次の言葉は、その答え。はじめの頼みと合わせて読む）\n" if before else ""
    return PROMPT.format(now=now.strftime("%Y-%m-%d %H:%M"), week=WEEK[now.weekday()], context=context, text=text.translate(quote))


def parse(raw: str) -> list[dict] | None:
    """AI の返事を取り出す。JSON でなければ None"""
    m = re.search(r"\{.*\}", raw or "", re.S)
    try:
        items = json.loads(m[0]).get("items") if m else None
    except (ValueError, AttributeError):
        return None
    return items if isinstance(items, list) and items and len(items) <= MAX_ITEMS and all(isinstance(i, dict) for i in items) else None


def _dates(text: str, today: dt.date) -> tuple[set[dt.date], bool]:
    """（言った日にち, 日にちの言葉があったか）。月日だけで過ぎた日は、来年のその日も入れる"""
    out = set()
    for s in said_dates(text, dt.datetime.combine(today, dt.time(12))):
        d = dt.date.fromisoformat(s)
        out.add(d)
        if d < today and not _PAST_DAY.search(text) and d.year == today.year and not re.search(r"\d{4}[-/年]", text):
            try:
                out.add(d.replace(year=d.year + 1))
            except ValueError:
                pass
    out |= {today + dt.timedelta(days=int(n)) for n in re.findall(r"(\d{1,3})日後", text)}
    if _TODAY.search(text):
        out.add(today)
    return out, bool(out or _DAY_WORD.search(text))


def _impossible(text: str) -> str:
    """「2月30日」のような、無い日付"""
    for mo, da in re.findall(r"(\d{1,2})[月/](\d{1,2})日?", text):
        try:
            dt.date(2024, int(mo), int(da))  # うるう年：2月29日は、ある年があるので通す
        except ValueError:
            return f"{mo}月{da}日"
    return ""


def _time(v) -> str | None:
    m = re.fullmatch(r"(\d{1,2}):([0-5]\d)", str(v or "").strip())
    return f"{int(m[1]):02d}:{m[2]}" if m and int(m[1]) < 24 else None


def _time_ok(hm: str, text: str, said: set[float]) -> bool:
    h, m = (int(x) for x in hm.split(":"))
    if h % 12 not in {int(x) % 12 for x in said if x == int(x) and x <= 24}:
        return False
    if m and not (m in said or (m == 30 and "半" in text)):
        return False
    if h < 6 and not re.search(r"午前|朝|深夜|夜|未明|明け方|0\d:", text):
        return False  # 「あしたの3時」は、たいてい15時：夜中と読んだら聞く
    pm, am = bool(_PM.search(text)), bool(_AM.search(text))
    return pm == am or (h >= 12 or h < 5 if pm else h < 12)


def _words(text: str) -> set[str]:
    """漢字・カタカナ・英数字のまとまり（ひらがなは、語尾が変わりやすいので見ない）"""
    return set(re.findall(r"[一-龯々]+|[ァ-ヴー]+|[a-z]+|\d+", re.sub(r"(?<=\d),(?=\d{3})", "", _n(text).lower())))


def check(items: list[dict] | None, text: str, now: dt.datetime) -> dict:
    """AI の返した項目を確かめる。text は持ち主の言葉ぜんぶ（聞き返したときは、はじめの頼みも）
    返すのは {"type": "write", "items", "sure"}／{"type": "ask", "text"}／{"type": "pass"}"""
    other = {"type": "pass"}
    if not items or any(i.get("do") not in ("event", "memo", "ask") for i in items):
        return other
    t, today = _n(text), now.date()
    bad = _impossible(t)
    if bad:
        return {"type": "ask", "text": f"{bad}は、ありません。何日ですか？"}
    asks = [str(i.get("text") or "").strip() for i in items if i["do"] == "ask"]
    if asks:
        q = re.sub(r"\s+", "", asks[0])[:60]
        return {"type": "ask", "text": q if re.search(r"[？?]$", q) else (q.rstrip("。") + "？" if q.endswith(("か", "か。")) else "日にちと時刻と内容を教えてもらえますか？")}
    said, (dates, day_said) = said_numbers(t), _dates(t, today)
    flat = re.sub(r"[\s,]", "", t.lower())
    sure, out = True, []
    for i in items:
        body = re.sub(r"\s+", " ", str(i.get("text") or "")).strip().lstrip("-・ ").rstrip("。")
        if not body:
            return {"type": "ask", "text": "内容は、何にしますか？"}
        if len(body) > MAX_CHARS or re.match(r"[#\[>|]", body):
            return other
        sure = sure and all(w in flat or w == "観察" for w in _words(body))  # 言っていない言葉が入った
        try:
            day = dt.date.fromisoformat(str(i.get("date") or ""))
        except ValueError:
            day = None
        item = {"do": i["do"], "text": body}
        if i["do"] == "event":
            start, end = _time(i.get("time")), _time(i.get("end"))
            if not day or not day_said:  # 日にちを言っていないのに AI が入れた日は、使わない
                return {"type": "ask", "text": "何日の予定ですか？"}
            if not start or not said:
                return {"type": "ask", "text": "何時からですか？"}
            sure = sure and _time_ok(start, t, said) and (not end or (end > start and _time_ok(end, t, said | {(float(start[:2]) + x) % 24 for x in said if "時間" in t})))
            if day < today:  # 年末の「1月7日」は、来年の1月7日
                day = next((d for d in dates if d > today and (d.month, d.day) == (day.month, day.day)), day)
            if (day, start) < (today, now.strftime("%H:%M")):
                sure = False  # もう過ぎた時刻：午後のつもりか、来年のつもりかもしれない
            item.update(time=start, end=end or "")
        day = day or today
        if abs((day - today).days) > 400:
            return {"type": "ask", "text": "何日ですか？"}
        if i["do"] == "memo" and not dates:
            sure = sure and (day == today or day_said)
        elif day not in dates and not (i["do"] == "memo" and day == today):
            sure = sure and not dates and bool(re.search(rf"(?<!\d){day.day}日(?!後|間)", t)) and day >= today
        item["date"] = day.isoformat()
        out.append(item)
    if all(i["do"] == "memo" for i in out):  # メモは、数と打ち消しを落としたら意味が変わる
        whole = _n("".join(i["text"] for i in out)).replace(",", "")
        rest = re.sub(r"\d{1,2}月\d{1,2}日の?|\d+日後|\d{4}-\d\d-\d\d", "", t.replace(",", ""))
        sure = sure and all(n in whole for n in re.findall(r"\d+(?:\.\d+)?", rest)) and bool(_NEG.search(rest)) == bool(_NEG.search(whole))
    return {"type": "write", "items": out, "sure": sure}


def read(free, text: str, now: dt.datetime, before: str = "", asked: str = "") -> dict | None:
    """AI に分けさせて、確かめる。AI が使えなければ None"""
    if free is None or not hasattr(free, "plain"):
        return None
    items = parse(free.plain(prompt(text, now, before, asked)))
    return None if items is None else check(items, f"{before}\n{text}" if before else text, now)


def line(item: dict) -> str:
    """デイリーに書く1行（Cmd の README の形）"""
    if item["do"] == "event":
        return f"- {item['time']}{'-' + item['end'] if item['end'] else ''} {item['text']}"
    return f"- {item['text']}"


def say(items: list[dict], today: dt.date) -> str:
    """「明日15時、歯医者」"""
    from .actions import say_day, say_time
    out = []
    for i in items:
        day = say_day(dt.date.fromisoformat(i["date"]), today)
        if i["do"] == "event":
            out.append(f"{day}の{say_time(i['time'])}{'から' + say_time(i['end']) + 'まで' if i['end'] else ''}に「{i['text']}」")
        else:
            out.append(f"{day}のメモに「{i['text']}」")
    return "、".join(out)
