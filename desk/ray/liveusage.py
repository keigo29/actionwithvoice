"""Gemini Live（カメラモード）を、今日どれだけ使ったか（2026-12-09）

Gemini API には「残り」を聞く口がない（上限は AI Studio の画面でしか見られない）。
Live の無料枠は、1日の回数は無制限で、上限は1分あたりのトークン（TPM 65K）だけ（2026-12-09 に AI Studio で確かめた）。
なので、今日いちばん多かった1分間のトークン（peak_tpm）も残し、画面で上限と比べる。
なので Ray が自分で数える：つないだ回数・使った秒数・トークン（Live が返す usageMetadata の合計）・
枠の取り直し（locate）の回数・上限に当たったか。
机の Ray と iPhone 用の Ray（サーバー）は別のプロセスなので、同じファイル（~/.ray/live-usage.json）に、
鍵をかけて足していく。日は、Google の無料枠が戻る時刻（日本時間17時。[gemini] reset_hour）で切り替える。
"""
from __future__ import annotations

import fcntl
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))
FILE = Path("~/.ray/live-usage.json")
QUOTA_WORDS = ("quota", "exhausted", "1011", "resource_exhausted", "rate limit", "上限")
FIELDS = ("sessions", "seconds", "tokens", "locate")


def day_of(now: datetime, reset_hour: int = 17) -> str:
    """枠の「日」：reset_hour より前は、前の日の枠"""
    return (now - timedelta(hours=reset_hour)).date().isoformat()


def is_quota(error: str) -> bool:
    e = (error or "").lower()
    return any(w in e for w in QUOTA_WORDS)


class LiveUsage:
    def __init__(self, path: Path | str = FILE, reset_hour: int = 17, now=lambda: datetime.now(JST)):
        self.path = Path(path).expanduser()
        self.reset_hour = reset_hour
        self.now = now

    def _blank(self, day: str) -> dict:
        return {"day": day, **{k: 0 for k in FIELDS}, "peak_tpm": 0, "quota_at": ""}

    def add(self, error: str = "", peak_tpm: int = 0, **n: int) -> dict:
        """数を足す（sessions=1 など）。peak_tpm は足さずに大きいほうを残す。error が上限のエラーなら、その時刻を残す"""
        day = day_of(self.now(), self.reset_hour)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            f = open(self.path, "a+", encoding="utf-8")
        except OSError:
            return self._blank(day)
        with f:
            fcntl.flock(f, fcntl.LOCK_EX)
            f.seek(0)
            try:
                d = json.loads(f.read() or "{}")
            except ValueError:
                d = {}
            if d.get("day") != day:
                d = self._blank(day)
            for k in FIELDS:
                d[k] = int(d.get(k) or 0) + max(0, int(n.get(k) or 0))
            d["peak_tpm"] = max(int(d.get("peak_tpm") or 0), int(peak_tpm or 0))
            if is_quota(error):
                d["quota_at"] = self.now().strftime("%H:%M")
                d["quota_error"] = error[:120]
            f.seek(0)
            f.truncate()
            f.write(json.dumps(d, ensure_ascii=False))
        return d

    def keep_raw(self, samples: list) -> None:
        """Live が返した usageMetadata の数（秒・prompt・response・total）を、1回分1行で残す（新しい 50 行）"""
        p = self.path.with_name("live-usage-raw.jsonl")
        try:
            lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
            lines.append(json.dumps({"at": self.now().strftime("%Y-%m-%d %H:%M"), "samples": samples}, ensure_ascii=False))
            p.write_text("\n".join(lines[-50:]) + "\n", encoding="utf-8")
        except OSError:
            pass

    def today(self) -> dict:
        """今日の分（日が変わっていれば 0 から）"""
        day = day_of(self.now(), self.reset_hour)
        try:
            d = json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            d = {}
        return d if d.get("day") == day else self._blank(day)


def live_usage(cfg: dict | None, store: LiveUsage | None = None) -> dict | None:
    """状態の画面に出す形。カメラモードを使わない設定なら None（出さない）"""
    if not cfg or not cfg.get("live", {}).get("enabled", True):
        return None
    if str(cfg["live"].get("engine") or "").lower() in ("ray", "own", "self"):  # 自作のカメラモードは Gemini Live を使わない
        return None
    store = store or LiveUsage(cfg["live"].get("usage_file") or FILE, reset_hour=cfg.get("gemini", {}).get("reset_hour", 17))
    d = store.today()
    c = cfg["live"]
    return {"ok": True, "sessions": d["sessions"], "minutes": round(d["seconds"] / 60, 1), "tokens": d["tokens"],
            "locate": d["locate"], "quota_at": d.get("quota_at", ""), "reset_hour": store.reset_hour,
            "peak_tpm": d.get("peak_tpm", 0), "limit_tpm": c.get("tpm_limit", 65000),
            "limit_minutes": c.get("daily_minutes", 0), "limit_tokens": c.get("daily_tokens", 0)}
