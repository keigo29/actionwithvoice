"""チャットの Ray（RayChat）のチャット：ChatGPT のように、話ごとに分けて残す

- 1つのチャット＝1つのファイル（<id>.json）。中身は題・やり取り・会話の続き（Claude のセッションなど）
- 置き場所は [ui] chats_dir（既定 ~/.ray/chats）。机の Ray と iPhone 用の Ray（同じ Mac）が同じ場所を読むので、
  Mac で始めたチャットの続きを iPhone で書ける
- 声の Ray の話（その日の会話ログ）は、チャットとは別（RayChat の「声の Ray と共有」）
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
TITLE_MAX = 40
KEEP_MESSAGES = 400  # 1つのチャットに残すやり取りの数（古いものから消す。会話の続きは state が持つ）


def _title(text: str) -> str:
    """最初の頼みから題を作る（画像の頼みは、質問の部分だけ）"""
    m = re.search(r"。質問：(.*)$", text, re.S)
    t = re.sub(r"\s+", " ", (m[1] if m else text)).strip()
    t = re.sub(r"（現在地はおよそ緯度[-\d.]+、経度[-\d.]+）$", "", t)
    return t[:TITLE_MAX] + ("…" if len(t) > TITLE_MAX else "")


class Chats:
    def __init__(self, folder: str | Path, clock=time.time):
        self.dir = Path(folder).expanduser()
        self.clock = clock
        self.lock = threading.Lock()

    def _path(self, cid: str) -> Path | None:
        return self.dir / f"{cid}.json" if ID_RE.fullmatch(cid or "") else None

    def _read(self, cid: str) -> dict | None:
        p = self._path(cid)
        if not p or not p.is_file():
            return None
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return d if isinstance(d, dict) else None

    def _write(self, d: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)  # 会話の中身なので、自分だけが読める
        p = self._path(d["id"])
        tmp = p.with_suffix(f".{secrets.token_hex(4)}.tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)  # 書きかけを読まれないように、まとめて置きかえる

    # ------------------------------------------------------------ 画面から

    def list(self) -> list[dict]:
        out = []
        for p in self.dir.glob("*.json") if self.dir.is_dir() else []:
            d = self._read(p.stem)
            if d:
                out.append({"id": d["id"], "title": d.get("title") or "新しいチャット",
                            "updated": d.get("updated", 0), "count": len(d.get("messages", []))})
        return sorted(out, key=lambda c: c["updated"], reverse=True)

    def create(self, title: str = "") -> dict:
        now = self.clock()
        d = {"id": secrets.token_hex(8), "title": _title(title) if title else "", "created": now, "updated": now,
             "messages": [], "state": {}}
        with self.lock:
            self._write(d)
        return {"id": d["id"], "title": d["title"] or "新しいチャット"}

    def get(self, cid: str) -> dict | None:
        d = self._read(cid)
        if not d:
            return None
        return {"id": d["id"], "title": d.get("title") or "新しいチャット", "messages": d.get("messages", [])}

    def rename(self, cid: str, title: str) -> bool:
        with self.lock:
            d = self._read(cid)
            title = re.sub(r"\s+", " ", title).strip()[:TITLE_MAX]
            if not d or not title:
                return False
            d["title"] = title
            self._write(d)
        return True

    def delete(self, cid: str) -> bool:
        p = self._path(cid)
        with self.lock:
            if not p or not p.is_file():
                return False
            p.unlink()
        return True

    # ------------------------------------------------------------ Ray から

    def state(self, cid: str) -> dict | None:
        """会話の続き（Assistant.thread が入れかえる）。無いチャットなら None"""
        d = self._read(cid)
        return d.get("state", {}) if d else None

    def add(self, cid: str, role: str, text: str, state: dict | None = None, **extra) -> None:
        """やり取りを1つ足す（role：you / ray）。最初の頼みが題になる"""
        with self.lock:
            d = self._read(cid)
            if not d:
                return
            msg = {"role": role, "text": text, "at": time.strftime("%H:%M:%S"),
                   "date": time.strftime("%Y-%m-%d"), **{k: v for k, v in extra.items() if v}}
            d["messages"] = (d.get("messages", []) + [msg])[-KEEP_MESSAGES:]
            if role == "you" and not d.get("title"):
                d["title"] = _title(text)
            if state is not None:
                d["state"] = state
            d["updated"] = self.clock()
            self._write(d)
