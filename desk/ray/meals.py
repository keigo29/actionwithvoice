"""今日の残りのカロリー（2026-12-21）：Cmd の Notes/食事ログ.md を Ray が読んで、目安から食べた分を引く

「今日摂取していい残りのカロリーは？」が、調べもの（ウェブ）や Codex に回り、
食事ログに書いてあるのに「記録が見つからない」「目標と食事の内容が必要」と返していた。
- 目安：「## 運用ルール」の、取り消し線の無い「目安」の行（1日約2,150kcal、たんぱく質130〜150g …）
- 食べた分：その日の行の「合計kcal」「たんぱく質」が埋まっていればそれを使う。空なら、メモの食べ物を下の表で数える
- 表に無い食べ物は数えず、「数えていないもの」として言う（作った数字は言わない）
数字はすべて目安（日本食品標準成分表をもとにした、よくある量の値）。ファイルは変えない（読むだけ）
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

LOG = "Notes/食事ログ.md"

# 名前, 100g あたり (kcal, たんぱく質, 脂質, 炭水化物), 1つ分のグラム（「1個」「1食分」「1杯」など。量の無いときも1つ分）
FOODS: list[tuple[str, tuple[float, float, float, float], float]] = [
    (r"サラダチキン", (105, 24.0, 1.4, 0.4), 110),
    (r"(?:鶏)?(?:胸|むね|ムネ)肉(?:[(（]?皮(?:つき|付き|あり)[)）]?)", (133, 21.3, 5.9, 0.1), 250),
    (r"(?:鶏)?(?:胸|むね|ムネ)肉", (105, 23.3, 1.9, 0.1), 250),
    (r"ささみ|ササミ", (98, 23.9, 0.8, 0.1), 50),
    (r"レトルトカレー", (90, 2.6, 5.0, 10.0), 180),
    (r"おにぎり|お握り", (170, 2.7, 0.6, 38.0), 110),
    (r"ご飯|ごはん|ゴハン|白米|白飯|ライス", (156, 2.5, 0.3, 37.1), 150),
    (r"オートミール", (350, 13.7, 5.7, 69.1), 30),
    (r"食パン", (248, 8.9, 4.1, 46.4), 60),
    (r"(?:ゆで|茹で)?(?:卵|たまご|玉子|タマゴ)", (142, 12.2, 10.2, 0.4), 50),
    (r"納豆", (190, 16.5, 10.0, 12.1), 45),
    (r"豆腐", (73, 7.0, 4.9, 1.5), 150),
    (r"プロテイン|ザバス|SAVAS", (380, 73.0, 5.0, 13.0), 30),
    (r"ギリシャヨーグルト|ギリシャ", (95, 10.0, 0.2, 13.0), 113),
    (r"ヨーグルト", (56, 3.6, 3.0, 4.9), 100),
    (r"牛乳", (61, 3.3, 3.8, 4.8), 200),
    (r"バナナ", (93, 1.1, 0.2, 22.5), 100),
    (r"(?:鮭|サーモン)", (124, 22.3, 4.1, 0.1), 80),
    (r"(?:ツナ缶|ツナ)", (70, 16.0, 0.7, 0.2), 70),
]
_COUNT_G = {"杯": None, "膳": 150, "個": None, "枚": None, "本": None, "パック": None, "食": None, "切れ": None,
            "丁": 300, "缶": None, "袋": None}
_NUM = r"(\d+(?:\.\d+)?|半|一|二|三|四|五)"
_KANJI = {"半": 0.5, "一": 1, "二": 2, "三": 3, "四": 4, "五": 5}
_AMOUNT = re.compile(r"^[\s:：]*(?:を|が)?\s*(?:" + _NUM + r"\s*(g|グラム|kg|キロ)|" + _NUM + r"\s*(" + "|".join(_COUNT_G) + r")分?)")
_AMOUNT_ANY = re.compile(_NUM + r"\s*(?:(g|グラム|kg|キロ)|(" + "|".join(_COUNT_G) + r")分?)")
# 食べ物の名前と量のほかに、これだけなら付いていてよい（「ご飯茶碗1杯」「胸肉皮なし」）。ほかの言葉があれば別の料理とみなし、数えない
_EXTRA_OK = re.compile(r"[のをもはでに、\s]|茶碗|茶わん|大盛り?|普通盛り?|並盛り?|小盛り?|皮なし|皮無し|ゆで|茹で|焼き|蒸し|一人前|1人前|分|約|くらい|ぐらい")
_NOTE = re.compile(r"[(（]([^)）]*)は含まない[)）]")
_SKIP = re.compile(r"予定|仮定|未確定|未記録|(?<!皮)なし|抜き|食べてない|食べていない")
_TARGET_KCAL = re.compile(r"約?\s*([\d,]+)\s*kcal", re.I)
_RANGE = r"約?\s*(\d+)(?:\s*[〜~-]\s*(\d+))?\s*g"
_TARGETS = {"protein": re.compile(r"たんぱく質" + _RANGE), "fat": re.compile(r"脂質" + _RANGE),
            "carbs": re.compile(r"炭水化物" + _RANGE)}
NUTRIENTS = (("protein", "たんぱく質"), ("fat", "脂質"), ("carbs", "炭水化物"))


@dataclass
class Item:
    name: str     # メモに書いてあった言い方（「胸肉300g」）
    grams: float
    kcal: float
    protein: float
    fat: float
    carbs: float


def _num(s: str) -> float:
    return _KANJI.get(s) or float(s)


def _norm(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def target(text: str) -> dict | None:
    """「## 運用ルール」の、いまの目安（取り消し線の無い最初の「目安」の行）。kcal が無ければ None"""
    for line in _norm(text).splitlines():
        s = line.strip()
        if not s.startswith("-") or "~~" in s or "目安" not in s or "旧" in s:
            continue
        m = _TARGET_KCAL.search(s)
        if not m:
            continue
        out = {"kcal": float(m.group(1).replace(",", ""))}
        for key, rx in _TARGETS.items():
            r = rx.search(s)
            if r:
                lo = float(r.group(1))
                out[key] = (lo, float(r.group(2)) if r.group(2) else lo)
        return out
    return None


def day_row(text: str, day: dt.date) -> dict | None:
    """その日の表の行（「12/21（月）」「2026-12-21（月）」のどちらでも）。無ければ None"""
    keys = {day.isoformat(), f"{day.month}/{day.day}", f"{day.month:02d}/{day.day:02d}", f"{day.month}/{day.day:02d}",
            f"{day.month:02d}/{day.day}"}
    for line in _norm(text).splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5:
            continue
        head = re.split(r"[(（\s]", cells[0], 1)[0]
        if head in keys:
            return {"kcal": cells[1], "protein": cells[2], "memo": cells[4]}
    return None


def _filled(cell: str) -> float | None:
    """「約2,250」「約99g」→ 数。空・「-」・予定だけなら None"""
    m = re.search(r"([\d,]+(?:\.\d+)?)", cell or "")
    return float(m.group(1).replace(",", "")) if m else None


def items(memo: str) -> tuple[list[Item], list[str]]:
    """メモの食べ物を数える。返すのは（数えたもの、数えていないもの）。予定・仮定の文は数えない"""
    found: list[Item] = []
    unknown: list[str] = []
    memo = re.sub(r"[(（][^)）]*(?:予定|仮定|未確定)[^)）]*[)）]", "", _norm(memo))  # 「（予定：昼・夜は胸肉中心）」は数えない
    for part in re.split(r"[、,。・+＋/]|\s+と\s*|(?<=[gグ個杯本枚食膳])と", memo):
        part = re.sub(r"^(?:朝|昼|夜|夕|間食|おやつ|夜食)\s*[:：]?\s*", "", part.strip())
        if not part or _SKIP.search(part):
            continue
        for pattern, (kcal, p, f, c), unit in FOODS:
            m = re.search(pattern, part)
            if not m:
                continue
            rest = part[:m.start()] + " " + part[m.end():]
            a = _AMOUNT_ANY.search(rest)
            if a:
                rest = rest[:a.start()] + rest[a.end():]
            if _EXTRA_OK.sub("", rest):
                unknown.append(part)  # 「とんかつとご飯」：ご飯だけ数えると少なく出る
                break
            grams = unit
            if a and a.group(2):
                grams = _num(a.group(1)) * (1000 if a.group(2) in ("kg", "キロ") else 1)
            elif a and a.group(3):
                per = _COUNT_G.get(a.group(3)) or unit
                grams = _num(a.group(1)) * per
            k = grams / 100
            found.append(Item(part, grams, kcal * k, p * k, f * k, c * k))
            break
        else:
            unknown.append(part)
    return found, unknown


def _round(x: float, step: int) -> int:
    return int(round(x / step) * step)


def _say_range(lo: float, hi: float, step: int = 5) -> str:
    lo, hi = max(0, _round(lo, step)), max(0, _round(hi, step))
    return f"約{lo:,}" if lo == hi else f"約{lo:,}〜{hi:,}"


def answer(root: Path, day: dt.date, today: dt.date) -> tuple[str, dict] | None:
    """（返事の文、記録用の数）。食事ログが無い・目安が読めないときは None（AI に任せる）"""
    path = Path(root).expanduser() / LOG
    if not path.is_file():
        return None
    text = path.read_text(encoding="utf-8")
    goal = target(text)
    if not goal:
        return None
    label = "今日" if day == today else "昨日" if day == today - dt.timedelta(days=1) else f"{day.month}月{day.day}日"
    row = day_row(text, day)
    eaten, unknown = items(row["memo"]) if row else ([], [])
    total_kcal = _filled(row["kcal"]) if row else None
    total_p = _filled(row["protein"]) if row else None
    from_table = total_kcal is not None
    if not from_table:
        if not eaten:
            said = f"{label}の食事は、まだ食事ログに記録されていません。目安は1日約{goal['kcal']:,.0f}キロカロリーです。"
            return said, {"eaten": 0, "unknown": unknown}
        total_kcal = sum(i.kcal for i in eaten)
        total_p = sum(i.protein for i in eaten)
    sums = {"protein": total_p, "fat": None if from_table else sum(i.fat for i in eaten),
            "carbs": None if from_table else sum(i.carbs for i in eaten)}
    left = goal["kcal"] - total_kcal
    rows = [["カロリー", f"約{goal['kcal']:,.0f}kcal", f"約{_round(total_kcal, 10):,}kcal",
             f"約{_round(left, 10):,}kcal" if left > 0 else f"約{_round(-left, 10):,}kcal 多い"]]
    spoken = []
    for key, name in NUTRIENTS:
        if key not in goal or sums[key] is None:
            continue
        lo, hi = goal[key]
        have = sums[key]
        rows.append([name, f"{_say_range(lo, hi)}g", f"約{_round(have, 1)}g",
                     f"{_say_range(lo - have, hi - have)}g" if hi - have > 0 else "とれています"])
        if key == "protein":
            spoken.append(f"たんぱく質はあと{_say_range(lo - have, hi - have)}グラムです。" if hi - have > 0 else "たんぱく質は目安に届いています。")
    table = {"title": f"{label}の残りの目安", "columns": ["項目", "1日の目安", "食べた分", "残り"], "rows": rows}
    import json
    if day != today:  # 過ぎた日は「残り」ではなく、食べた量と目安との差
        diff = f"目安より約{_round(abs(left), 10):,}キロカロリー{'少なめ' if left > 0 else '多め'}です。"
        head, spoken = f"{label}は約{_round(total_kcal, 10):,}キロカロリーでした。{diff}", []
    elif left > 0:
        head = f"{label}の残りは、約{_round(left, 10):,}キロカロリーです。"
    else:
        head = f"{label}は、目安を約{_round(-left, 10):,}キロカロリー超えています。"
    what = "" if from_table else "食事ログの" + "、".join(re.sub(r"(\d)\s*g\b", r"\1グラム", i.name) for i in eaten) + "から数えました。"
    # 合計が表に書いてあるときは、その数を使ったので、数えていないものは言わない
    if from_table:  # 表の合計を使った：Ray が書き添えた「（〇〇は含まない）」だけ言う
        unknown = [n for x in _NOTE.findall(row["kcal"]) for n in x.split("・")]
    miss = f"{'、'.join(unknown)}は、量やカロリーが分からないので数えていません。" if unknown else ""
    said = ("@画面 table " + json.dumps(table, ensure_ascii=False) + "\n" + head
            + "".join(spoken) + what + miss)
    return said, {"kcal": round(total_kcal), "left": round(left), "items": [i.name for i in eaten], "unknown": unknown,
                  "from_table": from_table}


# ---------------------------------------------------------------- 食べたものを記録する（2026-12-21）
# 「朝のご飯200gも記録しといて」に「画面に出しました」と返して、食事ログに書いていなかった。
# 言った食べ物を、その日の行のメモに書き足す。合計kcal・たんぱく質は、メモの全部が数えられるときだけ「約」で埋める
# （分からないものがあれば空欄のまま。決まり：分からないものは埋めない）。表に数があれば、足した分を足す

MEALS = {"朝": "朝", "今朝": "朝", "昼": "昼", "夜": "夜", "夕": "夜", "晩": "夜", "夕方": "夜", "間食": "間食", "おやつ": "間食", "夜食": "夜食"}
_ATE = re.compile(r"(?:を|も|は)?\s*(?:食べ(?:た|ました|ちゃった|てしまった)|食った|飲んだ|飲みました)")
_LOG_VERB = re.compile(r"(?:を|も|は)?\s*(?:食事ログに|ログに)?\s*(?:記録|つけ|付け|書い|書き|入れ|足し|追加)")
_LEAD = re.compile(r"^(?:(?:すでに|もう|さっき|また|(?:今日|きょう|昨日|きのう)[はの]?|あと|それと|それから|追加で)[、\s]*)+")
_MEAL_HEAD = re.compile(r"^(今朝|夕方|間食|おやつ|夜食|朝|昼|夜|夕|晩)(?:(?:ご飯|ごはん|飯)(?=に|は|で)|の(?=\D))?(?:に|は|で|の)?[、\s]*")
_ASKING = re.compile(r"[?？]|何|なに|どのくらい|どれくらい|いくつ|残り|として|なら|もし|たい|ていい|られる|できる|か[なね]?$|べき|方法|どう")
_TAIL_OK = re.compile(r"(?:ください|下さい|[たてといおくしちゃっますよねだ])*")  # 「しといて」「しておいて」「した」「ました」
# 「と」「や」は、漢字・カタカナ・数・単位のあとだけで区切る（「とんかつ」「ひとくち」は区切らない）
_ITEM_SPLIT = re.compile(r"[、,+＋・]|(?<=[\u4e00-\u9fff\u30a0-\u30ffgG\d])[とや]")
REPORT_MAX = 50
ITEM_MAX = 20


@dataclass
class Report:
    day: dt.date
    meal: str          # 朝・昼・夜・間食・夜食。言わなければ ""
    items: list[str]   # 「ご飯200g」


def _food_like(item: str) -> bool:
    return any(re.search(p, item) for p, _, _ in FOODS)


def report(text: str, today: dt.date) -> Report | None:
    """「すでに胸肉300g食べた」「朝のご飯200gも記録しといて」→ 記録する中身。食べた報告でなければ None"""
    t = _norm(text).strip().rstrip("。.!！")
    if not t or len(t) > REPORT_MAX or _ASKING.search(t):
        return None
    ate = _ATE.search(t)
    cut = ate or _LOG_VERB.search(t)
    if not cut or not _TAIL_OK.fullmatch(t[cut.end():].strip(" 、")):
        return None  # 「食べたけど」「記録の仕方」：報告や頼みの終わり方ではない
    day = today - dt.timedelta(days=1) if re.match(r"^(?:昨日|きのう)", t) else today
    body = _LEAD.sub("", t[:cut.start()]).strip(" 、")
    meal = ""
    m = _MEAL_HEAD.match(body)
    if m and body[m.end():]:
        meal, body = MEALS[m.group(1)], body[m.end():]
        if re.match(r"^(?:ご飯|ごはん)(?:\d|[一二三半])", body) is None and re.match(r"^(?:ご飯|ごはん)(?:に|は|で)", body):
            body = re.sub(r"^(?:ご飯|ごはん)(?:に|は|で)[、\s]*", "", body)
    body = re.sub(r"(\d)\s*グラム", r"\1g", body)
    items = [re.sub(r"^(?:を|も|は|の)|(?:を|も|は)$", "", x.strip()) for x in _ITEM_SPLIT.split(body)]
    items = [x for x in items if x]
    if not items or any(len(x) > ITEM_MAX for x in items):
        return None
    if re.search(r"(?:食事|ご飯|ごはん)(?:記録|ログ)|^(?:これ|それ|この|その|今の)", body):
        return None  # 「この食事記録を記録して」：何を書くかは AI に任せる
    if not ate and not meal and not any(_food_like(x) for x in items):
        return None  # 「〇〇を記録して」は、食べ物のときだけ
    if not ate and "飲ん" not in t and not meal and not _food_like(items[0]):
        return None
    if ate and "飲ん" in ate.group(0) and not all(_food_like(x) for x in items):
        return None  # 「薬飲んだ」は食事ではない
    return Report(day, meal, items)


_WEEKDAYS = "月火水木金土日"


def _week_section(day: dt.date) -> tuple[str, list[str]]:
    start = day - dt.timedelta(days=day.weekday())
    end = start + dt.timedelta(days=6)
    head = f"## {start.isoformat()}週（{start:%m/%d}〜{end:%m/%d}）"
    rows = [f"| {d:%m/%d}（{_WEEKDAYS[d.weekday()]}） | | | | |" for d in (start + dt.timedelta(days=i) for i in range(7))]
    return head, ["", head, "", "| 日付 | 合計kcal | たんぱく質 | 重い食事 | メモ |", "|---|---|---|---|---|"] + rows


def _row_index(lines: list[str], day: dt.date) -> int | None:
    for i, line in enumerate(lines):
        if line.lstrip().startswith("|") and day_row(line, day):
            return i
    return None


def _fill(cell: str, add: float, total: float | None, unit: str = "", missing: list[str] | None = None) -> str:
    """表の合計の欄：数があれば足した分を足す（数えられない物は「（〇〇は含まない）」と書き添える）。
    空なら、メモ全部が数えられたときだけ total で埋める"""
    have = _filled(cell)
    if have is not None and not re.search(r"予定|未確定", cell):
        names = [n for x in _NOTE.findall(cell) for n in x.split("・")] + list(missing or [])
        return f"約{have + add:,.0f}{unit}" + (f"（{'・'.join(names)}は含まない）" if names else "")
    if not cell.strip() or cell.strip() == "-":
        return f"約{total:,.0f}{unit}" if total is not None else cell.strip()
    return cell.strip()


def write(text: str, rep: Report) -> tuple[str, str, str | None]:
    """食事ログの文に書き足す。返すのは（新しい文、書いた行かまとまり、前の行（足しただけなら None））"""
    lines = text.rstrip("\n").split("\n")
    i = _row_index(lines, rep.day)
    added_block: list[str] = []
    if i is None:
        head, block = _week_section(rep.day)
        at = next((k for k, l in enumerate(lines) if l.strip() == head), None)
        if at is None:
            lines += block
            added_block = block[1:]
            i = _row_index(lines, rep.day)
        else:  # 週の節はあるのに、その日の行が無い：表の最後に足す
            end = at + 1
            while end < len(lines) and not lines[end].startswith("## "):
                end += 1
            last = max(k for k in range(at, end) if lines[k].lstrip().startswith("|"))
            lines.insert(last + 1, f"| {rep.day:%m/%d}（{_WEEKDAYS[rep.day.weekday()]}） | | | | |")
            i = last + 1
            added_block = [lines[i]]
    old = lines[i]
    cells = [c.strip() for c in old.strip().strip("|").split("|")]
    while len(cells) < 5:
        cells.append("")
    new_part = (f"{rep.meal}：" if rep.meal else "") + "・".join(rep.items)
    memo = cells[4]
    cells[4] = f"{memo}{'' if not memo or memo.endswith(('。', '、')) else '。'}{new_part}" if memo else new_part
    got, missing = items("、".join(rep.items))
    all_items, unknown = items(cells[4])
    total_k = sum(x.kcal for x in all_items) if all_items and not unknown else None
    total_p = sum(x.protein for x in all_items) if all_items and not unknown else None
    cells[1] = _fill(cells[1], sum(x.kcal for x in got), total_k, missing=missing)
    cells[2] = _fill(cells[2], sum(x.protein for x in got), total_p, "g")
    lines[i] = "| " + " | ".join(cells) + " |"
    new_text = "\n".join(lines) + "\n"
    if added_block:
        block = [lines[i] if l == old else l for l in added_block]
        return new_text, "\n".join(block), None
    return new_text, lines[i], old
