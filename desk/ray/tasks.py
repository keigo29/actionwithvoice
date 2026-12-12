"""頼みごとの記録：RayChat の「タスク」カード用（2026-12-07）

- チャットの頼み1つ＝1つの記録（<id>.json）。状態は running（動いている）・done（できた）・failed（止めた・失敗）
- 中身：頼み・どのチャットか・進み具合（steps）・結果（答えの頭の部分）・答えた頭・かかった秒数
- 置き場所は ray_home の tasks（既定 ~/.ray/tasks。Cmd には入れない）。古いものから消して KEEP 件だけ残す
- Ray が起動し直されたとき、動いたままの記録は failed（途中で止まった）にする
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

ID_RE = re.compile(r"[a-f0-9]{16}")
KEEP = 60          # 残す数
TITLE_MAX = 60
RESULT_MAX = 400   # 結果は頭の部分だけ。全文はチャットで読む


def _one_line(text: str, n: int) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    return t[:n] + ("…" if len(t) > n else "")


class Tasks:
    def __init__(self, folder: str | Path, clock=time.time):
        self.dir = Path(folder).expanduser()
        self.clock = clock
        self.lock = threading.Lock()
        self._settle_left_running()

    def _path(self, tid: str) -> Path | None:
        return self.dir / f"{tid}.json" if ID_RE.fullmatch(tid or "") else None

    def _read(self, tid: str) -> dict | None:
        p = self._path(tid)
        if not p or not p.is_file():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return d if isinstance(d, dict) else None

    def _write(self, d: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        p = self._path(d["id"])
        tmp = p.with_suffix(f".{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)

    def _settle_left_running(self) -> None:
        """起動し直す前に動いていた記録は、途中で止まったことにする"""
        for p in self.dir.glob("*.json") if self.dir.is_dir() else []:
            d = self._read(p.stem)
            if d and d.get("state") == "running":
                d.update(state="failed", result="Ray が起動し直されたので、途中で止まりました", finished=self.clock())
                self._write(d)

    # ------------------------------------------------------------ Ray から

    def start(self, text: str, thread: str = "") -> str:
        now = self.clock()
        d = {"id": secrets.token_hex(8), "title": _one_line(text, TITLE_MAX), "thread": thread,
             "state": "running", "started": now, "finished": None, "steps": [], "result": "", "by": ""}
        with self.lock:
            self._write(d)
            self._prune()
        return d["id"]

    def update(self, tid: str, steps: list[dict]) -> None:
        """動いている間の進み具合（画面に出している1行ずつ）を写す"""
        with self.lock:
            d = self._read(tid)
            if d and d.get("state") == "running":
                d["steps"] = [{"text": str(s.get("text", ""))[:80], "sec": s.get("sec")} for s in steps][-12:]
                self._write(d)

    def finish(self, tid: str, ok: bool, result: str = "", by: str = "", steps: list[dict] | None = None) -> None:
        with self.lock:
            d = self._read(tid)
            if not d:
                return
            now = self.clock()
            d.update(state="done" if ok else "failed", finished=now, by=by or "",
                     result=_one_line(result, RESULT_MAX), sec=round(now - d.get("started", now), 1))
            if steps is not None:
                d["steps"] = [{"text": str(s.get("text", ""))[:80], "sec": s.get("sec")} for s in steps][-12:]
            self._write(d)

    def _prune(self) -> None:
        files = sorted(self.dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for p in files[KEEP:]:
            p.unlink(missing_ok=True)

    # ------------------------------------------------------------ 画面から

    def list(self) -> dict:
        """新しい順。動いているものを先に出す"""
        out = [d for d in (self._read(p.stem) for p in (self.dir.glob("*.json") if self.dir.is_dir() else [])) if d]
        out.sort(key=lambda d: (d.get("state") != "running", -(d.get("started") or 0)))
        return {"tasks": out}
