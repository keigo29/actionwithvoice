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
    from .chats import ray_home
    return ray_home(cfg) / "reminders.json"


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

    def add(self, when: dt.datetime, what: str, kind: str = "remind", total: int = 0, alarm: bool | None = None, clock: bool = False) -> dict:
        item = {"id": uuid.uuid4().hex[:8], "at": when.isoformat(), "what": what, "done": False, "kind": kind}
        if total:
            item["total"] = int(total)  # タイマーの長さ（秒）。画面の輪の進みに使う
        if alarm is not None:
            item["alarm"] = bool(alarm)  # 鳴ったとき、止めるまでアラームの音をくり返すか
        if clock:
            item["clock"] = True  # 時刻のアラーム（「6時半にアラーム」）。画面では青で出す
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
                if it.get("done") or it.get("paused") or it.get("kind", "remind") != kind:
                    continue  # 一時停止中のタイマーは鳴らさない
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
            return sorted((i for i in self._load() if not i.get("done") and i.get("kind", "remind") == kind
                           and (i.get("paused") or i.get("at", "") > now.isoformat())),
                          key=lambda i: (i.get("paused", False), i["at"]))

    @staticmethod
    def left_sec(it: dict, now: dt.datetime) -> float:
        """残りの秒。一時停止中は、止めたときの残り"""
        if it.get("paused"):
            return float(it.get("left", 0))
        return (dt.datetime.fromisoformat(it["at"]) - now).total_seconds()

    def timers_view(self, now: dt.datetime) -> list[dict]:
        """画面に送る、動いているタイマー。at は終わる時刻（エポックのミリ秒）。画面の側で残りを数える"""
        out = []
        for it in self.upcoming(now, "timer")[:6]:
            at = dt.datetime.fromisoformat(it["at"])
            row = {"id": it["id"], "label": it.get("what", ""), "total": int(it.get("total") or max(1, (at - now).total_seconds())),
                   "at": int(at.timestamp() * 1000), "alarm": bool(it.get("alarm", True))}
            if it.get("clock"):
                row["clock"] = True
            if it.get("paused"):  # 一時停止中：終わる時刻は無い。止めたときの残り（ミリ秒）を送る
                row.update(at=0, paused=True, left=int(float(it.get("left", 0)) * 1000))
            out.append(row)
        return out

    def pause(self, rid: str, now: dt.datetime) -> bool:
        """一時停止：残りを覚えて、鳴らさないようにする"""
        with self.lock:
            items = self._load()
            for it in items:
                if it.get("id") == rid and not it.get("done") and not it.get("paused"):
                    left = (dt.datetime.fromisoformat(it["at"]) - now).total_seconds()
                    if left <= 0:
                        return False
                    it["paused"], it["left"] = True, round(left, 2)
                    self._save(items)
                    return True
        return False

    def resume(self, rid: str, now: dt.datetime) -> bool:
        """再開：覚えていた残りから、続きを数える"""
        with self.lock:
            items = self._load()
            for it in items:
                if it.get("id") == rid and not it.get("done") and it.get("paused"):
                    it["at"] = (now + dt.timedelta(seconds=float(it.get("left", 0)))).isoformat()
                    it.pop("paused", None)
                    it.pop("left", None)
                    self._save(items)
                    return True
        return False

    def set_alarm(self, rid: str, on: bool) -> bool:
        """動いているタイマーのアラームを入り切りする。見つかれば True"""
        with self.lock:
            items = self._load()
            for it in items:
                if it.get("id") == rid and not it.get("done"):
                    it["alarm"] = bool(on)
                    self._save(items)
                    return True
        return False

    def cancel_one(self, rid: str) -> bool:
        """1つだけ止める（画面のカードの「止める」）"""
        with self.lock:
            items = self._load()
            for it in items:
                if it.get("id") == rid and not it.get("done"):
                    it["done"] = True
                    self._save(items)
                    return True
        return False

    def cancel(self, now: dt.datetime, kind: str = "timer") -> int:
        """まだ鳴っていないものを、すべて止める。止めた数を返す"""
        with self.lock:
            items = self._load()
            n = 0
            for it in items:
                if not it.get("done") and it.get("kind", "remind") == kind and (it.get("paused") or it.get("at", "") > now.isoformat()):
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
# タイマーの「作り・見え方」の話（「タイマーの表示が見えない、なぜ？」）は、残りを聞かれたのではない。Claude に回す（2026-12-08）
_TIMER_META = re.compile(r"表示|画面|見え|見れ|映|修正|直し|直す|なぜ|なんで|どうして|原因|再起動|バグ|おかしい|出ない|出て|反映|変更|コード|スマホ|パソコン|アプリ")
_TIMER_MAX = 24 * 3600
_TIMER_PAUSE = re.compile(r"一時停止|いちじ停止|ポーズ|いったん止め|一旦止め")
_TIMER_RESUME = re.compile(r"再開|続きから|つづきから|再生")
_NO_ALARM = re.compile(r"アラーム(?:は|を)?(?:なし|無し|オフ|いらない|要らない|鳴らさない)|音(?:は)?(?:なし|無し|を?鳴らさない)")
_ALARM_ON = re.compile(r"アラーム(?:つき|付き|あり|オン|を?つけて|を?鳴らして)")


# 聞き取りの空耳：「5分のタイムはけど」「10秒のタイムを設定」（2026-12-07：Codex に回って空の答えになった）
_TIME_MISHEARD = re.compile(r"(\d{1,3}\s*(?:時間|分|秒)(?:の|間)?)タイ(?:ム|マ)(?!ー|ス|ライン|リー|ング|ラグ|プ)")
_TIMER_RESTART = re.compile(r"スタート|始め|はじめ|開始|かけ直|掛け直|やり直|もう一回|もう一度|もう1回")


_CLOCK_ALARM = re.compile(r"(今日|明日|あした|あさって|明後日)?(?:の|は)?[、\s]*" + _CLOCK)
_CLOCK_NO = re.compile(r"止めて|とめて|消して|キャンセル|解除|やめて|なし|いらない|[？?]")


_DIGITS_CLOCK = re.compile(r"(?<!\d)([01]?\d|2[0-3]):?([0-5]\d)分?(?=(?:に|で|の)?[、\s]*(?:アラーム|目覚まし))")
_ALARM_CANCEL = re.compile(r"止めて|とめて|キャンセル|消して|けして|やめて|解除|取り消|取消")
_ALL = re.compile(r"全部|ぜんぶ|すべて|全て")


def _clock_text(text: str) -> str:
    """「2150分にアラーム」「21:50にアラーム」→「21時50分に…」（2026-12-31：3けた以上か「:」のときだけ）"""
    return _DIGITS_CLOCK.sub(lambda m: f"{int(m[1])}時{m[2]}分" if ":" in m[0] or len(m[1] + m[2]) >= 3 else m[0], _n(text))


def parse_alarm_cancel(text: str) -> dict | None:
    """「明日のアラームをキャンセル」→ {"op":"cancel_clock","day":1}。時刻や「全部」も読む。当たらなければ None"""
    t = _clock_text(text)
    if (len(t) > 40 or not re.search(r"アラーム|目覚まし", t) or "タイマー" in t or not _ALARM_CANCEL.search(t)
            or _TIMER_SET.search(t) or _TIMER_META.search(t) or re.search(r"[?？]|カタカナ|文字|\d+(?:分|秒|時間)(?:後|たったら)", t)):
        return None
    if len(re.findall(_CLOCK, t)) > 1 or re.search(r"かけて|掛けて|セット|つけて|鳴らして", t):
        return None  # かける話も混ざっている：どれを止めるか決めつけない
    out: dict = {"op": "cancel_clock"}
    if (m := re.search(r"今日|明日|あした|あさって|明後日", t)):
        out["day"] = _DAYS[m[0]]
    if (m := re.search(_CLOCK, t)):
        h = int(m[2]) + (12 if m[1] in ("午後", "夕方", "夜") and int(m[2]) < 12 else 0)
        out.update(hour=h, minute=30 if m[3] else int(m[4] or 0))
    if _ALL.search(t):
        out["all"] = True
    if len(out) == 1 and re.search(r"止めて|とめて", t):
        return None  # 「アラームを止めて」だけは、鳴っている音を止める頼み（alarm.py が受ける）
    return out


def parse_alarms(text: str) -> dict | None:
    """「21時50分にアラーム、明日のアラームはキャンセル」：かける・止めるを1文で頼まれた。全部の部分が読めたときだけ"""
    parts = [p for p in re.split(r"[、。,]+|(?<=して)|(?<=消して)|(?<=止めて)|(?<=やめて)", _n(text)) if p.strip()]
    if not 2 <= len(parts) <= 4:
        return None
    steps = [parse_alarm_cancel(p) or parse_clock_alarm(p) for p in parts]
    if not all(steps) or not any(s["op"] == "cancel_clock" for s in steps):
        return None
    return {"op": "alarms", "steps": sorted(steps, key=lambda s: s["op"] != "cancel_clock")}  # 止めるのが先（新しい分を止めない）


def parse_clock_alarm(text: str) -> dict | None:
    """時刻のアラーム。「6時半にアラームをかけて」→ {"op":"clock","hour":6,"minute":30}。当たらなければ None"""
    t = _clock_text(text)
    if len(t) > 40 or not re.search(r"アラーム|目覚まし", t) or "タイマー" in t or _CLOCK_NO.search(t):
        return None
    # 「7時にアラーム」のように動詞がなくても、時刻のすぐあとにアラームで終われば受ける（2026-12-09：Codex に回った）
    if not re.search(r"セット|かけ|掛け|お願い|設定|鳴らし|つけて|して|ください", t) and not re.search(r"(?:時|半|分)(?:に|で)?(?:アラーム|目覚まし)[。.!！]?$", t):
        return None
    m = _CLOCK_ALARM.search(t)
    if not m:
        return None
    day_word, ampm, h, half, mi = m.group(1), m.group(2), int(m.group(3)), m.group(4), m.group(5)
    minute = 30 if half else int(mi or 0)
    if ampm in ("午後", "夕方", "夜") and h < 12:
        h += 12
    if h > 23 or minute > 59:
        return None
    return {"op": "clock", "hour": h, "minute": minute, **({"day": _DAYS[day_word]} if day_word else {})}


def parse_timer(text: str) -> dict | None:
    """タイマーの頼み。{"op":"set","seconds":180,"label":"ラーメン"}／{"op":"cancel"}／{"op":"ask"}／当たらなければ None"""
    if (c := parse_alarms(text) or parse_alarm_cancel(text) or parse_clock_alarm(text)):
        return c
    t = _TIME_MISHEARD.sub(r"\1タイマー", _n(text))
    if len(t) > 60 or "タイマー" not in t and not _TIMER_SET.search(t):
        return None
    alarm = False if _NO_ALARM.search(t) else (True if _ALARM_ON.search(t) else None)
    t = _ALARM_ON.sub("", _NO_ALARM.sub("", t)).strip("、 で")  # 名前や「止めて」の見分けに入れない
    if "タイマー" in t and _TIMER_PAUSE.search(t):
        return {"op": "pause"}
    if "タイマー" in t and _TIMER_RESUME.search(t):
        return {"op": "resume"}
    seconds = 0
    for m in _DUR.finditer(t):
        if not m.group(0):
            continue
        h, mi, s = (int(x or 0) for x in m.groups())
        sec = h * 3600 + mi * 60 + s
        if sec > seconds:
            seconds = sec  # 数がいくつかあれば、いちばん長い言い方をとる
    if "タイマー" in t and _TIMER_CANCEL.search(t):
        # 「5分のタイマーストップ、スタート」：止めてから始め直す（2026-12-07：止めるだけで終わり、言い直しになった）
        if 0 < seconds <= _TIMER_MAX and _TIMER_RESTART.search(t[_TIMER_CANCEL.search(t).end():]):
            return {"op": "restart", "seconds": seconds, "label": ""}
        return {"op": "cancel"}
    if seconds <= 0:
        return {"op": "ask"} if "タイマー" in t and _TIMER_ASK.search(t) and not _TIMER_META.search(t) else None
    if seconds > _TIMER_MAX:
        return None
    label = ""
    if (m := re.match(r"^(?:(?:今から|いまから)[、\s]*)?([^\d、。\s]{1,12}?)(?:用)?の?タイマー", t)) and not re.search(r"(?:セット|かけ|お願い|スタート|始め|開始|設定|して)", m.group(1)):
        label = m.group(1)
    return {"op": "set", "seconds": seconds, "label": label, **({"alarm": alarm} if alarm is not None else {})}


def say_dur(seconds: int) -> str:
    h, rest = divmod(int(seconds), 3600)
    m, s = divmod(rest, 60)
    return (f"{h}時間" if h else "") + (f"{m}分" if m else "") + (f"{s}秒" if s else "") or "0秒"
