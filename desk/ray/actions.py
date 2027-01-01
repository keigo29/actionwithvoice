"""決まった頼みごとを、Claude を呼ばずに Ray が自分で片づける（トークンを使わない）

templates.py が中身まで抜き出せた3つ（やることの追加・体の記録・予定の確認）だけを扱う。
- やることの追加：Inbox.md の末尾／Notes/AIに頼むこと.md の `## 頼みたいこと`／Projects/○○.md の `## タスク` に `- [ ] 中身` を足す
- 体の記録：その日のデイリー（YYYY/MM/DD/デイリー.md）の `## メモ` に足す
- 予定の確認：visuals.collect_events で集めた予定を読み上げ、カレンダーの画面を出す（読むだけ）
書いたら、そのファイルだけをコミットする。push は会話のログと一緒にまとめて（cmdlog.SYNC）。
「取り消して」で、直前に足した1行を消せる。

迷ったら None を返して、これまでどおり Claude に任せる（書く先のファイルや見出しが無い・同じ行がもうある など）。
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import bodylog, cmdlog, jot, outfit, templates, visuals

UNDO_RE = re.compile(r"^(?:今の|いまの|さっきの)?(?:取り消して|取り消し|とりけして|なしにして|無しにして|やっぱりなし|やっぱり無し)[。.!！]?$")
UNDO_SEC = 600          # 取り消せるのは、足してからこの秒数まで
PULL_TIMEOUT = 8        # 書く前に Cmd を最新にする待ち（ネットが無ければ、そのまま書く）
SPEAK_EVENTS = 5        # 予定を読み上げる数（残りは「ほかに〜つ」）
WEEK = "月火水木金土日"
DAILY_TEMPLATE = "Templates/デイリー.md"
DEST_NAMES = {"Inbox.md": "インボックス", "Notes/AIに頼むこと.md": "AIに頼みたいこと"}
SECTIONS = {"Notes/AIに頼むこと.md": "## 頼みたいこと"}


@dataclass
class Done:
    text: str                                  # 返事（「@画面」の行を含んでよい）
    log: dict = field(default_factory=dict)    # ログに残す中身（どの作業で、何をしたか）


# ---------------------------------------------------------------- 文の形

def say_time(hm: str) -> str:
    """19:30 → 19時半、10:00 → 10時、10:15 → 10時15分"""
    try:
        h, m = (int(x) for x in hm.split(":"))
    except ValueError:
        return hm
    return f"{h}時" + ("半" if m == 30 else f"{m}分" if m else "")


def say_day(d: dt.date, today: dt.date) -> str:
    diff = (d - today).days
    named = {0: "今日", 1: "明日", 2: "あさって", -1: "昨日"}.get(diff)
    return named or f"{d.month}月{d.day}日（{WEEK[d.weekday()]}）"


def kg(w: float) -> str:
    """70.0 → 70、42.5 → 42.5"""
    return f"{w:g}"


def workout_sets(root: Path, day: dt.date) -> tuple[list[dict], dt.date | None]:
    """その日の筋トレのセット（記録の順）と、その日より前の最後の記録の日"""
    import csv
    p = root / "Data" / "kintore" / "sets.csv"
    if not p.exists():
        return [], None
    rows, last = [], None
    with p.open(encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if r.get("kind") not in ("normal", ""):
                continue  # ウォームアップなどは数えない
            d = r.get("date", "")
            if d == day.isoformat():
                try:
                    rows.append({"exercise": r.get("exercise", ""), "weight": float(r.get("weight_kg") or 0),
                                 "reps": int(float(r.get("reps") or 0))})
                except ValueError:
                    continue
            elif d < day.isoformat() and (last is None or d > last.isoformat()):
                try:
                    last = dt.date.fromisoformat(d)
                except ValueError:
                    pass
    return rows, last


def say_event(e: dict) -> str:
    t = e.get("start") or ""
    if not t:
        return e["title"]
    end = e.get("end") or ""
    return f"{say_time(t)}から{say_time(end) + 'まで' if end else ''}、{e['title']}"


# ---------------------------------------------------------------- ファイルに書く

def insert_under(text: str, heading: str | None, line: str) -> str | None:
    """見出しの節の終わり（次の見出しの前）に1行足す。見出しが無ければ None。heading=None ならファイルの末尾"""
    lines = text.split("\n")
    if heading is None:
        while lines and lines[-1] == "":
            lines.pop()
        return "\n".join(lines + [line]) + "\n"
    try:
        start = next(i for i, l in enumerate(lines) if l.strip() == heading)
    except StopIteration:
        return None
    level = len(heading) - len(heading.lstrip("#"))
    end = len(lines)
    for i in range(start + 1, len(lines)):
        m = re.match(r"^(#+)\s", lines[i])
        if m and len(m[1]) <= level:
            end = i
            break
    at = end
    while at > start + 1 and lines[at - 1].strip() == "":
        at -= 1  # 節の最後の空行の前に入れる
    lines.insert(at, line)
    return "\n".join(lines)


def remove_last(text: str, line: str) -> str | None:
    lines = text.split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if lines[i] == line:
            del lines[i]
            return "\n".join(lines)
    return None


# ---------------------------------------------------------------- git（書いたファイルだけを同期する）

def git(root: Path, *args: str, timeout: float = 30, run=subprocess.run) -> bool:
    try:
        return run(["git", *args], cwd=str(root), capture_output=True, text=True, timeout=timeout).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def pull_first(root: Path, run=subprocess.run) -> None:
    """書く前に最新にする（iPhone からの追記と同じ所に書いて、ぶつからないように）。だめでも書く"""
    if not (root / ".git").exists():
        return
    with cmdlog._lock:
        if not git(root, "pull", "-q", "--rebase", "--autostash", timeout=PULL_TIMEOUT, run=run):
            git(root, "rebase", "--abort", timeout=10, run=run)  # ぶつかって途中で止まったら、元に戻す


def save(cfg: dict, path: Path, message: str) -> None:
    """そのファイルだけをコミットし、push はまとめて（cmdlog.SYNC）。裏で動かし、会話は待たせない"""
    if not cfg.get("actions", {}).get("push", True) or not (Path(cfg["cmd_dir"]) / ".git").exists():
        return

    def work():
        try:
            if not cmdlog.SYNC.save(cfg, path, message):
                print(f"Cmd にコミットできませんでした（あとで Cmd で push してください）：{path.name}")
        except Exception as e:  # noqa: BLE001 同期の失敗で会話は止めない
            print(f"Cmd を同期できませんでした：{e}")

    threading.Thread(target=work, daemon=True).start()


# ---------------------------------------------------------------- 本体

class Actions:
    def __init__(self, cfg: dict, now: Callable[[], dt.datetime] | None = None, clock=time.monotonic,
                 pull=pull_first, push=save):
        self.cfg = cfg
        self.now = now or (lambda: dt.datetime.now(templates.JST))
        self.clock = clock
        self.pull, self.push = pull, push
        self.capture = None  # 画面を撮る関数（テストで差し替える。None なら outbox.capture_screen）
        self.last: tuple[Path, str, float] | None = None  # 直前に足した行（取り消し用）
        self.more: list[tuple[Path, str]] = []  # self.last と同じ頼みで、ほかのファイルに足した行（いっしょに取り消す）
        self.body: dict | None = None  # 直前の体の記録（言い直し用。bodylog.py）{"path", "slots", "at"}
        from .kagglevoice import KaggleVoice
        self.kaggle = KaggleVoice(cfg)  # Kaggle を声で動かす（[kaggle] username があるときだけ）
        from .wakelog import WakeVoice
        self.wake = WakeVoice(cfg)  # 「呼んでないよ」「空耳を減らして」（ウェイクワードを使うときだけ）
        from .chores import Chores
        self.chores = Chores(cfg)  # 再起動・pull・push・テスト（me は __main__・server が入れる）

    def _outfit(self, question: str) -> str:
        """今日（明日）の服：クローゼットアプリの 👍 は Worker が Cmd に書くので、先に最新にしてから選ぶ（Mac の中だけ）"""
        root = Path(self.cfg["cmd_dir"]).expanduser()
        if not outfit.ledger(root):
            return ""
        self.pull(root)
        day, when = outfit.day_asked(question, self.now().date())
        return outfit.spoken(self.cfg, day, when=when)

    @property
    def enabled(self) -> bool:
        return self.cfg.get("actions", {}).get("enabled", True)

    def run(self, question: str) -> Done | None:
        """Ray が自分で片づけられたら、その返事。だめなら None（Claude に任せる）"""
        if not self.enabled:
            return None
        if UNDO_RE.match(question.strip()):
            return self.undo()
        try:
            done = self.chores.handle(question)  # 再起動・pull・push・テスト（AI を呼ばない）
        except Exception as e:  # noqa: BLE001 片づけられなければ、AI に任せる
            print(f"（雑用を自分で片づけられなかったので AI に回します：{e}）")
            done = None
        if done:
            return done
        said = self.wake.handle(question)
        if said:
            return Done(said, {"name": "wake"})
        said = self.kaggle.handle(question)
        if said:
            return Done(said, {"name": "kaggle"})
        if self.cfg.get("outfit", {}).get("enabled", True) and outfit.wanted(question):
            said = self._outfit(question)
            if said:
                return Done(said, {"name": "outfit"})
        from .rewrite import tidy  # 言いよどみ・呼びかけ・言い直しを落とす（テンプレと同じ下ごしらえ）
        t = templates.match(tidy(question), self.cfg["cmd_dir"], self.now())
        if not t:
            return None
        try:
            done = getattr(self, "_" + t.name)({**t.slots, "lines": t.lines})
        except Exception as e:  # noqa: BLE001 Ray が片づけられなければ、Claude に任せる
            print(f"（自分で片づけられなかったので Claude に回します：{e}）")
            return None
        if done:
            done.log = {"name": t.name, "slots": dict(t.slots), **done.log}
        return done

    # --- やることの追加 ---
    def _todo(self, s: dict) -> Done | None:
        root = Path(self.cfg["cmd_dir"])
        dest = s["dest"]
        line = f"- [ ] {s['item']}" + (f" 📅 {s['due']}" if s.get("due") else "")
        heading = SECTIONS.get(dest) or ("## タスク" if dest.startswith("Projects/") else None)
        where = DEST_NAMES.get(dest) or (Path(dest).stem + "のタスク")
        path = root / dest
        if not path.is_file():
            return None  # 書く先が無い：作り方は Claude に任せる
        self.pull(root)
        text = path.read_text(encoding="utf-8")
        if re.search(r"^\s*-\s+\[ \]\s+" + re.escape(s["item"]) + r"(?:\s|$)", text, re.M):
            return Done(f"「{s['item']}」は、もう{where}に入っています。", {"skipped": "already"})
        new = insert_under(text, heading, line)
        if new is None:
            return None
        path.write_text(new, encoding="utf-8")
        self._wrote(path, line, f"Ray：やることを追加 {s['item']}")
        due = dt.date.fromisoformat(s["due"]) if s.get("due") else None
        tail = f"期限は{say_day(due, self.now().date())}です。" if due else ""
        return Done(f"{where}に「{s['item']}」を足しました。{tail}", {"file": dest, "line": line})

    # --- 画面の写真（Mac の画面を撮って、チャットに画像で出す） ---
    def _screenshot(self, s: dict) -> Done:
        from . import outbox
        name = (self.capture or outbox.capture_screen)()
        if not name:
            return Done("画面を撮れませんでした。Mac の「画面収録」の許可を、Ray を動かしているアプリ（ターミナルなど）に出してください。", {"ok": False})
        return Done(f"画面を撮りました。\n\n{outbox.markdown(name, 'Mac の画面')}", {"ok": True, "file": name})

    # --- タイマー ---
    def _timer(self, s: dict) -> Done:
        from . import reminders
        store = reminders.Reminders(reminders.default_path(self.cfg))
        now = self.now()
        if s["op"] in ("cancel", "restart"):
            ups = store.upcoming(now, "timer")
            n = store.cancel(now, "timer")
            if s["op"] == "restart":  # 止めてから、同じ頼みで始め直す
                started = self._timer({**s, "op": "set"})
                return Done(("タイマーを止めて、" if n else "") + started.text, {"op": "restart", "count": n, "seconds": int(s["seconds"])})
            # 何を止めたかを言う（2026-12-07：「止めた」だけでは、どれが止まったか分からなかった）
            if n == 1 and ups:
                it = ups[0]
                name = it.get("what") or ""
                if it.get("clock"):
                    at = dt.datetime.fromisoformat(it["at"])
                    return Done(f"{reminders.say_when(at, now)}のアラームを止めました。", {"op": "cancel", "count": 1})
                dur = reminders.say_dur(int(it.get("total") or 0)) if it.get("total") else ""
                what = f"{name}の" if name else (f"{dur}の" if dur else "")
                return Done(f"{what}タイマーを止めました。", {"op": "cancel", "count": 1})
            return Done(f"タイマーを{templates.count(n)}止めました。" if n else "動いているタイマーはありません。", {"op": "cancel", "count": n})
        if s["op"] in ("pause", "resume"):
            ups = store.upcoming(now, "timer")
            hit = [it for it in ups if bool(it.get("paused")) == (s["op"] == "resume")]
            for it in hit:
                (store.pause if s["op"] == "pause" else store.resume)(it["id"], now)
            if not hit:
                return Done("一時停止中のタイマーはありません。" if s["op"] == "resume" else "動いているタイマーはありません。", {"op": s["op"], "count": 0})
            return Done("タイマーを一時停止しました。" if s["op"] == "pause" else "タイマーを再開しました。", {"op": s["op"], "count": len(hit)})
        if s["op"] == "ask":
            up = store.upcoming(now, "timer")
            if not up:
                return Done("動いているタイマーはありません。", {"op": "ask", "count": 0})
            parts = []
            for it in up[:3]:
                left = max(1, round(store.left_sec(it, now)))
                parts.append(f"{it['what'] + 'は、' if it.get('what') else ''}あと{reminders.say_dur(left)}{'（一時停止中）' if it.get('paused') else ''}")
            return Done("、".join(parts) + "です。", {"op": "ask", "count": len(up)})
        if s["op"] == "alarms":  # 「21時50分にアラーム、明日のアラームはキャンセル」
            done = [self._timer(x) for x in s["steps"]]
            return Done("".join(d.text for d in done), {"op": "alarms", "steps": [d.log for d in done]})
        if s["op"] == "cancel_clock":  # 時刻のアラームだけを止める（動いているタイマーには触らない）
            hit = []
            for it in store.upcoming(now, "timer"):
                at = dt.datetime.fromisoformat(it["at"])
                if (it.get("clock") and ("day" not in s or (at.date() - now.date()).days == s["day"])
                        and ("hour" not in s or (at.minute == s["minute"] and at.hour in {s["hour"], (s["hour"] + 12) % 24}))):
                    hit.append((it["id"], reminders.say_when(at, now)))
            if not hit:
                return Done("そのアラームは、かかっていません。", {"op": "cancel_clock", "count": 0})
            names = "と、".join(n for _, n in hit)
            if len(hit) > 1 and not s.get("all"):  # どれのことか分からないまま、まとめて消さない
                return Done(f"アラームは、{names}があります。時刻をつけて、もう一度言ってください。", {"op": "cancel_clock", "count": 0})
            for rid, _ in hit:
                store.cancel_one(rid)
            return Done(f"{names}のアラームを止めました。", {"op": "cancel_clock", "count": len(hit)})
        if s["op"] == "clock":  # 時刻のアラーム：次のその時刻に鳴らす（青い表示）
            base = now.replace(hour=int(s["hour"]), minute=int(s["minute"]), second=0, microsecond=0)
            when = base + dt.timedelta(days=s["day"]) if "day" in s else (base if base > now else base + dt.timedelta(days=1))
            if when <= now:
                return Done("その時刻はもう過ぎています。", {"op": "clock", "ok": False})
            store.add(when, "アラーム", kind="timer", total=max(1, int((when - now).total_seconds())), alarm=True, clock=True)
            return Done(f"{reminders.say_when(when, now)}にアラームをかけました。", {"op": "clock", "at": when.isoformat()})
        sec = int(s["seconds"])
        alarm = s.get("alarm", self.cfg.get("timer", {}).get("alarm", True))
        store.add(now + dt.timedelta(seconds=sec), s.get("label", ""), kind="timer", total=sec, alarm=alarm)
        label = f"{s['label']}の" if s.get("label") else ""
        tail = "アラームなしで、" if not alarm else ""
        return Done(f"{tail}{label}{reminders.say_dur(sec)}のタイマーを始めました。", {"op": "set", "seconds": sec, "alarm": bool(alarm)})

    # --- 単発のリマインダー ---
    def _remind(self, s: dict) -> Done:
        from . import reminders
        when = dt.datetime.fromisoformat(s["at"])
        reminders.Reminders(reminders.default_path(self.cfg)).add(when, s["what"])
        return Done(f"{reminders.say_when(when, self.now())}に、「{s['what']}」を知らせます。", {"at": s["at"], "what": s["what"]})

    # --- 今日のデイリーを作る（朝のまとめの前。routine.brief） ---
    def ensure_daily(self, day: dt.date) -> bool:
        """その日のデイリーが無ければ、Templates/デイリー.md の形で作ってコミットする。作ったら True。もうあるものには触らない"""
        root = Path(self.cfg["cmd_dir"])
        path = root / day.strftime("%Y/%m/%d") / "デイリー.md"
        template = root / DAILY_TEMPLATE
        if path.exists() or not template.is_file():
            return False
        self.pull(root)  # iPhone や Actions が先に作っているかもしれない
        if path.exists():
            return False
        body = template.read_text(encoding="utf-8")
        missing = [h for h in ("## 予定", "## メモ") if not re.search(rf"^{h}\s*$", body, re.M)]
        if missing:  # 形がおかしいまま書かない（予定や記録が画面に出なくなる）
            print(f"（今日のデイリーを作りませんでした：{DAILY_TEMPLATE} に {'・'.join(missing)} がありません）")
            return False
        if not body.startswith("---\n"):
            body = "---\ntags: [日誌]\n---\n" + body  # Cmd の scripts/voice_to_md.py と同じタグ
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("x", encoding="utf-8") as f:  # 同じ瞬間にほかで作られていたら、上書きしない
                f.write(body.rstrip("\n") + "\n")
        except FileExistsError:
            return False
        self.push(self.cfg, path, f"Ray：デイリーを作成 {day.isoformat()}")
        return True

    # --- 体の記録 ---
    def _record(self, s: dict) -> Done | None:
        root = Path(self.cfg["cmd_dir"])
        day = dt.date.fromisoformat(s["date"])
        rel = day.strftime("%Y/%m/%d") + "/デイリー.md"
        path = root / rel
        if not path.is_file() and day <= self.now().date():
            self.ensure_daily(day)  # 朝のまとめが無かった日は、まだ無い（2026-12-29：AI に回り、書かずに「記録しました」と答えた）
        if not path.is_file():
            return None  # 作れなかった（テンプレートが無いなど）：Claude に任せる
        self.pull(root)
        text = path.read_text(encoding="utf-8")
        self.body = {"path": path, "slots": {k: v for k, v in s.items() if k != "lines"}, "at": self.clock()}
        lines = [l for l in s["lines"] if l not in text.split("\n")]
        if not lines:
            return Done("その記録は、もう書いてあります。", {"skipped": "already"})
        new = text
        for line in lines:
            new = insert_under(new, "## メモ", line)
            if new is None:
                return None
        path.write_text(new, encoding="utf-8")
        self._wrote(path, "\n".join(lines), f"Ray：記録 {day.isoformat()}")
        said = []
        if "weight" in s:
            said.append(f"体重{s['weight']}キロ")
        if "mood" in s:
            said.append(f"気分{s['mood']}")
        if "hours" in s:
            said.append(f"睡眠{s['hours']}時間")
        return Done(f"{'、'.join(said)}を、{say_day(day, self.now().date())}のデイリーに書きました。", {"file": rel, "line": lines})

    def last_body(self) -> dict | None:
        """言い直せる、直前の体の記録の中身"""
        return self.body["slots"] if self.body and self.clock() - self.body["at"] < bodylog.FIX_SEC else None

    def write_body(self, slots: dict, fix: bool = False) -> Done | None:
        """読み取った値を書く。fix：直前の記録の行を書きかえる。書けなければ None"""
        try:
            done = self._fix_body(slots) if fix else self._record({**slots, "lines": templates.body_lines(slots)})
        except (OSError, UnicodeError, ValueError) as e:
            print(f"（体の記録を書けませんでした：{e}）")
            return None
        if done:
            done.log = {"name": "record", "slots": dict(slots), **({"fix": True} if fix else {}), **done.log}
        return done

    def _fix_body(self, slots: dict) -> Done | None:
        if not self.last_body():
            return None
        path, before = self.body["path"], templates.body_lines(self.body["slots"])
        self.pull(Path(self.cfg["cmd_dir"]))
        rows = path.read_text(encoding="utf-8").split("\n")
        changed = []
        for line in templates.body_lines(slots):
            old = next((b for b in before if b.split()[1] == line.split()[1]), None)
            if old is None or old not in rows:
                return None  # 直す行が見つからない：決めつけて書かない
            if old != line:
                rows[len(rows) - 1 - rows[::-1].index(old)] = line
                changed.append((line, old))
        self.body = {**self.body, "slots": {**self.body["slots"], **slots}, "at": self.clock()}
        if not changed:
            return Done("その記録は、もうそう書いてあります。", {"skipped": "already"})
        path.write_text("\n".join(rows), encoding="utf-8")
        self._wrote(path, changed[0][0], f"Ray：記録を直す {slots['date']}", old=changed[0][1])
        if len(changed) > 1:
            self.last = None  # 取り消しは1行ずつしか戻せないので、いくつも直したときは受けない
        return Done(f"{bodylog.say(slots)}に直しました。", {"file": str(path.relative_to(self.cfg["cmd_dir"])), "line": [c[0] for c in changed]})

    # --- 予定・その日のメモを足す（言葉を分けるのは jot.py） ---
    def jot(self, items: list[dict]) -> Done | None:
        """確かめ終わった予定・メモを、その日のデイリーに足す。1つでも書けない形なら、何も書かずに None"""
        root, today = Path(self.cfg["cmd_dir"]), self.now().date()
        self.pull(root)
        texts: dict[Path, str] = {}
        lines: dict[Path, list[str]] = {}
        new, old = [], []
        try:
            for i in items:
                day = dt.date.fromisoformat(i["date"])
                path = root / day.strftime("%Y/%m/%d") / "デイリー.md"
                if path not in texts:
                    self.ensure_daily(day)
                    texts[path] = path.read_text(encoding="utf-8")
                line = jot.line(i)
                if line in texts[path].split("\n"):
                    old.append(i)
                    continue
                text = insert_under(texts[path], "## 予定" if i["do"] == "event" else "## メモ", line)
                if text is None:
                    return None  # 見出しが無い：Codex に任せる
                texts[path] = text
                lines.setdefault(path, []).append(line)
                new.append(i)
        except (OSError, UnicodeError) as e:
            print(f"（予定・メモを書けませんでした：{e}）")
            return None
        show = next((i for i in items if i["do"] == "event"), None)
        screen = ""
        for path, added in lines.items():
            path.write_text(texts[path], encoding="utf-8")
            self.push(self.cfg, path, f"Ray：{'予定' if show else 'メモ'}を追加 {'-'.join(path.parts[-4:-1])}")
        if show:
            day = dt.date.fromisoformat(show["date"])
            screen = self._screen("day", day, [{"date": show["date"], "start": show["time"], "title": show["text"]}])
        if not new:
            return Done(f"{screen}{jot.say(old, today)}は、もう書いてあります。", {"name": "jot", "skipped": "already"})
        blocks = [(p, "\n".join(a)) for p, a in lines.items()]
        self.last, self.more = (*blocks[0], self.clock(), None), blocks[1:]
        self.body = None  # このあとの「4ね」などを、前の体の記録の言い直しと取り違えない
        return Done(f"{screen}{jot.say(new, today)}を足しました。",
                    {"name": "jot", "file": "、".join(p.relative_to(root).as_posix() for p in lines), "line": [ln for a in lines.values() for ln in a]})

    # --- 予定の確認（読むだけ） ---
    def _schedule(self, s: dict) -> Done:
        root = Path(self.cfg["cmd_dir"])
        now = self.now()
        today = now.date()
        days = [dt.date.fromisoformat(d) for d in s["dates"]]
        span = {d.isoformat() for d in days}
        events = sorted((e for e in visuals.collect_events(root) if e["date"] in span and e["kind"] in ("event", "milestone")),
                        key=lambda e: (e["date"], e.get("start") or "99:99"))
        mode = s.get("mode", "day")
        first = days[0]
        if mode == "next":
            hm = f"{now.hour:02d}:{now.minute:02d}"
            later = [e for e in events if e["date"] > today.isoformat() or (e.get("start") or "") >= hm]
            if not later:
                return Done(self._screen("day", first, []) + "今日と明日は、このあとの予定はありません。", {"events": 0})
            e = later[0]
            d = dt.date.fromisoformat(e["date"])
            return Done(self._screen("day", d, [e]) + f"次の予定は、{say_day(d, today)}の{say_event(e)}です。", {"events": 1})
        if mode == "week":
            label = "今週" if first <= today <= days[-1] else "来週" if 0 < (first - today).days <= 7 else f"{first.month}月{first.day}日からの週"
            if not events:
                return Done(self._screen("week", first, []) + f"{label}の予定はありません。", {"events": 0})
            parts = [f"{WEEK[dt.date.fromisoformat(e['date']).weekday()]}曜の{say_event(e)}" for e in events[:SPEAK_EVENTS]]
        else:
            label = say_day(first, today)
            if not events:
                return Done(self._screen("day", first, []) + f"{label}の予定はありません。", {"events": 0})
            parts = [say_event(e) for e in events[:SPEAK_EVENTS]]
        more = f"ほかに{templates.count(len(events) - SPEAK_EVENTS)}あります。" if len(events) > SPEAK_EVENTS else ""
        screen = self._screen("week" if mode == "week" else "day", first, events)
        return Done(screen + f"{label}の予定は{templates.count(len(events))}です。" + "。".join(parts) + "です。" + more, {"events": len(events)})

    # --- 天気（Ray が自分で取る。2026-12-15：AI だと最大 55 秒、groq は画面なしで答えていた） ---
    def _weather(self, s: dict) -> Done | None:
        now = self.now()
        day = dt.date.fromisoformat(s["date"])
        if int(s.get("days") or 1) > 1:
            return self._weather_days(s)
        w = visuals.weather(self.cfg, {"date": s["date"], "every": 1})
        if w.get("error") or not w.get("hours"):
            return None  # 取れなければ AI に任せる
        hours = w["hours"]
        daytime = [h for h in hours if "06:00" <= h["time"] <= "21:00"] or hours
        if day == now.date():  # 今日は、これからの空を言う（2026-12-31：雨の夕方に「晴れ、雨の確率97%」と答えた）
            daytime = [h for h in hours if h["time"] >= f"{now.hour:02d}:00"] or hours[-1:]
        skies = [h["sky"] for h in daytime if h["sky"]]
        sky = max(set(skies), key=skies.count) if skies else ""
        label = say_day(day, now.date())
        said = f"{label}の{w['place']}は{sky + '、' if sky else ''}最高{w['max']}度、最低{w['min']}度です。"
        if day == now.date():  # 今日は、これからの時間だけで雨を見る（朝のうちの雨を言わない）
            rest = [h for h in hours if h["time"] >= f"{now.hour:02d}:00"] or hours[-1:]
            pop = max(h["pop"] for h in rest)
            said += f"このあとの雨の確率はいちばん高くて{pop}パーセントです。" if pop >= 30 else "このあと雨の心配はほとんどありません。"
        else:
            said += f"雨の確率はいちばん高くて{w['pop']}パーセントです。" if w["pop"] >= 30 else "雨の心配はほとんどありません。"
        if s.get("stop"):
            hm = f"{now.hour:02d}:00" if day == now.date() else "00:00"
            ahead = [h for h in hours if h["time"] >= hm]
            wet = [h for h in ahead if h["pop"] >= 50]
            if not wet:
                said = f"{label}は、このあと雨の確率が高い時間はありません。{w['place']}は{sky + '、' if sky else ''}最高{w['max']}度、最低{w['min']}度です。"
            else:
                dry = next((h for h in ahead if h["time"] > wet[-1]["time"] and h["pop"] < 30), None)
                said = (f"雨の確率が下がるのは{int(dry['time'][:2])}時ごろです。" if dry
                        else f"{label}は夜まで雨の確率が高いままです。") + said
        return Done("@画面 weather " + json.dumps({"date": s["date"]}, ensure_ascii=False) + "\n" + said,
                    {"max": w["max"], "min": w["min"], "pop": w["pop"]})

    def _weather_days(self, s: dict) -> Done | None:
        """何日分かの天気：雨の日と、気温の幅を言う"""
        w = visuals.weather(self.cfg, {"date": s["date"], "days": s["days"]})
        if w.get("error") or not w.get("days"):
            return None
        today = self.now().date()
        ds = w["days"]
        wet = [d for d in ds if d["pop"] >= 50]
        said = f"{w['place']}の{len(ds)}日分の天気です。最高は{min(d['max'] for d in ds)}度から{max(d['max'] for d in ds)}度です。"
        said += ("雨の確率が高いのは" + "、".join(say_day(dt.date.fromisoformat(d["date"]), today) for d in wet[:4]) + "です。"
                 if wet else "雨の確率が高い日はありません。")
        return Done("@画面 weather " + json.dumps({"date": s["date"], "days": s["days"]}, ensure_ascii=False) + "\n" + said,
                    {"days": len(ds), "wet": len(wet)})

    # --- 家計（Ray が自分で数える。2026-12-15：AI だと 5〜30 秒で、答えの形が毎回違った） ---
    def _money(self, s: dict) -> Done | None:
        root = Path(self.cfg["cmd_dir"])
        k = visuals.kakei(root, {"month": s["month"]})
        if k.get("error"):
            return None
        y, m = map(int, s["month"].split("-"))
        if not k["expense"] and not k["income"]:
            return Done(f"{y}年{m}月の家計の記録はまだありません。", {"txs": 0})
        top = k["categories"][:3]
        said = f"{m}月は、支出が{k['expense']}円、収入が{k['income']}円です。"
        if top:
            said += "多いのは" + "、".join(f"{c['name']}の{c['amount']}円" for c in top) + "です。"
        if k.get("remaining") is not None and k["budget"]:
            said += (f"予算の残りは{k['remaining']}円です。" if k["remaining"] >= 0 else f"予算を{-k['remaining']}円こえています。")
        if s.get("detail"):
            # 詳しく：前の月との比べを Ray が数えて、同じ画面に表で足す（AI に数を書き写させない）
            k = visuals.kakei(root, {"month": s["month"], "compare": True})
            prev = k["prev"]
            pm = int(prev["month"][5:])
            now_by = {c["name"]: c["amount"] for c in k["categories"]}
            diffs = sorted(((v - prev["by"].get(n, 0), n) for n, v in now_by.items()), reverse=True)
            total = k["expense"] - prev["expense"]
            said += (f"支出は{pm}月より{abs(total)}円{'多い' if total > 0 else '少ない'}です。" if prev["expense"] else f"{pm}月の記録はありません。")
            if diffs and diffs[0][0] > 0 and prev["expense"]:
                said += f"いちばん増えたのは{diffs[0][1]}で、{diffs[0][0]}円多くなりました。"
        text = "@画面 kakei " + json.dumps({"month": s["month"], **({"compare": True} if s.get("detail") else {})},
                                          ensure_ascii=False) + "\n" + said
        return Done(text, {"expense": k["expense"], "income": k["income"]})

    # --- やること（読むだけ） ---
    def _todolist(self, s: dict) -> Done:
        root = Path(self.cfg["cmd_dir"])
        within = int(s.get("within", 0))
        t = visuals.todos(root, {"due_within": within, "limit": 10000})  # 数えるのは全部（画面は上から12）
        items = t["items"]
        label = "今日" if within == 0 else "今週"
        screen = "@画面 todos " + json.dumps({"due_within": within}, ensure_ascii=False) + "\n"
        if not items:
            return Done(screen + f"{label}までのやることはありません。", {"items": 0})
        late = sum(1 for i in items if i.get("overdue"))
        said = f"{label}までのやることは{templates.count(len(items))}です。"
        if late:
            said += "すべて期限を過ぎています。" if late == len(items) else f"そのうち{templates.count(late)}は期限を過ぎています。"
        said += "、".join(i["title"] for i in items[:3]) + ("などです。" if len(items) > 3 else "です。")
        return Done(screen + said, {"items": len(items), "late": late})

    # --- 筋トレの予定（次の日とメニュー。読むだけ。2026-12-26） ---
    def _workout_plan(self, s: dict) -> Done | None:
        from . import kintore
        root, today = Path(self.cfg["cmd_dir"]), self.now().date()
        day = dt.date.fromisoformat(s["date"]) if s.get("date") else None
        p = kintore.plan(root, day, today, visuals.collect_events(root))
        if not p:
            return None  # 計画・メニュー・記録が読めない：AI に任せる
        target, menu = p["target"], kintore.spoken(p["menu"])
        when = say_day(target, today) + (f"の{say_time(p['time'])}" if p["time"] else "")
        if day and day != target:
            head = ("今日の筋トレは、もう終わっています。" if p["done_today"] and day == today
                    else f"{say_day(day, today)}は筋トレの日ではありません。")
            said = f"{head}次は{when}からで、{menu}です。" if p["time"] else f"{head}次は{when}で、{menu}です。"
        else:
            said = f"{'次の筋トレは' if not day else ''}{when}{'から' if p['time'] else 'は'}{'、' if day else 'で、'}{menu}です。"
        said += "種目は、" + "、".join(kintore._key(i.name) for i in p["items"]) + "です。"

        def before(name: str) -> str:
            got = p["recent"][name]
            if not got:
                return "―"
            (d, (w, reps)) = got
            return f"{kg(w) + 'kg' if w else '自重'}×{reps}（{int(d[5:7])}/{int(d[8:])}）"

        table = {"title": f"{p['menu']}　{target.month}/{target.day}（{WEEK[target.weekday()]}）{p['time']}".strip(),
                 "columns": ["種目", "セット", "目標", "前回"],
                 "rows": [[i.name, i.sets, i.target, before(i.name)] for i in p["items"]]}
        return Done("@画面 table " + json.dumps(table, ensure_ascii=False) + "\n" + said,
                    {"date": target.isoformat(), "menu": p["menu"], "last": f"{p['last_day']} {p['last']}"})

    # --- 筋トレの記録（読むだけ。2026-12-15：Codex に任せると画面がつかず、種目も抜けた） ---
    def _workout(self, s: dict) -> Done:
        root = Path(self.cfg["cmd_dir"])
        day = dt.date.fromisoformat(s["date"])
        label = say_day(day, self.now().date())
        rows, last = workout_sets(root, day)
        if not rows and day == self.now().date() and not s.get("log", True):
            planned = self._workout_plan(s)  # 「今日の筋トレは？」で、まだしていない日：これからの予定を答える
            if planned:
                return planned
        if not rows:
            tail = f"その前の記録は{say_day(last, self.now().date())}です。" if last else ""
            return Done(f"{label}の筋トレの記録はありません。{tail}", {"sets": 0})
        by: dict[str, list[dict]] = {}
        for r in rows:
            by.setdefault(r["exercise"], []).append(r)
        table = {"title": f"{label}の筋トレ", "columns": ["種目", "セット", "いちばん重い"],
                 "rows": [[ex, "・".join(f"{kg(r['weight'])}×{r['reps']}" for r in sets), f"{kg(max(r['weight'] for r in sets))}キロ"]
                          for ex, sets in by.items()]}
        said = [f"{ex}は{kg(max(r['weight'] for r in sets))}キロ" if max(r["weight"] for r in sets) else f"{ex}は自重"
                for ex, sets in list(by.items())[:SPEAK_EVENTS]]
        more = f"ほかに{templates.count(len(by) - SPEAK_EVENTS)}あります。" if len(by) > SPEAK_EVENTS else ""
        chart = {"exercises": list(by), "days": 90, "limit": min(len(by), 4), "title": "重さの移り変わり"}
        text = ("@画面 table " + json.dumps(table, ensure_ascii=False) + "\n"
                + f"{label}の筋トレは{templates.count(len(by))}の種目、{len(rows)}セットです。" + "、".join(said) + "でした。" + more + "\n"
                + "@画面 workout " + json.dumps(chart, ensure_ascii=False) + "\n"
                + "これまでの重さの移り変わりは、グラフのとおりです。")
        return Done(text, {"sets": len(rows), "exercises": list(by)})

    # --- 食べたものの記録（食事ログのその日の行に書き足す） ---
    def _meal_log(self, s: dict) -> Done | None:
        from . import meals
        root = Path(self.cfg["cmd_dir"])
        path = root / meals.LOG
        if not path.is_file():
            return None  # 食事ログが無い：作り方は AI に任せる
        self.pull(root)
        rep = meals.Report(dt.date.fromisoformat(s["date"]), s.get("meal", ""), list(s["items"]))
        text = path.read_text(encoding="utf-8")
        row = meals.day_row(text, rep.day)
        again = re.search(r"また|もう[1一]|追加|[2二]回目|おかわり", s.get("said", ""))
        dup = [x for x in rep.items if row and re.search(r"(?:^|[、。・：:\s])" + re.escape(x) + r"(?:$|[、。・\s])", row["memo"])]
        if dup and not again:  # 「すでに胸肉300g食べた」：もう書いてある分を、もう一度足さない
            said = "、".join(re.sub(r"(\d)\s*g\b", r"\1グラム", x) for x in dup)
            return Done(f"{said}は、もう食事ログに書いてあります。別にもう一度食べたときは、「また{dup[0]}食べた」と言ってください。",
                        {"file": meals.LOG, "skipped": "already"})
        new, line, old = meals.write(text, rep)
        path.write_text(new, encoding="utf-8")
        what = (f"{rep.meal}の" if rep.meal else "") + "、".join(re.sub(r"(\d)\s*g\b", r"\1グラム", x) for x in rep.items)
        self._wrote(path, line, f"Ray：食事ログ {rep.day.isoformat()} {'・'.join(rep.items)}", old=old)
        today = self.now().date()
        said = f"食事ログに、{what}を書きました。"
        got = meals.answer(root, rep.day, today) if rep.day == today else None
        if got:
            said = got[0].replace("\n", "\n" + said, 1) if got[0].startswith("@画面") else said + got[0]
        return Done(said, {"file": meals.LOG, "line": line})

    # --- 今日の残りのカロリー（読むだけ） ---
    def _meals(self, s: dict) -> Done | None:
        from . import meals
        got = meals.answer(Path(self.cfg["cmd_dir"]), dt.date.fromisoformat(s["date"]), self.now().date())
        if not got:
            return None  # 食事ログ・目安が無い：AI に任せる
        return Done(got[0], got[1])

    @staticmethod
    def _screen(rng: str, day: dt.date, events: list[dict]) -> str:
        hl = [f"{e['date']} {e['start']}" if e.get("start") else e["title"] for e in events[:SPEAK_EVENTS]]
        return "@画面 calendar " + json.dumps({"range": rng, "date": day.isoformat(), "highlight": hl}, ensure_ascii=False) + "\n"

    # --- 取り消し ---
    def _wrote(self, path: Path, line: str, message: str, old: str | None = None) -> None:
        """old：書き換えた行の、前の中身（取り消すと戻す）。None なら足した行（取り消すと消す）"""
        self.last, self.more = (path, line, self.clock(), old), []
        self.push(self.cfg, path, message)

    def undo(self) -> Done | None:
        self.body = None
        if not self.last or self.clock() - self.last[2] > UNDO_SEC:
            return None  # Ray が足したものではない：Claude に任せる
        path, block, _, old = self.last
        text = path.read_text(encoding="utf-8")
        if old is not None:  # 書き換えた行：前の中身に戻す
            lines = text.split("\n")
            if block not in lines:
                self.last = None
                return Done("さっき書いた行が見つからなかったので、何も戻していません。", {"name": "undo", "skipped": "missing"})
            i = len(lines) - 1 - lines[::-1].index(block)
            lines[i] = old
            path.write_text("\n".join(lines), encoding="utf-8")
            self.last = None
            self.push(self.cfg, path, f"Ray：取り消し {path.name}")
            return Done("さっき書いたところを元に戻しました。", {"name": "undo", "file": path.name, "line": block})
        texts = {}
        for where, lines in [(path, block), *self.more]:  # 全部見つかったときだけ消す（半分だけ消さない）
            text = where.read_text(encoding="utf-8")
            for line in reversed(lines.split("\n")):
                text = remove_last(text, line) if text is not None else None
            if text is None:
                self.last = None
                return Done("さっき足した行が見つからなかったので、何も消していません。", {"name": "undo", "skipped": "missing"})
            texts[where] = text
        self.last, self.more = None, []
        for where, text in texts.items():
            where.write_text(text, encoding="utf-8")
            self.push(self.cfg, where, f"Ray：取り消し {where.name}")
        return Done("さっき足した行を消しました。", {"name": "undo", "file": path.name, "line": block})
