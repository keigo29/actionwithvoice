"""Ray から声をかける（朝のまとめ・予定の前の知らせ・夜のふりかえり）。どれも Claude を呼ばない

- 朝：その日はじめて机にいると分かったとき（決まった時間帯の中で）、天気 → 今日の予定 → 期限の近いやること を話す。
  今日のデイリーが無ければ、話す前に Templates/デイリー.md から作る（「おはよう」と言われたときも）
  ゆうべの睡眠がデイリーに無ければ「何時に寝て、何時に起きましたか？」と聞き、答えを記録する
- 予定の前：今日の予定の少し前（既定10分）に知らせる
- 夜：決まった時刻に「今日の気分は5段階でいくつですか？」と聞き、答えを記録する

うるさくしないための決まり
- 机にいないとき（Mac をしばらく触っていないとき）は話さない。戻ってきたら話す（予定の知らせは、始まったら捨てる）
- 会話の途中・話している途中は待つ
- 「今日は静かに」で、その日は声をかけない（「声かけして」で戻る）
- 同じ日に同じ声かけは1回だけ（Ray を起動し直しても、routine-state.json に覚えておく）
"""

from __future__ import annotations

import datetime as dt
import json
import re
import subprocess
import sys
import threading
import time
import unicodedata
from collections import Counter
from pathlib import Path
from typing import Callable

from . import templates, visuals
from .actions import say_day, say_event

STATE_FILE = Path(__file__).resolve().parent.parent / "routine-state.json"
TICK_SEC = 20
EVENTS_SEC = 300  # 予定を集め直す間隔（Cmd の全部の .md を読むので、毎回はしない）

QUIET_RE = re.compile(r"^(?:今日は)?(?:静かに|しずかに)(?:して)?(?:ください)?[。.!！]?$|^(?:今日は)?声かけ(?:は|を)?(?:しないで|いらない|やめて)[。.!！]?$")
LOUD_RE = re.compile(r"^声かけ(?:を)?(?:して|再開|戻して)[。.!！]?$")
MORNING_RE = re.compile(r"^(?:おはよう(?:ございます)?|朝のまとめ(?:を)?(?:お願い|して|教えて)?)[。.!！]?$")

MOOD_Q = "今日もおつかれさまでした。今日の気分は、5段階でいくつですか？"
MOOD_AGAIN_Q = "さっきの続きです。今日の気分は、5段階でいくつですか？"
SLEEP_Q = "ゆうべは何時に寝て、何時に起きましたか？"
KANJI = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5}
KANA = {"いち": 1, "に": 2, "さん": 3, "よん": 4, "し": 4, "ご": 5}


def hm(s: str) -> dt.time:
    h, m = (int(x) for x in str(s).split(":"))
    return dt.time(h % 24, m)


def idle_seconds(run=subprocess.run) -> float | None:
    """Mac をさわっていない秒数（キーボード・マウス）。分からなければ None（机にいるとみなす）"""
    if sys.platform != "darwin":
        return None
    try:
        out = run(["ioreg", "-c", "IOHIDSystem", "-d", "4"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out)
    return int(m[1]) / 1e9 if m else None


# ---------------------------------------------------------------- 答えを読む

# 「5段階で4」「5点満点中4」「5分の4」「4/5」の 5 は、ものさしで、答えではない（2026-12-30：「5段階で4」を5と記録した）
SCALE_RE = re.compile(r"[5五]\s*(?:段階|点満点|点中|分の|のうち)(?:評価)?(?:の?うち|中)?[での]?|/\s*5(?!\d)")
SCORE_RE = re.compile(r"(?<![\d.])([1-5](?:\.\d)?)(?!\.?\d)(?!\s*(?:時|分|日|月|年|人|回|個|セット|キロ|kg))")
# 記録したすぐあとの、数字だけのひとこと（「4ね」「違う、4」「4だよ」）は言い直し
MOOD_FIX_RE = re.compile(r"(?:(?:いや|いいえ|違う|違います|ちがう|じゃなくて|ではなくて|気分は)[、。\s]*)*[1-5](?:\.\d)?点?"
                         r"(?:だよ|だって|だってば|です|ですよ|だ|ね|よ)*[。.!！]?")


def parse_mood(text: str) -> int | None:
    """気分の答え。言い直したら（「3かな、いや4」）最後の数。小数は四捨五入（記録は1〜5の整数）"""
    t = SCALE_RE.sub(" ", unicodedata.normalize("NFKC", text)).strip()
    found = SCORE_RE.findall(t)
    if found:
        return min(5, int(float(found[-1]) + 0.5))
    for k, v in KANJI.items():
        if k in t:
            return v
    bare = re.sub(r"[。、！？!?\s]|かな$|です$|くらい$|ぐらい$", "", t)
    return KANA.get(bare)


def mood_phrase(text: str) -> str | None:
    n = parse_mood(text)
    return f"気分は{n}って記録して" if n else None


def mood_fix(text: str) -> int | None:
    """記録したばかりの気分の言い直しなら、その数"""
    t = unicodedata.normalize("NFKC", text).strip()
    return parse_mood(t) if MOOD_FIX_RE.fullmatch(t) else None


def sleep_phrase(text: str, cmd_dir: str, now: dt.datetime) -> str | None:
    """「1時に寝て7時に起きた」→ 記録の頼み（テンプレで睡眠が抜き出せるときだけ）"""
    phrase = f"{text.strip().rstrip('。')}って記録して"
    t = templates.match(phrase, cmd_dir, now)
    return phrase if t and t.name == "record" and "hours" in t.slots else None


# ---------------------------------------------------------------- 朝のまとめ（コードだけで作る）

def daily_text(root: Path, day: dt.date) -> str | None:
    p = root / day.strftime("%Y/%m/%d") / "デイリー.md"
    return p.read_text(encoding="utf-8") if p.is_file() else None


def weather_part(cfg: dict, today: dt.date) -> str:
    w = visuals.weather(cfg, {"date": today.isoformat(), "every": 1})
    if w.get("error"):
        return "おはようございます。"
    day = [h for h in w["hours"] if "06:00" <= h["time"] <= "21:00"] or w["hours"]
    sky = Counter(h["sky"] for h in day if h["sky"]).most_common(1)
    pop = max((h["pop"] for h in day), default=0)
    s = f"おはようございます。今日の{w['place']}は{sky[0][0] + '、' if sky else ''}最高{w['max']}度、最低{w['min']}度です。"
    if pop >= 30:
        # 空模様は一日でいちばん多い天気、確率は一日の最大なので、「晴れ」と「雨100パーセント」が並んでいた（2026-12-08）
        # 雨の時間が一日の半分より短ければ、その時間帯を言う
        wet = [h for h in day if h["pop"] >= min(50, pop)]
        if wet and len(wet) * 2 < len(day):
            a, b = int(wet[0]["time"][:2]), int(wet[-1]["time"][:2])
            when = f"{a}時ごろ" if a == b else f"{a}時から{b}時ごろ"
            s += f"{when}に、雨の確率が{pop}パーセントになります。"
        else:
            s += f"雨の確率は{pop}パーセントです。"
        s += "傘を持っていくと安心です。" if pop >= 50 else ""
    return "@画面 weather " + json.dumps({"date": today.isoformat()}) + "\n" + s


def todos_part(root: Path, within: int = 3) -> str:
    d = visuals.todos(root, {"due_within": within})
    items = d["items"]
    if not items:
        s = f"期限が{within}日以内のやることはありません。"
    else:
        late = sum(1 for i in items if i.get("overdue"))
        # 「12つ」とは言わない。全部が期限切れなら「3日以内の」と言わず1文にまとめる（2026-12-08）
        if late == len(items):
            s = f"期限を過ぎたやることが{templates.count(late)}あります。"
        else:
            s = f"期限が{within}日以内のやることは{templates.count(len(items))}です。"
            if late:
                s += f"そのうち{templates.count(late)}は、期限を過ぎています。"
        s += f"いちばん近いのは、{items[0]['title']}です。"
    return "@画面 todos " + json.dumps({"due_within": within}) + "\n" + s


def brief(cfg: dict, actions, now: dt.datetime) -> tuple[str, str | None]:
    """朝のまとめ（返事と同じ形の文）と、続けて聞くこと（sleep / kaggle / None）"""
    root, today = Path(cfg["cmd_dir"]), now.date()
    if cfg.get("routine", {}).get("create_daily", True):
        try:
            actions.ensure_daily(today)  # 先に作る（無い日は、睡眠を聞けず、体の記録も書けないため）
        except (OSError, UnicodeError) as e:  # 作れなくても、まとめは話す
            print(f"（今日のデイリーを作れませんでした：{e}）")
    parts = [weather_part(cfg, today), actions._schedule({"dates": [today.isoformat()], "mode": "day"}).text.strip(),
             todos_part(root)]
    kaggle = getattr(actions, "kaggle", None)
    news = kaggle.news() if kaggle is not None else ""
    if news:
        parts.insert(1, news)
    if cfg.get("outfit", {}).get("brief", False):
        from . import outfit
        wear = outfit.spoken(cfg, today)
        if wear and "いいねがいります" not in wear:
            parts.insert(1, wear)
    compe = kaggle.compe_news(today.isoformat()) if kaggle is not None else ""
    if compe:
        parts.append(compe)
    ask = None
    daily = daily_text(root, today)
    if cfg.get("routine", {}).get("sleep_question", True) and daily is not None and not re.search(r"^\s*-\s+睡眠", daily, re.M):
        parts[-1] += SLEEP_Q
        ask = "sleep"
    if kaggle is not None and ask is None:  # 睡眠を聞く日は、問いかけを2つにしない
        q = kaggle.suggestion(today.isoformat())
        if q:
            parts.append(q)
            ask = "kaggle"  # ボタンなしで少し聞く。「はい」はふつうの頼みとして Ray（kagglevoice）が受ける
    return "\n".join(parts), ask


# ---------------------------------------------------------------- その日にしたこと（起動し直しても覚えておく）

class State:
    def __init__(self, path: Path = STATE_FILE):
        self.path = path
        self.lock = threading.Lock()
        try:
            self.d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.d = {}

    def _day(self, day: str) -> dict:
        if self.d.get("date") != day:
            self.d = {"date": day, "done": [], "quiet": False}
        return self.d

    def done(self, day: str, key: str) -> bool:
        with self.lock:
            return key in self._day(day)["done"]

    def mark(self, day: str, key: str, now: dt.datetime | None = None) -> None:
        with self.lock:
            d = self._day(day)
            d["done"].append(key)
            if now is not None:  # いつ済ませたか（聞き直しまでの間を数える）
                d.setdefault("at", {})[key] = now.isoformat()
            self._save()

    def when(self, day: str, key: str, default: dt.datetime) -> dt.datetime:
        with self.lock:
            v = self._day(day).get("at", {}).get(key)
        try:
            return dt.datetime.fromisoformat(v) if v else default
        except ValueError:
            return default

    def quiet(self, day: str) -> bool:
        with self.lock:
            return bool(self._day(day).get("quiet"))

    def set_quiet(self, day: str, on: bool) -> None:
        with self.lock:
            self._day(day)["quiet"] = on
            self._save()

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps(self.d, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


# ---------------------------------------------------------------- 声をかける係

class Routine:
    def __init__(self, cfg: dict, assistant, now: Callable[[], dt.datetime] | None = None,
                 idle: Callable[[], float | None] = idle_seconds, state: State | None = None, clock=time.monotonic):
        self.cfg, self.a = cfg, assistant
        self.c = cfg.get("routine", {})
        self.now = now or (lambda: dt.datetime.now(templates.JST))
        self.idle = idle
        self.state = state or State()
        self.clock = clock
        self.events: tuple[float, list[dict]] = (-1e9, [])
        self.stop_flag = threading.Event()
        from . import reminders
        self.rem = reminders.Reminders(reminders.default_path(cfg))  # 単発のリマインダー
        from .alarm import Alarm
        t = cfg.get("timer", {})
        # 「静かに」で効果音を切っている間（チャットから頼んだとき）も、アラームは本当の効果音で鳴らす
        self.alarm = Alarm(lambda: (assistant.loud[1] if getattr(assistant, "quiet", 0) and getattr(assistant, "loud", None)
                                    else getattr(assistant, "sfx", None)),
                           hub=getattr(assistant, "hub", None), max_sec=float(t.get("alarm_sec", 60)))

    def start(self, timers_only: bool = False) -> None:
        """timers_only：タイマーとアラームだけ動かす（サーバーの Ray 用。朝のまとめなどの声かけはしない）"""
        threading.Thread(target=self._loop, args=(timers_only,), daemon=True).start()

    def _loop(self, timers_only: bool = False) -> None:
        n = 0
        while not self.stop_flag.wait(1):  # タイマーは秒まで合わせたいので、1秒ごとに見る
            try:
                self.timer_tick(self.now())
            except Exception as e:  # noqa: BLE001
                print(f"タイマーのエラー：{e}")
            if timers_only:
                continue
            n += 1
            if n < TICK_SEC:
                continue
            n = 0
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001 声かけの失敗で、Ray は止めない
                print(f"声かけのエラー：{e}")

    def timer_tick(self, now: dt.datetime) -> str | None:
        """鳴る時刻が来たタイマーを知らせる（「静かに」の日も、机にいないときも鳴らす。通知も送る）"""
        self._sync_timers(now)  # 画面のタイマーを、変わったときだけ更新する
        for it in self.rem.due(now, "timer"):
            what = it.get("what") or ""
            if it.get("clock"):  # 時刻のアラーム：「タイマーです」とは言わず、時刻を言う（2026-12-08）
                at = dt.datetime.fromisoformat(it["at"])
                line, title = f"{at.hour}時{'半' if at.minute == 30 else f'{at.minute}分' if at.minute else ''}です。アラームの時間です。", "アラーム"
            else:
                line, title = f"タイマーです。{what + 'の時間です。' if what else '時間になりました。'}", "タイマー"
            sent = self._push(line, title=title, tag="timer-" + it["id"])
            ring = it.get("alarm", self.cfg.get("timer", {}).get("alarm", True))
            if self.a.idle():
                self.rem.mark(it["id"])
                self._sync_timers(now)
                self.a.announce(line, title=title, source="ray")
                if ring:
                    self.alarm.start(it["id"], what)  # 話し終えてから、止めるまでくり返す
                return "timer"
            if ring:
                # 話している途中でも、アラームは鳴らす（声の知らせは、話の邪魔になるので出さない）
                self.rem.mark(it["id"])
                self._sync_timers(now)
                self.alarm.start(it["id"], what)
                return "timer-alarm"
            if sent:
                self.rem.mark(it["id"])
                self._sync_timers(now)
                return "timer-push"
        return None

    def _sync_timers(self, now: dt.datetime) -> None:
        """動いているタイマーの一覧を、画面の状態（hub）に入れる。画面は残り時間を自分で数える"""
        hub = getattr(self.a, "hub", None)
        if hub is None:
            return
        view = self.rem.timers_view(now)
        sig = [(t["id"], t["at"], t.get("paused"), t.get("alarm")) for t in view]
        if sig == getattr(self, "_timer_sig", []):
            return
        self._timer_sig = sig
        hub.set(timers=view)

    def present(self) -> bool:
        sec = self.idle()
        return sec is None or sec < float(self.c.get("present_sec", 180))

    def tick(self) -> str | None:
        """今、声をかけるべきなら声をかける。かけたものの名前を返す（テスト用）"""
        if not self.c.get("enabled", True):
            return None
        now = self.now()
        day = now.date().isoformat()
        quiet = self.state.quiet(day)
        here = self.a.idle() and self.present() and not quiet  # 声を出してよいか。通知は、机にいなくても送る
        got = self._remind_due(now, here)  # 頼まれたリマインダーは、「静かに」の日でも通知は送る
        if got:
            return got
        if quiet:
            return None
        t = now.time()
        m = self.c.get("morning", {})
        if here and m.get("enabled", True) and not self.state.done(day, "morning") and hm(m.get("from", "05:00")) <= t < hm(m.get("until", "11:00")):
            self.state.mark(day, "morning")
            self.a.morning_brief(now)
            return "morning"
        r = self.c.get("remind", {})
        if r.get("enabled", True):
            e = self._next_event(now, int(r.get("lead_min", 10)))
            if e:
                key = f"remind {e['date']} {e['start']} {e['title']}"
                if not self.state.done(day, key):
                    mins = max(1, round((self._at(e) - now).total_seconds() / 60))
                    line = f"あと{mins}分で、{say_event(e)}です。"
                    sent = self._push(line)
                    if here:
                        self.state.mark(day, key)
                        screen = "@画面 calendar " + json.dumps({"range": "day", "date": e["date"], "highlight": [f"{e['date']} {e['start']}"]}, ensure_ascii=False)
                        self.a.announce(f"{screen}\n{line}", title="予定の知らせ", source="ray")
                        return "remind"
                    if sent:  # 机にいないが、iPhone の通知は届いた
                        self.state.mark(day, key)
                        return "remind-push"
        if not here:
            return None
        ev = self.c.get("evening", {})
        if ev.get("enabled", True) and not self.state.done(day, "evening") and hm(ev.get("at", "22:00")) <= t < hm(ev.get("until", "23:59")):
            self.state.mark(day, "evening", now)
            daily = daily_text(Path(self.cfg["cmd_dir"]), now.date())
            if daily is not None and re.search(r"^\s*-\s+気分", daily, re.M):
                return None  # もう書いてある
            self.a.ask_back(MOOD_Q, "mood", title="夜のふりかえり")
            return "evening"
        # 答えがないまま流れたら、again_min 分あとに一度だけ聞き直す（2026-12-07：22時32分に聞いて、答えずに別の話になった）
        again = int(ev.get("again_min", 30))
        first = dt.datetime.combine(now.date(), hm(ev.get("at", "22:00")))
        if (ev.get("enabled", True) and again > 0 and self.state.done(day, "evening") and not self.state.done(day, "evening-again")
                and (first + dt.timedelta(minutes=again)).time() <= t < hm(ev.get("until", "23:59"))
                and self.state.when(day, "evening", first) + dt.timedelta(minutes=again) <= now):
            self.state.mark(day, "evening-again")
            daily = daily_text(Path(self.cfg["cmd_dir"]), now.date())
            if daily is None or re.search(r"^\s*-\s+気分", daily, re.M):
                return None  # 答えてくれた（デイリーが無い日は聞かない）
            self.a.ask_back(MOOD_AGAIN_Q, "mood", title="夜のふりかえり")
            return "evening-again"
        return None

    def _remind_due(self, now: dt.datetime, here: bool) -> str | None:
        """時刻が来たリマインダーを1つ知らせる。知らせたら "reminder"（通知だけなら "reminder-push"）"""
        for it in self.rem.due(now):
            line = f"リマインダーです。{it['what']}"
            sent = self._push(line, title="リマインダー", tag="reminder-" + it["id"])
            if here:
                self.rem.mark(it["id"])
                self.a.announce(line, title="リマインダー", source="ray")
                return "reminder"
            if sent:
                self.rem.mark(it["id"])
                return "reminder-push"
        return None

    def _push(self, line: str, title: str = "予定の知らせ", tag: str = "remind") -> bool:
        """RayChat の通知（iPhone など）で知らせる。1台でも届けば True"""
        p = getattr(self.a, "push", None)
        if p is None or not getattr(p, "ready", False):
            return False
        try:
            return p.notify(title, line, "/chat", tag=tag) > 0
        except Exception as e:  # noqa: BLE001 通知の失敗で、声かけは止めない
            print(f"予定の通知のエラー：{e}")
            return False

    @staticmethod
    def _at(e: dict) -> dt.datetime:
        return dt.datetime.fromisoformat(f"{e['date']}T{e['start']}").replace(tzinfo=templates.JST)

    def _next_event(self, now: dt.datetime, lead: int) -> dict | None:
        at, events = self.events
        if self.clock() - at > EVENTS_SEC:
            today = now.date().isoformat()
            events = [e for e in visuals.collect_events(Path(self.cfg["cmd_dir"]))
                      if e["date"] == today and e.get("start") and e["kind"] in ("event", "milestone")]
            self.events = (self.clock(), events)
        for e in sorted(events, key=lambda e: e["start"]):
            left = (self._at(e) - now).total_seconds()
            if 0 < left <= lead * 60:
                return e
        return None
