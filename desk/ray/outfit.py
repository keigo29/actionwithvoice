"""今日の服の提案（2026-12-14）。クローゼットアプリの 👍/👎 と、今日の天気から選ぶ

- 使うもの：Cmd の Notes/クローゼット.md（台帳。「| outer-002 | 名前 | 色 | 季節 |」）と Data/closet/reviews.json（👍/👎）
- 学習は Mac の中だけ（数えるだけの小さなもの）。服の記録は Kaggle にも Gemini にも出さない。Claude も呼ばない
  考え方は Kaggle の「おすすめ」（レコメンド）の解き方と同じ：服ごと・組み合わせごとの 👍/👎 を、似た季節ほど重く数える
- 決め方：
  - 服ごと：(👍−👎) を数え、少ない数に振り回されないよう 2 件分の「ふつう」を足して割る
  - 組み合わせ（2着ずつ）も同じように数え、服ごとより重く見る（組み合わせが好きかどうかが大事なので）
  - 今の季節と違う季節の 👍/👎 は軽く（0.4倍）数える。台帳の季節が今に合わない服は選ばない
  - 最高気温が outer_below 度（既定18）より低ければアウターを入れる
  - 2日以内に着た服は少し下げる（同じ服ばかりにならないように）
"""

from __future__ import annotations

import itertools
import json
import re
from datetime import date, timedelta
from pathlib import Path

from .looks import ROW_RE

SLOTS = ("outer", "top", "bottom", "shoes")  # 選ぶ順（台帳の番号の頭。ほかの頭の服は選ばない）
SLOT_NAMES = {"outer": "アウター", "top": "トップス", "bottom": "ボトムス", "shoes": "靴"}
SEASONS = {12: "冬", 1: "冬", 2: "冬", 3: "春", 4: "春", 5: "春", 6: "夏", 7: "夏", 8: "夏", 9: "秋", 10: "秋", 11: "秋"}
ALL_SEASONS_RE = re.compile(r"通年|オール|all", re.I)
OTHER_SEASON = 0.4
PRIOR = 2.0
PAIR_WEIGHT = 1.5
RECENT_DAYS = 2
RECENT_PENALTY = 0.3
PER_SLOT = 8  # 組み合わせを数えるのは、服ごとの点が上の8着まで（数が多くても速く）
ASK_RE = re.compile(r"(?:今日|明日)?(?:は)?何(?:を)?着(?:よう|たら|れば|る|て)|服(?:を)?(?:選んで|決めて|考えて|提案)|"
                    r"コーデ(?:を)?(?:選んで|決めて|考えて|提案|して)|(?:今日|明日)の(?:服|コーデ)(?:は|どう|を)")


def ledger(root: Path) -> dict[str, dict]:
    """台帳 → {番号: {"slot", "kind", "name", "color", "season"}}（自分の写真は除く）"""
    try:
        text = (root / "Notes" / "クローゼット.md").read_text(encoding="utf-8")
    except OSError:
        return {}
    items, kind = {}, ""
    for line in text.splitlines():
        if line.startswith("## "):
            kind = line[3:].strip()
            continue
        m = ROW_RE.match(line)
        if m and kind and kind != "自分の写真":
            iid, name, color, season = m.groups()
            items[iid] = {"slot": iid.split("-")[0], "kind": kind, "name": name, "color": color, "season": season}
    return items


def reviews(root: Path) -> list[dict]:
    """reviews.json の 👍/👎（形が違う行は飛ばす）"""
    try:
        data = json.loads((root / "Data" / "closet" / "reviews.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for r in data.get("reviews", []) if isinstance(data, dict) else []:
        if (isinstance(r, dict) and r.get("vote") in (1, -1) and isinstance(r.get("items"), list)
                and re.match(r"^\d{4}-\d{2}-\d{2}$", str(r.get("date", "")))):
            out.append({"date": r["date"], "items": [str(x) for x in r["items"]], "vote": r["vote"]})
    return out


def season_of(d: date) -> str:
    return SEASONS[d.month]


def fits(item: dict, season: str) -> bool:
    s = item.get("season") or ""
    return not s or season in s or bool(ALL_SEASONS_RE.search(s))


class Scores:
    """服ごと・組み合わせごとの点（-1〜1 くらい）"""

    def __init__(self, revs: list[dict], season: str):
        item_sum, item_w, pair_sum, pair_w = {}, {}, {}, {}
        for r in revs:
            w = 1.0 if season_of(date.fromisoformat(r["date"])) == season else OTHER_SEASON
            ids = sorted(set(r["items"]))
            for i in ids:
                item_sum[i] = item_sum.get(i, 0.0) + w * r["vote"]
                item_w[i] = item_w.get(i, 0.0) + w
            for a, b in itertools.combinations(ids, 2):
                pair_sum[(a, b)] = pair_sum.get((a, b), 0.0) + w * r["vote"]
                pair_w[(a, b)] = pair_w.get((a, b), 0.0) + w
        self.item = {i: item_sum[i] / (item_w[i] + PRIOR) for i in item_sum}
        self.pair = {p: pair_sum[p] / (pair_w[p] + PRIOR) for p in pair_sum}

    def pair_of(self, a: str, b: str) -> float:
        return self.pair.get((a, b) if a < b else (b, a), 0.0)


def suggest(root: Path, today: date, max_temp: float | None, outer_below: float = 18) -> dict | None:
    """今日のおすすめ {"items": [番号…], "liked_pair": bool, "outer": bool}。台帳か 👍 が無ければ None"""
    items, revs = ledger(root), reviews(root)
    if not items or not any(r["vote"] == 1 for r in revs):
        return None
    season = season_of(today)
    sc = Scores(revs, season)
    recent = {i for r in revs if 0 <= (today - date.fromisoformat(r["date"])).days <= RECENT_DAYS for i in r["items"]}
    want_outer = (max_temp < outer_below) if max_temp is not None else season in ("冬", "秋")

    def own(i: str) -> float:
        return sc.item.get(i, 0.0) - (RECENT_PENALTY if i in recent else 0.0)

    pools = []
    for slot in SLOTS:
        if slot == "outer" and not want_outer:
            continue
        pool = [i for i, it in items.items() if it["slot"] == slot and fits(it, season)]
        if pool:
            pools.append(sorted(pool, key=lambda i: (-own(i), i))[:PER_SLOT])
    if not pools:
        return None
    best, best_score = None, float("-inf")
    for combo in itertools.product(*pools):
        s = sum(own(i) for i in combo) + PAIR_WEIGHT * sum(sc.pair_of(a, b) for a, b in itertools.combinations(combo, 2))
        if s > best_score:
            best, best_score = combo, s
    liked_pair = any(sc.pair_of(a, b) > 0 for a, b in itertools.combinations(best, 2))
    return {"items": list(best), "liked_pair": liked_pair, "outer": want_outer}


def max_temp_today(cfg: dict, today: date, weather=None) -> float | None:
    if weather is None:
        from . import visuals
        weather = visuals.weather
    try:
        w = weather(cfg, {"date": today.isoformat(), "every": 3})
        return float(w["max"]) if isinstance(w, dict) and w.get("max") is not None else None
    except Exception:  # noqa: BLE001  天気が取れなくても、季節で選ぶ
        return None


def spoken(cfg: dict, today: date, weather=None, when: str = "今日") -> str:
    """声で答える文（「@画面 table」つき）。台帳が無ければ ""（ほかの頼みと同じように回す）。👍 が無ければ、そう言う"""
    root = Path(cfg["cmd_dir"]).expanduser()
    if not ledger(root):
        return ""
    temp = max_temp_today(cfg, today, weather)
    got = suggest(root, today, temp, float(cfg.get("outfit", {}).get("outer_below", 18)))
    if got is None:
        return ("服を選ぶには、クローゼットアプリのいいねがいります。"
                "コーデにいいねや、いまいちを付けていくと、好みを覚えて選べるようになります。")
    items = ledger(root)
    picked = [items[i] for i in got["items"]]
    rows = [[SLOT_NAMES.get(it["slot"], it["kind"]), it["name"], it["color"]] for it in picked]
    panel = "@画面 table " + json.dumps({"title": f"{today.month}月{today.day}日の服", "columns": ["", "服", "色"],
                                         "rows": rows}, ensure_ascii=False)
    names = "に、".join(f"{it['color']}の{it['name']}" if it["color"] else it["name"] for it in picked)
    head = f"{when}は最高{temp:g}度なので、" if temp is not None else f"{when}は、"
    why = "前にいいねを付けた組み合わせです。" if got["liked_pair"] else "いいねの多い服から選びました。"
    return f"{panel}\n{head}{names}がおすすめです。{why}"


def wanted(text: str) -> bool:
    return bool(ASK_RE.search(text.strip()))


def day_asked(text: str, today: date) -> tuple[date, str]:
    return (today + timedelta(days=1), "明日") if "明日" in text else (today, "今日")
