"""筋トレの予定：その日が筋トレの日か、次はどのメニューか（読むだけ。AI は使わない。2026-12-26）

「今日の筋トレ予定は?」に、カレンダーだけを見て「今日の予定はありません」、記録だけを見て「記録はありません」と答えていた。
- 筋トレの日：Notes/筋トレの計画.md の `## 週の形` の表（曜日と時間）。デイリーに筋トレの予定があれば、そちらを先に見る
- メニュー：Notes/筋トレメニュー.md。まわす順番も、このノートの「A → B → … の順にまわす」から読む
- 次のメニュー：Data/kintore/sets.csv の最後の日の種目が、いちばん重なるメニューの次（休んでも、とばさない）
どれかが読めなければ None（AI に任せる）
"""

from __future__ import annotations

import csv
import datetime as dt
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

MENU = "Notes/筋トレメニュー.md"
PLAN = "Notes/筋トレの計画.md"
SETS = "Data/kintore/sets.csv"
WEEK = "月火水木金土日"
EVENT_RE = re.compile(r"筋トレ|トレーニング|ジム|上半身|下半身")


@dataclass
class Item:
    name: str
    sets: str    # 「2セット」
    target: str  # 「5〜8回 130kg」


def _key(name: str) -> str:
    """「上半身 • 序」と「上半身・序」、「加重クランチ（体幹）」と「加重クランチ」を同じとみなす"""
    return re.sub(r"\(.*?\)|[\s・•·]", "", unicodedata.normalize("NFKC", name))


def spoken(name: str) -> str:
    """「上半身 • 序」→「上半身の序」（記号は声に出さない）"""
    return re.sub(r"\s*[・•·]\s*", "の", name)


def menus(root: Path) -> dict[str, list[Item]]:
    out: dict[str, list[Item]] = {}
    name = ""
    for line in (root / MENU).read_text(encoding="utf-8").split("\n"):
        if line.startswith("## "):
            name = line[3:].strip()
            out[name] = []
        elif name and line.startswith("- "):
            cols = [c.strip() for c in line[2:].split("／")]
            m = re.search(r"\s*(\d+セット)$", cols[0])
            out[name].append(Item(cols[0][:m.start()] if m else cols[0], m[1] if m else "", cols[1] if len(cols) > 1 else ""))
    return {k: v for k, v in out.items() if v}


def order(root: Path, names: list[str]) -> list[str]:
    """まわす順番（メニューの名前で）。1つでもメニューに無ければ空"""
    head = (root / MENU).read_text(encoding="utf-8").split("\n## ")[0]
    m = re.search(r"([^。\n]*→[^。\n]*?)\s*の順", head)
    if not m:
        return []
    by = {_key(n): n for n in names}
    got = [by.get(_key(x)) for x in m[1].split("→")]
    return got if all(got) else []


def gym_days(root: Path) -> dict[int, str]:
    """筋トレの曜日（月曜が 0）と始まる時刻"""
    m = re.search(r"^## 週の形\n(.*?)(?=^## |\Z)", (root / PLAN).read_text(encoding="utf-8"), re.M | re.S)
    rows = re.findall(r"^\|\s*([月火水木金土日])\s*\|\s*(\d{1,2}:\d{2})", m[1], re.M) if m else []
    return {WEEK.index(w): t for w, t in rows}


def history(root: Path) -> dict[str, dict[str, tuple[float, int]]]:
    """日付 → 種目 → いちばん重いセット（重さ, 回数）。ウォームアップは数えない"""
    out: dict[str, dict[str, tuple[float, int]]] = {}
    with (root / SETS).open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("kind") not in ("normal", ""):
                continue
            try:
                best = (float(r.get("weight_kg") or 0), int(float(r.get("reps") or 0)))
            except ValueError:
                continue
            day = out.setdefault(r["date"], {})
            k = _key(r["exercise"])
            day[k] = max(day.get(k, (0.0, 0)), best)
    return out


def which(done: set[str], table: dict[str, list[Item]], names: list[str]) -> str | None:
    """その日にやった種目が、いちばん重なるメニュー（重なりの割合で比べる）。半分も重ならなければ None"""
    def score(n: str) -> float:
        want = {_key(i.name) for i in table[n]}
        return len(done & want) / len(done | want)
    best = max(names, key=score)
    want = {_key(i.name) for i in table[best]}
    return best if len(done & want) * 2 >= min(len(done), len(want)) else None


def plan(root: Path, day: dt.date | None, today: dt.date, events: list[dict]) -> dict | None:
    """day：聞かれた日（None は「次の筋トレ」）。events：デイリーなどの予定"""
    if not all((root / p).is_file() for p in (MENU, PLAN, SETS)):
        return None
    table = menus(root)
    names = order(root, list(table))
    week = gym_days(root)
    hist = history(root)
    past = sorted(d for d in hist if d <= today.isoformat())
    if not names or not week or not past:
        return None
    last = which(set(hist[past[-1]]), table, names)
    if not last:
        return None  # 順番にないメニューをした日：どこから続けるかは AI に任せる
    booked = {e["date"]: e for e in events if EVENT_RE.search(e["title"]) and e["date"] >= today.isoformat()}
    done_today = past[-1] == today.isoformat()

    def at(d: dt.date) -> str | None:
        """その日が筋トレの日なら時刻（時刻の無い予定は空の文字）。違えば None"""
        if d.isoformat() in booked:
            return booked[d.isoformat()].get("start") or ""
        return week.get(d.weekday())

    start = today + dt.timedelta(days=1 if done_today else 0)
    nxt = next((d for i in range(14) if at(d := start + dt.timedelta(days=i)) is not None), None)
    target = day if day and at(day) is not None and not (done_today and day == today) else nxt
    if not target:
        return None
    # あいだの筋トレの日も、予定どおりやるとして数える
    between = sum(at(start + dt.timedelta(days=i)) is not None for i in range((target - start).days))
    menu = names[(names.index(last) + 1 + between) % len(names)]
    recent = {k: (d, v) for d in past for k, v in hist[d].items()}  # 種目ごとの、いちばん新しい記録
    return {"asked": day, "target": target, "time": at(target), "menu": menu, "items": table[menu], "done_today": done_today,
            "last": last, "last_day": dt.date.fromisoformat(past[-1]), "between": between,
            "recent": {i.name: recent.get(_key(i.name)) for i in table[menu]}}
