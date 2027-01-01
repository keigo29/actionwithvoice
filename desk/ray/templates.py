"""依頼のテンプレ：決まった形でくり返す頼みごとは、コードで中身を抜き出して、決まった依頼にする

プロンプト変換（rewrite.py）の最初の段。当たったら 7B は呼ばない（速い・数字が落ちない・毎回同じ形）。
テンプレは「やることの追加」「記録（睡眠・気分・体重）」「予定の確認」の3つだけ（Data/ray のログに何度も出たもの）。
間違ったテンプレは言い換えより悪いので、言葉ではっきり当たり、中身まで抜き出せたときだけ使う。
迷ったら None を返し、これまでの流れ（7B の言い換え）に任せる。
依頼には持ち主の言葉（下ごしらえ済み）も必ず添え、抜き出しの取りこぼしを Claude が補えるようにする。
書き方の決まりは Cmd の CLAUDE.md・README.md のとおり。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"

HEADER = "（Ray が決まった形にした依頼）"
SYNC = "Cmd を変えたら git pull --rebase してからコミットし、git push する。"


@dataclass
class Template:
    name: str                       # todo / record / schedule
    prompt: str                     # Claude に渡す依頼
    slots: dict = field(default_factory=dict)   # 抜き出した中身（ログ用）
    lines: list = field(default_factory=list)   # そのまま書く行（記録。Ray が自分で書くとき用）


def count(n: int) -> str:
    """数え方：9までは「2つ」、10からは「12件」（「12つ」とは言わない）"""
    return f"{n}つ" if n < 10 else f"{n}件"


def _n(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _day(d: date) -> str:
    return f"{d.isoformat()}（{WEEKDAYS[d.weekday()]}）"


def _daily(d: date) -> str:
    return d.strftime("%Y/%m/%d") + "/デイリー.md"


def _dates(text: str, now: datetime) -> list[date]:
    from .local import said_dates  # local が rewrite を読み込むので、ここで遅れて読む
    return [date.fromisoformat(d) for d in said_dates(text, now)]


def _projects(text: str, root: Path) -> list[str]:
    d = root / "Projects"
    if not d.is_dir():
        return []
    return [f.stem for f in sorted(d.glob("*.md"), key=lambda f: -len(f.stem))
            if len(f.stem) >= 2 and f.stem.lower() in text.lower()]


# ---------------------------------------------------------------- 1. やることの追加

_DEST = r"(?:AIに頼(?:みたい|む)こと(?:リスト)?|頼みたいこと(?:リスト)?|やること(?:リスト)?|ToDo(?:リスト)?|タスク(?:リスト)?|インボックス|inbox)"
_ADD = r"(?:追加|入れ|足し|足す|送っ|送る|書い|書き|書く|登録|積ん)(?![をがはの])"  # 「資料を送るを追加」の「送るを」は頼みの言葉ではない
_TODO_A = re.compile(_DEST + r"(?:に|へ)[、\s]*(.+?)(?:を|って)[、\s]*" + _ADD, re.I)
_TODO_B = re.compile(r"(?:^|[、。\s])([^、。]+?)を[、\s]*" + _DEST + r"(?:に|へ)[、\s]*" + _ADD, re.I)
_VAGUE = re.compile(r"^(?:これ|それ|あれ|さっきの|今の|その|この)(?:こと|やつ|話|件)?$")
_DUE = re.compile(r"まで|期限|締め?切")


def todo(text: str, root: Path, now: datetime) -> Template | None:
    m = _TODO_A.search(text) or _TODO_B.search(text)
    if not m:
        return None
    item = m.group(1).strip("、。 ")
    item = re.sub(r"^(?:この|あの)?(?:リスト|一覧)(?:に|へ)", "", item)
    if len(item) < 2 or _VAGUE.match(item):
        return None  # 「これを追加して」は、何のことかを 7B に解かせる
    dest_word = re.search(_DEST, text, re.I).group(0)
    if "頼" in dest_word:
        dest, where = "Notes/AIに頼むこと.md", "`## 頼みたいこと` の下（プロジェクトにはしない。WBS に出さないため）"
    elif (projects := [p for p in _projects(text, root) if re.search(re.escape(p) + r"の?" + _DEST, text, re.I)]):
        dest, where = f"Projects/{projects[0]}.md", "`## タスク` の下"  # 「副業のタスクに〜」のときだけ
    else:
        dest, where = "Inbox.md", "末尾（行き先の決まっていないやること）"
    due = ""
    days = _dates(text, now)
    if days and _DUE.search(text):
        due = days[0].isoformat()
        item = re.sub(r"^.*?(?:まで(?:に)?|期限|締め?切り?)[はが、\s]*", "", item).strip("、。 ") or item
    lines = [
        HEADER,
        "作業：やることを足す",
        f"足す先：{dest} の{where}",
        "書き方：`- [ ] 中身`" + (f"、行の末尾に ` 📅 {due}`" if due else "") + "。中身が2つ以上なら1行ずつ。ほかの行は変えない",
        f"中身：{item}",
    ]
    if due:
        lines.append(f"期限：{_day(date.fromisoformat(due))}")
    lines += [f"読むのは足す先のファイルだけ。{SYNC}", "終わったら、足したことを短く伝える。"]
    return Template("todo", "\n".join(lines), {"dest": dest, "item": item, "due": due})


# ---------------------------------------------------------------- 2. 記録（睡眠・気分・体重）

_RECORD = re.compile(r"記録|つけ(?:て|と)|メモ(?:し|っ)|書い(?:て|と)|残し|入れ(?:て|と)|足し(?:て|と)")
_WEIGHT = re.compile(r"体重[はがを]?[、\s]*(\d{2,3}(?:\.\d+)?)\s*(?:kg|キロ)?", re.I)
_MOOD = re.compile(r"気分[はがを]?[、\s]*([1-5])(?:\s*/\s*5|点)?(?!\d)")
_CLOCK = r"(\d{1,2})時(?:(半)|(\d{1,2})分)?(?:くらい|ぐらい|ごろ|頃)?に?"
_BED = re.compile(_CLOCK + r"(?:寝|眠)")
_WAKE = re.compile(_CLOCK + r"(?:起き|目が覚め|目覚め)")
_HOURS = re.compile(r"(\d{1,2}(?:\.\d+)?)時間(?:寝|眠|睡眠)|睡眠(?:時間)?[はが]?[、\s]*(\d{1,2}(?:\.\d+)?)時間")


def _clock(m: re.Match) -> tuple[int, int]:
    return int(m.group(1)) % 24, 30 if m.group(2) else int(m.group(3) or 0)


_DATE_NUM = re.compile(r"\d{1,4}\s*[年月日/]\s*(?:\d{1,2}\s*(?:[月日/]|$))?")


def body_lines(slots: dict) -> list[str]:
    """体の記録の行（README.md の決まりの形）"""
    out = []
    if "weight" in slots:
        out.append(f"- 体重 {slots['weight']}kg")
    if "mood" in slots:
        out.append(f"- 気分 {slots['mood']}/5")
    if "bed" in slots:
        out.append(f"- 睡眠 {slots['bed']}-{slots['wake']} {slots['hours']}時間")
    elif "hours" in slots:
        out.append(f"- 睡眠 {slots['hours']}時間")
    return out


def sleep_hours(bed: str, wake: str) -> str:
    (bh, bm), (wh, wm) = ((int(x) for x in t.split(":")) for t in (bed, wake))
    return f"{((wh * 60 + wm) - (bh * 60 + bm)) % (24 * 60) / 60:.1f}".rstrip("0").rstrip(".")


def record(text: str, root: Path, now: datetime) -> Template | None:
    t = _n(text)
    if not _RECORD.search(t):
        return None
    slots: dict = {}
    if (m := _WEIGHT.search(t)):
        slots["weight"] = m.group(1)
    if (m := _MOOD.search(t)):
        slots["mood"] = int(m.group(1))
    bed, wake, hours = _BED.search(t), _WAKE.search(t), _HOURS.search(t)
    if bed and wake:
        b, w = (f"{h}:{m:02d}" for h, m in (_clock(bed), _clock(wake)))
        slots.update(bed=b, wake=w, hours=sleep_hours(b, w))
    elif hours:
        slots["hours"] = hours.group(1) or hours.group(2)
    entries = body_lines(slots)
    if not entries:
        return None  # 何を書くか抜き出せないものは、テンプレにしない
    rest = t
    for rx in (_WEIGHT, _MOOD, _BED, _WAKE, _HOURS, _DATE_NUM):
        rest = rx.sub(" ", rest, count=0 if rx is _DATE_NUM else 1)
    if re.search(r"\d", rest):
        return None  # 使わなかった数が残った（「5段階で4」）：どれが値か決めつけず、読み取り（bodylog.py）か AI に任せる
    days = _dates(t, now)
    day = days[0] if days else now.date()
    slots["date"] = day.isoformat()
    lines = [
        HEADER,
        "作業：体の記録を書く",
        f"書く先：{_daily(day)} の `## メモ` の下（ファイルが無ければ Templates/デイリー.md の形で作る）",
        "書く行（このまま。前の行は消さない）：",
        *entries,
        "気分は `- 気分 4/5 ひとこと`、体重は `- 体重 70.5kg` の形（README.md の決まり）。睡眠は起きた日のデイリーに書く",
        f"読むのは書く先のファイルだけ。{SYNC}",
        "終わったら、書いた内容を短く伝える（睡眠時間を聞かれていたら、その時間も言う）。",
    ]
    return Template("record", "\n".join(lines), slots, entries)


# ---------------------------------------------------------------- 3. 予定の確認

_SCHED = re.compile(r"予定|スケジュール|カレンダー")
_EDIT = re.compile(r"追加|入れ|足し|変え|消し|削除|移し|ずらし|書い|書き|登録|キャンセル|直し|記録")
_ASK = re.compile(r"何|ある|教え|把握|確認|空い|いつ|どう|[？?]|知りたい|見せ|読ん|入って")
_NEXT = re.compile(r"次の|このあと|この後|これから")
_SCHED_MAX = 60  # 予定をたずねる言葉は短い。これより長い文は相談とみなす
_WEEK = re.compile(r"(今週|来週|再来週)(?![のは]?[月火水木金土日]曜)")


def schedule(text: str, root: Path, now: datetime) -> Template | None:
    t = _n(text)
    if len(t) > _SCHED_MAX or not (_SCHED.search(t) and _ASK.search(t)) or _EDIT.search(t):
        return None
    if re.search(r"天気|雨|気温", t):
        return None  # 「今日の予定と天気は？」：両方そろえて答えるのは AI に任せる（予定だけ答えると天気が抜ける）  # 長い相談文の「到着する予定だ」などを、予定の確認と取り違えない
    today = now.date()
    days = _dates(t, now)
    want, mode = "その日の予定を、時刻の順に答える", "day"
    if (w := _WEEK.search(t)) and not days:
        start = today - timedelta(days=today.weekday()) + timedelta(weeks={"今週": 0, "来週": 1, "再来週": 2}[w.group(1)])
        days = [start + timedelta(days=i) for i in range(7)]
        want, mode = "その週の予定を、日にちの順に答える", "week"
    elif _NEXT.search(t) and not days:
        days = [today, today + timedelta(days=1)]
        want, mode = f"今（{now.hour}:{now.minute:02d}）より後で、いちばん近い予定を答える", "next"
    elif not days:
        days = [today]
    days = days[:7]
    heads = "、".join(f"## {d.isoformat()}" for d in days)
    lines = [
        HEADER,
        "作業：予定を答える（読むだけ。ファイルは変えない）",
        f"今：{_day(today)} {now.hour}:{now.minute:02d}",
        "対象の日：" + "、".join(_day(d) for d in days),
        "読むファイル：" + "、".join(_daily(d) for d in days) + "（無いファイルは、その日のデイリーには予定なし）",
        f"ほかのノートは grep で見出し（{heads}）のある所だけ探す。全部は読まない",
        "予定の形：`- HH:MM 内容` か `- HH:MM-HH:MM 内容`（デイリーの `## 予定` の下か、日付の見出しの下）",
        f"答えること：{want}。予定が無ければ、無いと短く言う",
    ]
    return Template("schedule", "\n".join(lines), {"dates": [d.isoformat() for d in days], "mode": mode})


# ---------------------------------------------------------------- 筋トレの記録（その日に何をやったか。読むだけ）

_KIN = re.compile(r"筋トレ|トレーニング|ワークアウト|ジム")
_KIN_ASK = re.compile(r"ログ|記録|内容|メニュー|何|なに|やった|した|教え|見せ|確認|[？?]|は$|筋トレ$")
# 相談・まとめ・書き込みは AI に任せる（「11月の筋トレの報告とアドバイスをして」「筋トレを記録して」）
_KIN_NO = re.compile(r"アドバイス|報告|分析|推移|傾向|詳しく|比べ|おすすめ|考え|作って|組んで|記録して|つけて|追加|入れ|書い|書き|"
                     r"消|直|変え|グラフ|なぜ|どう(?:思|すれ|やっ)|べき|ため|今週|来週|先週|今月|先月|月の")
_KIN_MAX = 40


def workout(text: str, root: Path, now: datetime) -> Template | None:
    """「今日の筋トレのログは？」「昨日の筋トレは？」：その日の記録を Ray が読んで答える（2026-12-15）"""
    t = _n(text)
    if len(t) > _KIN_MAX or not (_KIN.search(t) and _KIN_ASK.search(t)) or _KIN_NO.search(t):
        return None
    days = _dates(t, now)
    if len(days) > 1:
        return None  # 何日分も：まとめは AI に任せる
    day = days[0] if days else now.date()
    prompt = "\n".join([HEADER, "作業：その日の筋トレの記録を答える（読むだけ。ファイルは変えない）", f"対象の日：{_day(day)}",
                        "読むファイル：Data/kintore/sets.csv"])
    log = bool(re.search(r"ログ|記録|やった|した", t))  # 記録とはっきり言ったか（言わなければ、まだの日は予定を答える）
    return Template("workout", prompt, {"date": day.isoformat(), "log": log})


# 筋トレの予定（次は何をする日か）。「予定」だけでカレンダーを見て「ありません」と答えていた（2026-12-26）
_KIN_PLAN = re.compile(r"予定|メニュー|(?:する|やる)(?:の|日|こと|[?。]?$)|(?:何|なに)を?(?:する|やる|すれば|やれば)|(?:次|つぎ|次回)の?(?:筋トレ|トレーニング|ジム)")
_KIN_PLAN_NO = re.compile(r"ログ|記録|履歴|やった|した|終わ|昨日|前回|予定[とや]|天気|必要|いらな|アプリ|理由|方針|料金|値段|近く|駅|100セット|座間")


def workout_plan(text: str, root: Path, now: datetime) -> Template | None:
    """「今日の筋トレ予定は？」「次の筋トレは？」：計画・メニュー・前回の記録から、Ray が答える"""
    t = _n(text)
    if len(t) > _KIN_MAX or not (_KIN.search(t) and _KIN_PLAN.search(t)) or _KIN_NO.search(t) or _KIN_PLAN_NO.search(t):
        return None
    days = _dates(t, now)
    if len(days) > 1 or (days and days[0] < now.date()):
        return None
    prompt = "\n".join([HEADER, "作業：次の筋トレの日とメニューを答える（読むだけ。ファイルは変えない）",
                        "読むファイル：Notes/筋トレの計画.md、Notes/筋トレメニュー.md、Data/kintore/sets.csv"])
    # 日を言わなければ「次の筋トレ」
    return Template("workout_plan", prompt, {"date": days[0].isoformat() if days else ""})


# ---------------------------------------------------------------- 天気・家計・やること（読むだけ。2026-12-15）
# ログで AI に何度も回っていた頼み。AI だと天気は最大 55 秒・groq は画面なし、収支は毎回形が違った

_ASKING = re.compile(r"何|なに|教え|見せ|確認|どう|[？?]|は$|知りたい|出して|報告|まとめ|ある")
# 作り方・直し方・相談の言葉が入ったら AI に任せる（「天気を読み上げられるようにするには」「節約のアドバイス」）
_HOWTO = re.compile(r"どうすれば|どうやって|方法|ように(?:して|する)|画面|機能|連携|コード|直し|直す|作っ|作る|アドバイス|"
                    r"節約|分析|なぜ|どうして|質|ため|べき|おすすめ")
_WEATHER_W = re.compile(r"天気|雨|気温|傘|晴れ|寒い|暑い")
_WEATHER_SPAN = re.compile(r"週間|週刊|今週|数日|3日|三日|この先|しばらく")
_MONEY_W = re.compile(r"収支|家計|支出|出費|いくら使")
_MONEY_EDIT = re.compile(r"記録|つけて|入れ|追加|足し|消し|直し|予算を")
_MONTH = re.compile(r"(\d{1,2})月|(先月|今月|前の月)")
_TODO_W = re.compile(r"やること|タスク|todo|TODO|ToDo")
_TODO_EDIT = re.compile(r"追加|入れ|足し|消し|削除|終わ|済|完了|チェック|進捗|残タスク|実現|移し|変え")
_DATA_MAX = 30


def weather(text: str, root: Path, now: datetime) -> Template | None:
    """「明日の天気は？」「今日何時に雨がやむ？」：その日の天気を Ray が取って答える"""
    t = _n(text)
    if len(t) > _DATA_MAX or not _WEATHER_W.search(t) or _HOWTO.search(t) or _SCHED.search(t) or "来週" in t:
        return None
    span = 3 if re.search(r"数日|3日|三日", t) else 7 if _WEATHER_SPAN.search(t) else 1
    if not (_ASKING.search(t) or re.search(r"やむ|止む|降る|降り|いる\b|要る|いつまで|何時まで", t)):
        return None
    days = [] if span > 1 else _dates(t, now)
    if len(days) > 1:
        return None
    day = days[0] if days else now.date()
    if not 0 <= (day - now.date()).days <= 6:
        return None  # 予報が無い日は AI に任せる
    stop = bool(re.search(r"やむ|止む|あがる|上がる|いつまで|何時まで", t)) and not re.search(r"雪|風|暑|寒", t)
    return Template("weather", "\n".join([HEADER, "作業：天気を答える（Ray が自分で取る）", f"対象の日：{_day(day)}"]),
                    {"date": day.isoformat(), "stop": stop, "days": span})


def money(text: str, root: Path, now: datetime) -> Template | None:
    """「11月の収支報告をして」「今月の家計はどう？」：その月の家計を Ray が数えて答える"""
    t = _n(text)
    if len(t) > _DATA_MAX + 10 or not _MONEY_W.search(t) or _HOWTO.search(t) or _MONEY_EDIT.search(t):
        return None
    if not _ASKING.search(t) and not re.search(r"収支表|収支票", t):
        return None
    m = _MONTH.search(t)
    y, mo = now.year, now.month
    if m and m.group(1):
        mo = int(m.group(1))
        if not 1 <= mo <= 12:
            return None
        if mo > now.month:
            y -= 1
    elif m and m.group(2) in ("先月", "前の月"):
        y, mo = (y - 1, 12) if mo == 1 else (y, mo - 1)
    detail = bool(re.search(r"詳し|くわし|細か", t))
    return Template("money", "\n".join([HEADER, "作業：家計を答える（Ray が自分で数える）", f"対象の月：{y}-{mo:02d}"]),
                    {"month": f"{y}-{mo:02d}", "detail": detail})


_MEAL_W = re.compile(r"カロリー|kcal|栄養|たんぱく|タンパク|蛋白|PFC|脂質|炭水化物|食べていい|食べられる|食べて良い", re.I)
_MEAL_ASK = re.compile(r"残り|あと|まだ|どのくらい|どれくらい|どんだけ|いくつ|何|なに|摂取|とれ|取れ|足り|超え|オーバー|[？?]|は$|教え")
# 仮の話・量つきの報告・書き込み・相談は AI に任せる（「ご飯300g食べたとして」「胸肉300g食べた」「食事を記録して」）
_MEAL_NO = re.compile(r"として|としたら|なら|もし|記録して|つけて|書い|書き|追加|入れて|足して|消|直|変え|アドバイス|おすすめ|メニュー|レシピ|"
                      r"なぜ|どうして|どうすれば|方法|計画|週|月|\d\s*(?:g|グラム|個|杯|本|枚|食)", re.I)
_MEAL_MAX = 50


def meal_log(text: str, root: Path, now: datetime) -> Template | None:
    """「すでに胸肉300g食べた」「朝のご飯200gも記録しといて」：食事ログのその日の行に書き足す（2026-12-21。meals.py）"""
    from .meals import report
    r = report(text, now.date())
    if not r:
        return None
    what = (f"{r.meal}：" if r.meal else "") + "・".join(r.items)
    return Template("meal_log", "\n".join([HEADER, "作業：食べたものを食事ログに書き足す", f"対象の日：{_day(r.day)}",
                                            "書く先：Notes/食事ログ.md（その日の行のメモ）", f"書く中身：{what}", SYNC]),
                    {"date": r.day.isoformat(), "meal": r.meal, "items": r.items, "said": _n(text)})


def meals(text: str, root: Path, now: datetime) -> Template | None:
    """「今日摂取していい残りのカロリーは？」：食事ログを Ray が読んで、目安から食べた分を引く（2026-12-21。meals.py）"""
    t = _n(text)
    if len(t) > _MEAL_MAX or not (_MEAL_W.search(t) and _MEAL_ASK.search(t)) or _MEAL_NO.search(t):
        return None
    days = _dates(t, now)
    if len(days) > 1:
        return None
    day = days[0] if days else now.date()
    if day > now.date():
        return None
    return Template("meals", "\n".join([HEADER, "作業：その日の残りのカロリーを答える（読むだけ）", f"対象の日：{_day(day)}",
                                         "読むファイル：Notes/食事ログ.md"]), {"date": day.isoformat()})


def todolist(text: str, root: Path, now: datetime) -> Template | None:
    """「今日やることは？」「今週のやることリストを教えて」：期限の近いやることを Ray が読んで答える"""
    t = _n(text)
    if len(t) > _DATA_MAX or not _TODO_W.search(t) or _HOWTO.search(t) or _TODO_EDIT.search(t):
        return None
    if not _ASKING.search(t) and not re.search(r"リスト$", t):
        return None
    if _projects(t, root):
        return None  # プロジェクトの名前つきは AI に任せる（進み具合の話が多い）
    within = 7 if re.search(r"今週|週|7日|一週間", t) else 0
    return Template("todolist", "\n".join([HEADER, "作業：やることを答える（読むだけ）", f"期限：{within}日以内"]),
                    {"within": within})


# ---------------------------------------------------------------- 4. 単発のリマインダー

def remind(text: str, root: Path, now: datetime) -> Template | None:
    from . import reminders  # 遅れて読む（循環を避ける）
    got = reminders.parse(text, now)
    if not got:
        return None
    when, what = got
    prompt = "\n".join([HEADER, "作業：リマインダー（Ray が自分で覚えて、時刻に知らせる。Cmd のファイルは変えない）",
                        f"いつ：{_day(when.date())} {when.hour}:{when.minute:02d}", f"内容：{what}",
                        "終わったら、いつ・何を知らせるかを短く言い返す。"])
    return Template("remind", prompt, {"at": when.isoformat(), "what": what})


def timer(text: str, root: Path, now: datetime) -> Template | None:
    from . import reminders
    got = reminders.parse_timer(text)
    if not got:
        return None
    what = {"set": f"{reminders.say_dur(got.get('seconds', 0))}のタイマーを始める", "clock": f"{got.get('hour')}時{got.get('minute')}分のアラームをかける", "cancel": "タイマーを止める", "cancel_clock": "アラームを止める", "alarms": "アラームを止めて、かけ直す", "restart": f"タイマーを止めて、{reminders.say_dur(got.get('seconds', 0))}で始め直す", "ask": "タイマーの残りを答える",
            "pause": "タイマーを一時停止する", "resume": "タイマーを再開する"}[got["op"]]
    prompt = "\n".join([HEADER, f"作業：{what}（Ray が自分で動かす。Cmd のファイルは変えない）", "終わったら、短く言い返す。"])
    return Template("timer", prompt, got)


_SHOT = re.compile(r"(?:画面|スクリーン)(?:を|の)?[、\s]*(?:撮|とっ|キャプチャ|スクショ)|キャプチャ|スクショ|スクリーンショット")
_SHOT_NO = re.compile(r"ウェブ|サイト|ページ|URL|このチャット|チャットの画面|どうやって|方法|できる|できない")  # 方法をたずねる・ほかのものの写真は、ここでは撮らない


def screenshot(text: str, root: Path, now: datetime) -> Template | None:
    t = _n(text)
    if len(t) > 40 or not _SHOT.search(t) or _SHOT_NO.search(t):
        return None
    prompt = "\n".join([HEADER, "作業：Mac の画面の写真を撮って、チャットに画像で出す（Ray が自分でする。Cmd のファイルは変えない）", "終わったら、撮ったことを短く伝える。"])
    return Template("screenshot", prompt, {})


RULES = (todo, record, meal_log, timer, screenshot, remind, workout_plan, schedule, workout, meals, weather, money, todolist)
RAY_ONLY = {"workout", "workout_plan", "meals", "weather", "money", "todolist"}  # AI への依頼の形にはしない（Ray が答えられなかったときは、ふつうの流れで AI へ）  # 先にあるほど優先（「予定をやることに追加」は todo）


def match(text: str, cmd_dir: str | Path, now: datetime | None = None) -> Template | None:
    """当たったテンプレの依頼（持ち主の言葉を最後に添える）。当たらなければ None"""
    n = (now or datetime.now(JST)).astimezone(JST)
    root = Path(cmd_dir).expanduser()
    for rule in RULES:
        try:
            t = rule(text, root, n)
        except Exception:  # テンプレの失敗で会話は止めない（これまでの流れに任せる）
            t = None
        if t:
            t.prompt += f"\n持ち主の言葉：{text}"
            return t
    return None
