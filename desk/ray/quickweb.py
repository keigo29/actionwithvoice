"""ウェブの頼みを、サイトの名前を決め打ちせずに見分けて、開けば済むものはすぐ開く（2026-12-15）

1. 「開いて・出して・見せて・流して・再生して・かけて」を含む頼みだけ、速い AI（無料枠。学習に使わないと
   確かめた段を先に）に「ウェブでする頼みか・開けば済むならそのアドレス・開いたあとに操作が要るか」を JSON で聞く
2. 開けば済む（サイトを開く・検索結果を出す）：そのアドレスを、ふだんの Chrome（ログインしたまま）で開く。AI の往復なし
3. 開いたあとにクリック・再生・入力が要る：ブラウザを操作できる AI（Codex → Claude）に回す
持ち主の話かもしれない頼み（お金・予定など）は、無料枠に渡さない（呼ぶ側で止める）。
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

# ウェブでする頼みかもしれない言い方（これが無ければ AI に聞かない。ふだんの返事を遅くしないため）
# 聞き取りで「再生した」「流した」になることがある（2026-12-15）ので、「〜した」も拾う
WEB_VERB_RE = re.compile(r"(?:開い|出し|見せ|流し|再生し|かけ|表示し|押し|クリックし|プレイし)[てた]|遊んで|開け$")

PLAN_PROMPT = """持ち主が声で Ray（Mac の音声アシスタント）に頼んだ文を読み、ウェブブラウザでする頼みかを決める。JSON だけを返す。
{"web": true か false, "url": "開くアドレス", "act": true か false}
- web：ウェブのサイト・サービス（動画・音楽・地図・買い物・ニュースのサイトなど）で済ませる頼みなら true。
  Mac のアプリやファイル、Ray の画面（表・メモ・タイマーなど）、質問への答えだけでよいものは false
- url：開けば頼みが済む（または作業の入り口になる）ページ。頼まれたサイトのトップか、そのサイトの検索結果のページ。
  検索の形が分からなければ https://www.google.com/search?q=… 。分からなければ ""
- act：開いたあとに、クリック・再生・入力などの操作が要るなら true。開いて見せるだけで済むなら false
- 頼みに無い言葉（曲名・店の名前など）を足さない"""


@dataclass
class Plan:
    web: bool
    url: str = ""
    act: bool = False


def may_be_web(text: str) -> bool:
    return bool(WEB_VERB_RE.search(text))


def parse(raw: str) -> Plan | None:
    """AI の返事（JSON）を読む。読めない・形が違えば None"""
    m = re.search(r"\{.*\}", raw or "", re.S)
    if not m:
        return None
    try:
        d = json.loads(m[0])
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    url = str(d.get("url") or "").strip()
    if url and not re.match(r"^https://[^\s/]+\.[^\s/]+", url):
        url = ""  # https のウェブのアドレスだけ（file: や javascript: は開かない）
    return Plan(web=d.get("web") is True, url=url, act=d.get("act") is True)


def ask_plan(free, text: str) -> Plan | None:
    """無料枠に聞く（学習に使わないと確かめた段を先に）。持ち主の話かもしれない頼みは、呼ぶ側で渡さない。
    ふだんの一般の質問と同じ線引き。聞ける段が無ければ None"""
    if free is None:
        return None
    safe = set(free.no_training())
    tiers = sorted(free.available(), key=lambda t: t["name"] not in safe)
    if not tiers:
        return None
    tier = tiers[0]
    st = free._st(tier)
    st["count"] += 1
    free._save()
    body = {"model": tier["model"], "temperature": 0, "max_tokens": 200, "stream": False,
            "messages": [{"role": "system", "content": PLAN_PROMPT}, {"role": "user", "content": text}]}
    body.update({k: v for k, v in tier.get("body", {}).items() if k != "stream"})
    from .freetier import USER_AGENT
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {free.key(tier)}", "User-Agent": USER_AGENT}
    headers.update(tier.get("headers", {}))
    req = urllib.request.Request(free.url(tier), json.dumps(body).encode(), headers=headers)
    try:
        with free.urlopen(req, timeout=8) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
        return parse(d["choices"][0]["message"]["content"])
    except (OSError, ValueError, KeyError, IndexError, TypeError) as e:
        print(f"ウェブの頼みかを確かめられませんでした：{e}")
        return None


def open_url(cfg: dict, url: str, run=subprocess.run) -> bool:
    """ふだんの Chrome（[browser] quick_app）で開く。開けなければ、ふだんのブラウザで"""
    app = cfg.get("browser", {}).get("quick_app", "Google Chrome")
    try:
        if app and run(["open", "-a", app, url], capture_output=True, timeout=10).returncode == 0:
            return True
        return run(["open", url], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def site_of(url: str) -> str:
    host = urllib.parse.urlsplit(url).hostname or ""
    return host.removeprefix("www.")


def enabled(cfg: dict) -> bool:
    b = cfg.get("browser", {})
    return b.get("enabled", True) and b.get("quick", True)
