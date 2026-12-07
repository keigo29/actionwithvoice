"""単発のリマインダー（「15時にゴミを出すって知らせて」「30分後に洗濯物」）

- 言葉から、いつ・何を を抜き出す（parse）。Claude は呼ばない
- 覚えておく場所は ~/.ray/reminders.json（Cmd には書かない。すぐ消える用事だから）
- 時刻になったら routine.py が、iPhone の通知と（机にいれば）声で知らせる
"""

from __future__ import annotations

import datetime as dt
import json
import re
import threading
import unicodedata
import uuid
from pathlib import Path

LATE_SEC = 3 * 3600  # Mac が止まっていたときに、遅れて知らせてよい長さ（これより古いものは捨てる）
_VERB = r"(?:知らせて|しらせて|教えて|おしえて|リマインドして|リマインド|思い出させて|声をかけて|声かけて|言って|通知して)"
_WHEN_DAY = r"(今日|明日|あした|あさって|明後日)?"
_CLOCK = r"(午前|午後|朝|昼|夕方|夜)?(\d{1,2})時(?:(半)|(\d{1,2})分)?"
_AT = re.compile(r"^" + _WHEN_DAY + r"(?:の|は)?[、\s]*" + _CLOCK + r"(?:ちょうど)?(?:に|には)?[、\s]*(.+?)$")
_AFTER = re.compile(r"^(\d{1,3})(分|時間)後(?:に|には)?[、\s]*(.+?)$")
_TAIL = re.compile(r"(?:(?:って|と|を)[、\s]*)?" + _VERB + r"(?:ください|くれる|ほしい|欲しい)?(?:ね|よ)?[。.!！]?$")
_DAYS = {"今日": 0, "明日": 1, "あした": 1, "あさって": 2, "明後日": 2}


def _n(text: str) -> str:
    return unicodedata.normalize("NFKC", text).strip()


def parse(text: str, now: dt.datetime) -> tuple[dt.datetime, str] | None:
    """（いつ, 何を）。リマインダーの頼みでなければ None"""
    t = _n(text)
    m = _TAIL.search(t)
    if not m or len(t) > 80:
        return None
    body = t[: m.start()].strip("、。 ")
    if (a := _AFTER.match(body)):
        n = int(a.group(1))
        when = now + dt.timedelta(minutes=n) if a.group(2) == "分" else now + dt.timedelta(hours=n)
        what = a.group(3)
    elif (a := _AT.match(body)):
        day_word, ampm, h, half, mi, what = a.group(1), a.group(2), int(a.group(3)), a.group(4), a.group(5), a.group(6)
        minute = 30 if half else int(mi or 0)
        if ampm in ("午後", "夕方", "夜") and h < 12:
            h += 12
        if ampm == "昼" and h < 6:
            h += 12
        if h > 23 or minute > 59:
            return None
        base = now.replace(hour=h, minute=minute, second=0, microsecond=0)
        if day_word:
            when = base + dt.timedelta(days=_DAYS[day_word])
        else:
            when = base if base > now else base + dt.timedelta(days=1)  # 今日の過ぎた時刻は、明日とみなす
    else:
        return None
    what = re.sub(r"^(?:の|を|は)", "", what.strip("、。 "))
    what = re.sub(r"(?:って|と|を)$", "", what).strip("、。 ")
    if len(what) < 1 or when <= now:
        return None
    return when.replace(second=0, microsecond=0), what


def say_when(when: dt.datetime, now: dt.datetime) -> str:
    diff = (when.date() - now.date()).days
    day = {0: "", 1: "明日の", 2: "あさっての"}.get(diff, f"{when.month}月{when.day}日の")
    return f"{day}{when.hour}時" + ("半" if when.minute == 30 else f"{when.minute}分" if when.minute else "")


def default_path(cfg: dict) -> Path:
    p = cfg.get("reminders", {}).get("path")
    if p:
        return Path(p).expanduser()
    return Path(cfg.get("ui", {}).get("chats_dir", "~/.ray/chats")).expanduser().parent / "reminders.json"


class Reminders:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = threading.Lock()

    def _load(self) -> list[dict]:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, list) else []
        except (OSError, ValueError):
            return []

    def _save(self, items: list[dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")

    def add(self, when: dt.datetime, what: str, kind: str = "remind", total: int = 0) -> dict:
        item = {"id": uuid.uuid4().hex[:8], "at": when.isoformat(), "what": what, "done": False, "kind": kind}
        if total:
            item["total"] = int(total)  # タイマーの長さ（秒）。画面の輪の進みに使う
        with self.lock:
            items = self._load()
            items.append(item)
            self._save(items)
        return item

    def due(self, now: dt.datetime, kind: str = "remind") -> list[dict]:
        """時刻が来て、まだ知らせていないもの（kind：remind＝リマインダー、timer＝タイマー）。古すぎるものは、知らせずに片づける"""
        out, changed = [], False
        with self.lock:
            items = self._load()
            for it in items:
                if it.get("done") or it.get("kind", "remind") != kind:
                    continue
                try:
                    at = dt.datetime.fromisoformat(it["at"])
                except (KeyError, ValueError):
                    it["done"], changed = True, True
                    continue
                if at > now:
                    continue
                if (now - at).total_seconds() > LATE_SEC:
                    it["done"], changed = True, True
                    continue
                out.append(it)
            if changed:
                self._save(items)
        return sorted(out, key=lambda i: i["at"])

    def mark(self, rid: str) -> None:
        with self.lock:
            items = self._load()
            for it in items:
                if it.get("id") == rid:
                    it["done"] = True
            self._save(items[-200:])  # 古い記録がふくらまないように

    def upcoming(self, now: dt.datetime, kind: str = "remind") -> list[dict]:
        with self.lock:
            return sorted((i for i in self._load() if not i.get("done") and i.get("kind", "remind") == kind and i.get("at", "") > now.isoformat()),
                          key=lambda i: i["at"])

    def timers_view(self, now: dt.datetime) -> list[dict]:
        """画面に送る、動いているタイマー。at は終わる時刻（エポックのミリ秒）。画面の側で残りを数える"""
        out = []
        for it in self.upcoming(now, "timer")[:6]:
            at = dt.datetime.fromisoformat(it["at"])
            out.append({"id": it["id"], "label": it.get("what", ""), "total": int(it.get("total") or max(1, (at - now).total_seconds())),
                        "at": int(at.timestamp() * 1000)})
        return out

    def cancel(self, now: dt.datetime, kind: str = "timer") -> int:
        """まだ鳴っていないものを、すべて止める。止めた数を返す"""
        with self.lock:
            items = self._load()
            n = 0
            for it in items:
                if not it.get("done") and it.get("kind", "remind") == kind and it.get("at", "") > now.isoformat():
                    it["done"] = True
                    n += 1
            if n:
                self._save(items)
        return n


# ---------------------------------------------------------------- タイマー（「3分タイマー」「ラーメンのタイマー3分」）

_DUR = re.compile(r"(?:(\d{1,2})時間)?(?:(\d{1,3})分)?(?:(\d{1,3})秒)?")
_TIMER_SET = re.compile(r"タイマー|(?:\d|間)(?:分|秒)[、\s]*(?:測|計|はか)って")
_TIMER_CANCEL = re.compile(r"止めて|とめて|キャンセル|消して|やめて|解除|ストップ|リセット")
_TIMER_ASK = re.compile(r"あと|残り|のこり|何分|なんぷん|どれ(?:くらい|ぐらい)|経過|確認|[？?]")
_TIMER_MAX = 24 * 3600


def parse_timer(text: str) -> dict | None:
    """タイマーの頼み。{"op":"set","seconds":180,"label":"ラーメン"}／{"op":"cancel"}／{"op":"ask"}／当たらなければ None"""
    t = _n(text)
    if len(t) > 60 or "タイマー" not in t and not _TIMER_SET.search(t):
        return None
    if "タイマー" in t and _TIMER_CANCEL.search(t):
        return {"op": "cancel"}
    seconds = 0
    for m in _DUR.finditer(t):
        if not m.group(0):
            continue
        h, mi, s = (int(x or 0) for x in m.groups())
        sec = h * 3600 + mi * 60 + s
        if sec > seconds:
            seconds = sec  # 数がいくつかあれば、いちばん長い言い方をとる
    if seconds <= 0:
        return {"op": "ask"} if "タイマー" in t and _TIMER_ASK.search(t) else None
    if seconds > _TIMER_MAX:
        return None
    label = ""
    if (m := re.match(r"^(?:(?:今から|いまから)[、\s]*)?([^\d、。\s]{1,12}?)(?:用)?の?タイマー", t)) and not re.search(r"(?:セット|かけ|お願い|スタート|始め|開始|設定|して)", m.group(1)):
        label = m.group(1)
    return {"op": "set", "seconds": seconds, "label": label}


def say_dur(seconds: int) -> str:
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return (f"{h}時間" if h else "") + (f"{m}分" if m else "") + (f"{s}秒" if s else "") or "0秒"
