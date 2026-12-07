"""Ray からチャットへ送る画像（Mac の画面の写真など）

- 置き場所：desk/ray/outbox/（git には入れない）。チャットは /api/out/<名前> で読む（ui.py。ログインした人だけ）
- 返事の中では、Markdown の `![説明](/api/out/名前.png)` と書くと、チャットが画像として出す（RayChat の md）
- 画面の写真は macOS の screencapture で撮る。初めては Mac の「画面収録」の許可が要る（システム設定 → プライバシーとセキュリティ）
- 古い写真は、撮るたびに片づける（7日より古いもの・51枚目より前のもの）
"""

from __future__ import annotations

import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Callable

OUT_DIR = Path(__file__).resolve().parent / "outbox"
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}\.(png|jpg|jpeg|webp|gif)")
TYPES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
KEEP_DAYS = 7
KEEP_MAX = 50


def tidy(now: float | None = None, directory: Path | None = None) -> None:
    d = directory or OUT_DIR
    if not d.is_dir():
        return
    now = now or time.time()
    files = sorted((f for f in d.iterdir() if f.is_file() and NAME_RE.fullmatch(f.name)), key=lambda f: f.stat().st_mtime, reverse=True)
    for k, f in enumerate(files):
        try:
            if k >= KEEP_MAX or now - f.stat().st_mtime > KEEP_DAYS * 86400:
                f.unlink()
        except OSError:
            pass


def capture_screen(run: Callable = subprocess.run, directory: Path | None = None) -> str | None:
    """Mac の画面（全体）を撮って、ファイル名を返す。撮れなければ None（許可が無いときは、真っ黒か空の画像になる）"""
    d = directory or OUT_DIR
    d.mkdir(parents=True, exist_ok=True)
    name = f"screen-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}.png"
    out = d / name
    try:
        # -x：シャッター音なし。-t png：形式。メインの画面だけ（-m）
        r = run(["screencapture", "-x", "-m", "-t", "png", str(out)], capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(r, "returncode", 1) != 0 or not out.is_file() or out.stat().st_size < 1000:
        out.unlink(missing_ok=True)
        return None
    tidy(directory=d)
    return name


def markdown(name: str, alt: str) -> str:
    return f"![{alt}](/api/out/{name})"
