"""Ray の見守り：数分ごとに、Cloudflare の見守り（actionwithvoice の src/watch.js）へ「生きている」と知らせる（2026-12-12）

- Ray は Tailscale の中にしか開いていないので、外からは見に行けない。だから Ray から知らせる
- しばらく知らせが無ければ、Cloudflare がスマホ（ntfy）に「止まっています」と知らせる
- 送るのは「どの Ray か」だけ。持ち主のデータは送らない
- [watch] url が空なら、何もしない
"""

from __future__ import annotations

import json
import threading
import urllib.request


def ping(cfg: dict, who: str, urlopen=urllib.request.urlopen) -> bool:
    w = cfg.get("watch", {})
    if not w.get("url") or not w.get("token"):
        return False
    req = urllib.request.Request(
        w["url"].rstrip("/") + "/ray/alive", data=json.dumps({"who": who}).encode(), method="POST",
        headers={"Authorization": f"Bearer {w['token']}", "Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception:  # ネットが切れていても、Ray は止めない（知らせが届かないこと自体が、見守りの合図になる）
        return False


def start(cfg: dict, who: str, urlopen=urllib.request.urlopen) -> threading.Thread | None:
    """裏で知らせ続ける糸を始める。[watch] url が空なら None"""
    w = cfg.get("watch", {})
    if not w.get("url") or not w.get("token"):
        return None
    every = max(60, int(w.get("every_sec", 300)))
    stop = threading.Event()

    def loop():
        while not stop.is_set():
            ping(cfg, who, urlopen=urlopen)
            stop.wait(every)

    t = threading.Thread(target=loop, daemon=True, name="ray-heartbeat")
    t.stop = stop  # type: ignore[attr-defined]
    t.start()
    return t
