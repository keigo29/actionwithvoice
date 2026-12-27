"""画面の会話ログ：ターミナルに出す内容のうち、会話と知らせだけを、古い順に残しておく"""

from __future__ import annotations

import json
import re
import threading
import time
from collections import deque
from pathlib import Path

KEEP = 200
TAIL_BYTES = 256 * 1024
_LINE_RE = re.compile(r"^(\d\d:\d\d:\d\d) (.*)$")
_BOOT_RE = re.compile(r"^===== (\d{4}-\d\d-\d\d) ")
# 会話の行ではないもの：キーと状態（画面の真ん中に出ている）、起動・終了の案内、ダウンロードの進み具合
_SKIP_RE = re.compile(r"^（キー：|^（音：|^（声で書く：|^［状態］|^状態の画面：|^n8n からの知らせを受けます|^外からの知らせも|^朝のまとめ・予定の前|^ウェイクワードで"
                      r"|^おしまい$|^再起動します$|^画面のボタンで停止|^片づけ(?:が|の)|キーを押している間に話してください|^\s*File \"|it/s\]")
_JA_RE = re.compile(r"[ぁ-んァ-ヶ一-龠]")
_WARN_RE = re.compile(r"失敗|エラー|できませんでした|れませんでした|ませんでした：|上限|⚠")


def parse(line: str) -> dict | None:
    """1行 → {"kind": you / ray / notice / warn / info, "text"}。会話に関わらない行は None"""
    line = line.strip()
    if not line or _SKIP_RE.search(line):
        return None
    if line.startswith("💬"):  # 答えの全文（チャットの画面が、1文ずつの吹き出しを置きかえる）
        try:
            d = json.loads(line[1:].strip())
            return {"kind": "answer", "text": str(d.get("text") or ""), "by": str(d.get("by") or ""),
                    "note": str(d.get("note") or ""),
                    "suggest": [str(x)[:40] for x in d.get("suggest") or [] if isinstance(x, str)][:3],
                    **({"steps": [x for x in d["steps"] if isinstance(x, dict)][-30:]} if isinstance(d.get("steps"), list) and d["steps"] else {}),
                    **({"scenes": [x for x in d["scenes"] if isinstance(x, dict)][:4]} if isinstance(d.get("scenes"), list) and d["scenes"] else {})}
        except (ValueError, AttributeError):
            return None
    for mark, kind in (("🎙", "you"), ("🔊", "ray"), ("📨", "notice")):
        if line.startswith(mark):
            text = line[len(mark):].strip()
            return {"kind": kind, "text": text} if text else None
    if not _JA_RE.search(line):
        return None
    text = line.lstrip("⚠\ufe0f ")
    return {"kind": "warn" if _WARN_RE.search(line) else "info", "text": text[:400]}


class TalkLog:
    def __init__(self, keep: int = KEEP):
        self.items: deque = deque(maxlen=keep)
        self.last = 0
        self.lock = threading.Lock()
        self.local = threading.local()  # 書きかけの行は、糸ごとに分けてためる

    def add(self, line: str, at: str) -> None:
        item = parse(line)
        if item:
            with self.lock:
                self.last += 1
                self.items.append({"id": self.last, "at": at, **item})

    def write(self, s: str) -> None:
        *lines, rest = (getattr(self.local, "rest", "") + s).split("\n")
        self.local.rest = rest
        for line in lines:
            self.add(line, time.strftime("%H:%M:%S"))

    def load(self, path: Path, today: str | None = None) -> None:
        """前の起動の分（今日だけ）を ray.log から読む。再起動しても、画面の会話が消えないように"""
        today = today or time.strftime("%Y-%m-%d")
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                f.seek(max(0, f.tell() - TAIL_BYTES))
                text = f.read().decode("utf-8", "replace")
        except OSError:
            return
        day = ""  # 起動の行が出るまでは、いつの分か分からないので読まない
        for line in text.splitlines():
            if m := _BOOT_RE.match(line):
                day = m[1]
            elif day == today and (m := _LINE_RE.match(line)):
                self.add(m[2], m[1])

    def since(self, after: int = 0) -> dict:
        with self.lock:
            return {"last": self.last, "items": [i for i in self.items if i["id"] > after]}
