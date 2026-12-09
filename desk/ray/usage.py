"""使える残り：Claude（Pro の枠）と Gemini（無料枠）の残りを、状態の画面に出す

- Claude：Claude Code がログインに使っている鍵（Mac のキーチェーン）で、Anthropic に今の使用率を聞く。
  /usage で見えるのと同じもの（5時間の枠と、1週間の枠）。回数ではなく「残り何％」で返ってくる。
  鍵は Anthropic にだけ送る。取れなければ画面には「不明」と出す（Ray の動きには影響しない）
- Gemini：Ray が数えている回数（GeminiBrain.count）と、上限（daily_limit）から出す
- Tavily（検索 API）：Tavily に今のプランの使用回数と上限を聞く（/usage。検索の枠は使わない）。鍵は Tavily にだけ送る
- 無料枠の多段（Groq・Mistral・Cloudflare・OpenRouter）：Ray が数えている段ごとの今日の回数（FreeTierBrain）と、上限（daily_limit）から出す
- Gemini Live（カメラモード）：残りを聞く口がないので、Ray が数えた今日の分（liveusage.py）を出す
- Codex：codex app-server に account/rateLimits/read で聞く（ログインは Codex が持つ。Ray は鍵に触れない。利用枠は使わない）
"""

from __future__ import annotations

import fcntl
import json
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from .brain import clean_env

CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TAVILY_USAGE_URL = "https://api.tavily.com/usage"
KEYCHAIN_SERVICE = "Claude Code-credentials"
CREDENTIALS_FILE = Path.home() / ".claude" / ".credentials.json"


def _claude_token(run=subprocess.run) -> str | None:
    raw = ""
    try:
        raw = run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                  capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    if not raw and CREDENTIALS_FILE.exists():
        raw = CREDENTIALS_FILE.read_text()
    try:
        return json.loads(raw)["claudeAiOauth"]["accessToken"]
    except (ValueError, KeyError, TypeError):
        return None


def _window(w: dict | None) -> dict | None:
    if not w or w.get("utilization") is None:
        return None
    used = float(w["utilization"])
    return {"left": max(0, round(100 - used)), "resets_at": w.get("resets_at")}


def claude_usage(urlopen=urllib.request.urlopen, token=_claude_token) -> dict:
    tok = token()
    if not tok:
        return {"ok": False, "why": "ログインの鍵が見つかりません"}
    req = urllib.request.Request(CLAUDE_USAGE_URL, headers={
        "Authorization": f"Bearer {tok}", "anthropic-beta": "oauth-2025-04-20", "User-Agent": "ray"})
    try:
        with urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"ok": False, "why": f"エラー {e.code}"}
    except (OSError, ValueError) as e:
        return {"ok": False, "why": str(e)[:60]}
    return {"ok": True, "five_hour": _window(data.get("five_hour")), "seven_day": _window(data.get("seven_day"))}


SHARED_FILE = Path.home() / ".cache" / "ray" / "claude-usage.json"
SHARE_SEC = 120        # この秒数のうちは、ほかの Ray（机・iPhone 用）が調べた残りを使う
BACKOFF_SEC = 600      # 断られた（429 など）あと、聞き直すまで
KEEP_SEC = 1800        # 断られている間、前の残りを「○時時点」として出しておく長さ


def shared_claude_usage(fetch=claude_usage, path: Path = SHARED_FILE, now=time.time) -> dict:
    """Claude の残り。2つの Ray で分け合い、聞きすぎて断られないようにする"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "a+", encoding="utf-8")
    except OSError:
        return fetch()
    with f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        try:
            d = json.loads(f.read())
        except ValueError:
            d = {}
        t, last, good = now(), d.get("last"), d.get("good")
        age = t - d.get("at", 0)
        if not last or age < 0 or age >= (SHARE_SEC if last.get("ok") else BACKOFF_SEC):
            last = fetch()
            d = {"at": t, "last": last, "good": {"at": t, "usage": last} if last.get("ok") else good}
            f.seek(0)
            f.truncate()
            f.write(json.dumps(d, ensure_ascii=False))
            f.flush()
            good = d["good"]
    if not last.get("ok") and good and 0 <= t - good["at"] < KEEP_SEC:
        return {**good["usage"], "as_of": datetime.fromtimestamp(good["at"]).strftime("%H:%M")}
    return last


def tavily_usage(search, urlopen=urllib.request.urlopen) -> dict | None:
    """検索 API（Tavily）の今の枠。プランの上限（plan_limit）と使った回数（plan_usage）から残りを出す"""
    if search is None:
        return None
    c = search.c
    if not c.get("enabled") or c.get("provider", "tavily") != "tavily":
        return None
    if not search.key:
        return {"ok": False, "why": "鍵がありません"}
    req = urllib.request.Request(TAVILY_USAGE_URL, headers={"Authorization": f"Bearer {search.key}", "User-Agent": "ray"})
    try:
        with urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"ok": False, "why": f"エラー {e.code}"}
    except (OSError, ValueError) as e:
        return {"ok": False, "why": str(e)[:60]}
    acc, key = data.get("account") or {}, data.get("key") or {}
    limit = acc.get("plan_limit") or key.get("limit")
    used = acc.get("plan_usage") if acc.get("plan_usage") is not None else key.get("usage")
    if not limit or used is None:
        return {"ok": False, "why": "残りが分かりません"}
    return {"ok": True, "used": int(used), "limit": int(limit), "left": max(0, int(limit) - int(used)),
            "plan": acc.get("current_plan") or ""}


def _codex_window(w: dict | None) -> dict | None:
    if not w or w.get("usedPercent") is None:
        return None
    # 枠の長さはプランで違う（5時間・1週間・30日など）
    mins = w.get("windowDurationMins") or 0
    if not mins:
        name = "枠"
    elif mins == 10080:
        name = "1週間"
    elif mins >= 1440:
        name = f"{mins // 1440}日"
    else:
        name = f"{max(1, mins // 60)}時間"
    at = w.get("resetsAt")
    return {"name": name, "left": max(0, round(100 - float(w["usedPercent"]))),
            "resets_at": datetime.fromtimestamp(at).astimezone().isoformat() if at else None}


def codex_usage(c: dict | None, popen=subprocess.Popen, which=shutil.which, timeout: float = 15) -> dict | None:
    """Codex の今の枠。codex が入っていなければ、使う設定のときだけ理由を出す"""
    if c is None:
        return None
    path = which(c.get("bin") or "codex")
    if not path:
        return {"ok": False, "why": "codex がありません"} if c.get("enabled") else None
    messages = [
        {"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "ray", "title": "Ray", "version": "1"}}},
        {"method": "initialized"},
        {"method": "account/rateLimits/read", "id": 2},
    ]
    try:
        proc = popen([path, "app-server"], env=clean_env(), text=True,
                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError as e:
        return {"ok": False, "why": str(e)[:60]}
    timer = threading.Timer(timeout, proc.kill)  # 返事が来なければ打ち切る
    timer.start()
    reply = None
    try:
        proc.stdin.write("".join(json.dumps(m) + "\n" for m in messages))
        proc.stdin.flush()  # 返事が来るまで入力は閉じない
        for line in proc.stdout:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("id") == 2:
                reply = d
                break
    except OSError as e:
        return {"ok": False, "why": str(e)[:60]}
    finally:
        timer.cancel()
        proc.kill()
        proc.wait()
    if reply is None:
        return {"ok": False, "why": "返事がありません"}
    if reply.get("error"):
        return {"ok": False, "why": str(reply["error"].get("message") or "エラー")[:60]}
    limits = (reply.get("result") or {}).get("rateLimits") or {}
    windows = [w for w in (_codex_window(limits.get(k)) for k in ("primary", "secondary")) if w]
    if not windows:
        return {"ok": False, "why": "残りが分かりません"}
    return {"ok": True, "windows": windows}


def gemini_usage(gemini) -> dict | None:
    if gemini is None:
        return None
    c = gemini.c
    if not c["enabled"]:
        return {"ok": False, "why": "使っていません"}
    if not gemini.key:
        return {"ok": False, "why": "鍵がありません"}
    if hasattr(gemini, "_load"):
        gemini._load()  # 別に動いている Ray が使った分も入れる
    gemini.available()  # 日が変わっていれば数を戻す
    limit = c["daily_limit"]
    left = 0 if gemini.exhausted_day == gemini.day else max(0, limit - gemini.count)
    return {"ok": True, "left": left, "limit": limit, "reset_hour": c["reset_hour"],
            "search": bool(c["search"]) and gemini.search_available(),
            "search_used": gemini.search_count, "search_limit": c.get("search_daily_limit", 0),
            "search_on": bool(c["search"])}


def free_usage(free) -> list[dict] | None:
    """段ごとの今日の回数。上限が分からない段（daily_limit = 0）は limit 0 で返し、画面は「今日 N回」と出す"""
    if free is None:
        return None
    if not free.c.get("enabled", True):
        return []
    free._load()  # 別に動いている Ray が使った分も入れる
    out = []
    for t in free.tiers():
        st = free._st(t)
        limit = t.get("daily_limit", 0)
        row = {"name": t["name"], "used": st["count"], "limit": limit,
               "reset_hour": t.get("reset_hour", 9), "exhausted": st["exhausted"]}
        if not free.key(t):
            row["why"] = "鍵がありません"
        elif not t.get("model"):
            row["why"] = "モデル名がありません"
        elif not free.url(t):
            row["why"] = "URL が埋まりません"
        row["ok"] = "why" not in row
        row["left"] = 0 if st["exhausted"] else max(0, limit - st["count"]) if limit else None
        out.append(row)
    return out


class UsageWatcher:
    """裏で残りを調べて、hub の usage に入れる。返事が終わるたび（待機中に戻ったとき）にも調べ直す"""

    def __init__(self, hub, gemini=None, claude_every: float = 300, every: float = 30,
                 fetch_claude=shared_claude_usage, clock=time.monotonic, search=None, fetch_tavily=tavily_usage,
                 codex: dict | None = None, fetch_codex=codex_usage, free=None, cfg: dict | None = None):
        self.hub = hub
        self.cfg = cfg  # Gemini Live（カメラモード）の今日の分を出すのに使う（liveusage.py）
        self.free = free
        self.codex_cfg = codex
        self.fetch_codex = fetch_codex
        self.codex: dict | None = None
        self.gemini = gemini
        self.search = search
        self.fetch_tavily = fetch_tavily
        self.tavily: dict | None = None
        self.claude_every = claude_every
        self.every = every
        self.fetch_claude = fetch_claude
        self.clock = clock
        self.claude: dict = {"ok": False, "why": "調べています"}
        self.claude_at: float | None = None
        self.wake = threading.Event()

    def refresh(self, force_claude: bool = False) -> dict:
        now = self.clock()
        if force_claude or self.claude_at is None or now - self.claude_at >= self.claude_every:
            self.claude = self.fetch_claude()
            self.tavily = self.fetch_tavily(self.search)  # Tavily も Claude と同じ間隔で聞く
            self.codex = self.fetch_codex(self.codex_cfg)  # Codex も同じ間隔
            self.claude_at = now
        usage = {"claude": self.claude, "gemini": gemini_usage(self.gemini), "tavily": self.tavily, "codex": self.codex,
                 "free": free_usage(self.free), "live": self._live(), "checked": datetime.now().strftime("%H:%M")}
        self.hub.set(usage=usage)
        return usage

    def _live(self) -> dict | None:
        from .liveusage import live_usage
        try:
            return live_usage(self.cfg)
        except Exception as e:  # 数えたファイルが壊れていても、ほかの残りは出す
            return {"ok": False, "why": f"数えられませんでした：{e}"[:80]}

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._watch, daemon=True).start()

    def _loop(self) -> None:
        while True:
            try:
                self.refresh()
            except Exception as e:  # 残りの表示が壊れても、Ray は止めない
                print(f"使える残りを調べられませんでした：{e}")
            self.wake.wait(self.every)
            self.wake.clear()

    def _watch(self) -> None:
        """考えている／話している → 待機中 になったら、すぐ調べ直す（Claude は1分あけて）"""
        q = self.hub.subscribe()
        prev = None
        while True:
            state = q.get().get("state")
            if state in ("idle", "confirm") and prev in ("thinking", "speaking"):
                if self.claude_at is not None and self.clock() - self.claude_at >= 60:
                    self.claude_at = None
                self.wake.set()
            prev = state
