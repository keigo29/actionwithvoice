"""RayChat のタブ（カレンダー・やること・お金・筋トレ）：Cmd のクローンを読んで、画面に出す形にする

- 読むのは Ray を動かす Mac の Cmd（[cmd_dir]）。外のサービスには何も渡さない（AI も呼ばない）
- 読む前に、裏で git pull する（1分に1回まで。待たせない）
- 書くのは2つだけ：やることを終わったことにする（[ ]→[x]、戻す）と、Inbox にやることを足す。書いたら Ray がコミットする
- 書き方は Cmd の README.md の決まりのまま（MD Workstation と同じものが読める）
"""

from __future__ import annotations

import csv
import datetime as dt
import json
import re
import threading
import time
from pathlib import Path

from . import actions, news, visuals

PULL_SEC = 60
TITLE_MAX = 200
MENU_FILE = "Notes/筋トレメニュー.md"
# 書き方の見本が入っているノート（やることや予定として出さない）
EXAMPLE_FILES = {"README.md", "AGENTS.md", "CLAUDE.md"}
EXAMPLE_DIRS = ("Design/", "Templates/")


def _example(rel: str) -> bool:
    return rel in EXAMPLE_FILES or rel.startswith(EXAMPLE_DIRS)


def _fenced(lines: list[str]) -> set[int]:
    """コードの囲み（```）の中の行番号（1から）"""
    out, inside = set(), False
    for n, l in enumerate(lines, 1):
        if l.lstrip().startswith("```"):
            inside = not inside
            out.add(n)
        elif inside:
            out.add(n)
    return out


def _month(s: str | None) -> str:
    return s if s and re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", s) else visuals.today().strftime("%Y-%m")


def _shift(month: str, n: int) -> str:
    y, m = map(int, month.split("-"))
    k = y * 12 + m - 1 + n
    return f"{k // 12:04d}-{k % 12 + 1:02d}"


class Views:
    def __init__(self, cfg: dict, pull=actions.pull_first, save=actions.save, clock=time.monotonic, diary=None):
        self.cfg = cfg
        self.root = Path(cfg["cmd_dir"]).expanduser()
        self.pull, self.save, self.clock = pull, save, clock
        if diary is None:
            from .diary import Diary
            diary = Diary(cfg, save=save, pull=pull)
        self.diary = diary  # 記録タブの日記（行った場所とデイリー）
        self.news = news.SHARED
        self.exported = -1e9
        self.pulled = -1e9
        self.lock = threading.Lock()

    # ------------------------------------------------------------ 読む

    def refresh(self) -> None:
        """裏で Cmd を最新にする（iPhone や MD Workstation で書いた分も出るように）。待たせない"""
        if self.clock() - self.pulled < PULL_SEC:
            return
        self.pulled = self.clock()
        threading.Thread(target=self.pull, args=(self.root,), daemon=True).start()

    def get(self, kind: str, params: dict) -> dict | None:
        fn = {"calendar": self.calendar, "todos": self.todos, "money": self.money, "workout": self.workout,
              "diary": self.diary.day, "news": self.news_view, "diary-photo": self.photo,
              "diary-setup": lambda p: self.diary.setup()}.get(kind)
        if not fn:
            return None
        self.refresh()
        try:
            return fn(params)
        except Exception as e:  # noqa: BLE001 1つのタブが読めなくても、ほかは動く
            return {"error": f"読めませんでした（{e}）"}

    def news_view(self, params: dict) -> dict:
        d = self.news.get(news.read_settings(self.root))
        # 読んだニュースを Cmd の Data/news.json に置く（1時間に1回まで。コミットを増やしすぎない）
        if d["items"] and self.clock() - self.exported >= news.EXPORT_SEC:
            self.exported = self.clock()
            try:
                with self.lock:
                    p = news.export_json(self.root, d)
                self.save(self.cfg, p, "RayChat：ニュースのデータを更新")
            except OSError as e:
                print(f"ニュースのデータを Cmd に置けませんでした：{e}")
        return d

    def news_save(self, d: dict) -> tuple[bool, str]:
        """選んだ出どころ・用語を Notes/ニュースの設定.md に書く"""
        s, why = news.clean_settings(d)
        if s is None:
            return False, why
        with self.lock:
            self.pull(self.root)
            p = news.write_settings(self.root, s)
        self.save(self.cfg, p, "RayChat：ニュースの設定を変える")
        return True, ""

    def calendar(self, params: dict) -> dict:
        month = _month(params.get("month"))
        d = visuals.calendar(self.root, {"range": "month", "date": f"{month}-01"})
        d["events"] = [e for e in d["events"] if not _example(e.get("source", ""))]
        d["month"], d["prev"], d["next"] = month, _shift(month, -1), _shift(month, 1)
        return d

    def _colors(self) -> dict[str, str]:
        out = {}
        for p in sorted((self.root / "Projects").glob("*.md")) if (self.root / "Projects").is_dir() else []:
            c = str(visuals.frontmatter(visuals.read(p)).get("color", "")).strip("\"' ")
            if re.fullmatch(r"#[0-9a-fA-F]{3,8}", c):
                out[p.stem] = c
        return out

    def todos(self, params: dict) -> dict:
        t = visuals.today().isoformat()
        lines: dict[str, list[str]] = {}
        fences: dict[str, set[int]] = {}
        items = []
        for i in visuals.collect_todos(self.root):
            if _example(i["source"]):
                continue
            if i["source"] not in lines:
                lines[i["source"]] = visuals.read(self.root / i["source"]).splitlines()
                fences[i["source"]] = _fenced(lines[i["source"]])
            if i["line"] not in fences[i["source"]]:
                items.append(i)
        out = []
        for i in items:
            if i["done"] and not params.get("done"):
                continue
            src = lines[i["source"]]
            i["raw"] = src[i["line"] - 1] if 0 < i["line"] <= len(src) else ""
            i["overdue"] = bool(i["due"]) and i["due"] < t and not i["done"]
            out.append(i)
        out.sort(key=lambda i: (i["done"], i["due"] or "9999", i["source"], i["line"]))
        progress: dict[str, dict] = {}
        for i in items:
            if i["project"]:
                d = progress.setdefault(i["project"], {"name": i["project"], "done": 0, "total": 0})
                d["total"] += 1
                d["done"] += i["done"]
        return {"today": t, "items": out[:500], "projects": sorted(progress.values(), key=lambda d: d["name"]),
                "colors": self._colors()}

    def money(self, params: dict) -> dict:
        p = self.root / "Data" / "kakei.json"
        if not p.exists():
            return {"error": "Data/kakei.json がありません"}
        data = json.loads(visuals.read(p))
        month = _month(params.get("month"))
        base = visuals.kakei(self.root, {"month": month})
        accounts = {a.get("id"): a for a in data.get("accounts", []) if isinstance(a, dict)}
        labels = {**visuals.KAKEI_LABELS, "other-in": "その他の収入", "salary": "給料", "bonus": "賞与"}
        txs = []
        for t in data.get("txs", []):
            if str(t.get("date", "")).startswith(month):
                txs.append({"date": t.get("date"), "type": t.get("type"), "amount": int(t.get("amount", 0)),
                            "category": labels.get(t.get("category"), t.get("category") or "未分類"),
                            "memo": str(t.get("memo") or "")[:80],
                            "account": (accounts.get(t.get("accountId")) or {}).get("name", "")})
        txs.sort(key=lambda t: (t["date"], t["amount"]), reverse=True)
        months = []
        for k in range(5, -1, -1):  # 6か月の出入り
            m = _shift(month, -k)
            inc = sum(int(t.get("amount", 0)) for t in data.get("txs", []) if str(t.get("date", "")).startswith(m) and t.get("type") == "income")
            exp = sum(int(t.get("amount", 0)) for t in data.get("txs", []) if str(t.get("date", "")).startswith(m) and t.get("type") == "expense")
            months.append({"month": m, "income": inc, "expense": exp})
        balances = []
        for a in sorted(accounts.values(), key=lambda a: a.get("order", 0)):
            bal = int(a.get("initial", 0))
            for t in data.get("txs", []):
                if t.get("accountId") == a.get("id"):
                    bal += int(t.get("amount", 0)) * (1 if t.get("type") == "income" else -1 if t.get("type") == "expense" else 0)
            balances.append({"name": a.get("name", ""), "balance": bal})
        base["categories"] = [{**c, "name": labels.get(c["name"], c["name"])} for c in base.get("categories", [])]
        return {**base, "prev": _shift(month, -1), "next": _shift(month, 1), "txs": txs[:300], "months": months,
                "balances": balances, "total": sum(b["balance"] for b in balances)}

    def workout(self, params: dict) -> dict:
        days = int(params.get("days") or 180)
        base = visuals.workout(self.root, {"days": days, "limit": 8})
        sessions: dict[str, dict] = {}
        p = self.root / "Data" / "kintore" / "sets.csv"
        if p.exists():
            since = (visuals.today() - dt.timedelta(days=days)).isoformat()
            with p.open(encoding="utf-8") as f:
                for r in csv.DictReader(f):
                    if r.get("date", "") < since or r.get("kind") not in ("normal", ""):
                        continue
                    key = r.get("session_id") or r.get("date")
                    s = sessions.setdefault(key, {"date": r.get("date"), "start": r.get("start", ""), "sets": 0, "volume": 0.0,
                                                  "exercises": {}})
                    try:
                        w, reps = float(r.get("weight_kg") or 0), int(float(r.get("reps") or 0))
                        vol = float(r.get("volume_kg") or 0)
                    except ValueError:
                        continue
                    s["sets"] += 1
                    s["volume"] += vol
                    ex = s["exercises"].setdefault(r.get("exercise", ""), {"name": r.get("exercise", ""), "group": r.get("muscle_group", ""),
                                                                           "sets": 0, "best": ""})
                    ex["sets"] += 1
                    best = f"{w:g}kg×{reps}" if w else f"{reps}回"
                    if not ex["best"] or w > ex.get("_w", -1):
                        ex["best"], ex["_w"] = best, w
        recent = sorted(sessions.values(), key=lambda s: (s["date"], s["start"]), reverse=True)[:12]
        for s in recent:
            s["volume"] = round(s["volume"])
            s["exercises"] = [{k: v for k, v in e.items() if k != "_w"} for e in s["exercises"].values()]
        return {**base, "sessions": recent, "menus": self.menus()}

    def photo(self, params: dict) -> dict:
        """日記の場所の写真の URL（Google のもの）。写真は保存しない"""
        w = int(params.get("w") or 800) if str(params.get("w") or "").isdecimal() else 800
        got = self.diary.places.photo(str(params.get("place") or ""), w) if params.get("place") else None
        if not got:  # Google の写真が無い場所は、前の道のストリートビュー
            try:
                lat, lng = float(params.get("lat")), float(params.get("lng"))
            except (TypeError, ValueError):
                lat = lng = None
            if lat is not None and -90 <= lat <= 90 and -180 <= lng <= 180:
                got = self.diary.places.street(lat, lng, w)
        return got or {"url": "", "by": []}

    def menus(self) -> list[dict]:
        p = self.root / MENU_FILE
        if not p.exists():
            return []
        out: list[dict] = []
        for line in visuals.read(p).splitlines():
            if line.startswith("## "):
                out.append({"name": line[3:].strip(), "items": []})
            elif out and re.match(r"^\s*-\s+\S", line):
                parts = [x.strip() for x in re.sub(r"^\s*-\s+", "", line).split("／")]
                out[-1]["items"].append({"name": parts[0], "target": parts[1] if len(parts) > 1 else "",
                                         "memo": parts[2] if len(parts) > 2 else ""})
        return [m for m in out if m["items"]]

    # ------------------------------------------------------------ 書く

    def _path(self, rel: str) -> Path | None:
        rel = str(rel or "").lstrip("/")
        p = (self.root / rel).resolve()
        try:
            parts = p.relative_to(self.root.resolve()).parts
        except ValueError:
            return None
        if not parts or parts[0] in visuals.SKIP_DIRS or p.suffix != ".md" or not p.is_file():
            return None
        return p

    def toggle(self, source: str, line: int, raw: str, done: bool) -> tuple[bool, str]:
        """やることを終わったことにする（戻す）。読んだ時から行が変わっていたら書かない"""
        p = self._path(source)
        if not p or not isinstance(line, int) or line < 1:
            return False, "そのやることが見つかりませんでした"
        with self.lock:
            self.pull(self.root)
            lines = p.read_text(encoding="utf-8").split("\n")
            if line > len(lines) or lines[line - 1] != raw or not visuals.TODO_RE.match(raw):
                return False, "ほかの所で変わっています。読み直してから、もう一度押してください"
            new = re.sub(r"\[[ xX]\]", "[x]" if done else "[ ]", raw, count=1)
            if new == raw:
                return True, ""
            lines[line - 1] = new
            p.write_text("\n".join(lines), encoding="utf-8")
        title = visuals.clean_title(visuals.TODO_RE.match(raw)[2])[:60]
        self.save(self.cfg, p, f"RayChat：やることを{'終わりに' if done else '戻す'} {title}")
        return True, new

    def add(self, text: str, due: str = "") -> tuple[bool, str]:
        """Inbox.md にやることを足す（行き先が決まっていないやることは Inbox。CLAUDE.md の決まり）"""
        text = re.sub(r"\s+", " ", str(text or "")).strip()[:TITLE_MAX]
        if not text or text.startswith(("#", "-", "[")):
            return False, "やることを書いてください"
        if due and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
            return False, "期限は YYYY-MM-DD で書いてください"
        p = self.root / "Inbox.md"
        if not p.is_file():
            return False, "Cmd に Inbox.md がありません"
        line = f"- [ ] {text}" + (f" 📅 {due}" if due else "")
        with self.lock:
            self.pull(self.root)
            new = actions.insert_under(p.read_text(encoding="utf-8"), None, line)
            p.write_text(new, encoding="utf-8")
        self.save(self.cfg, p, f"RayChat：やることを追加 {text[:60]}")
        return True, line
