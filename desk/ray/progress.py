"""進み具合：Ray が今なにをしているか（だれに聞いたか・どのファイルを読んだか）を、画面（RayChat）に1行ずつ出す（2026-12-06）

頼みを受けた app が sink を置き、頭（Claude・Codex・無料枠）は step() を呼ぶだけ。sink が無ければ何もしない。
"""
from __future__ import annotations

import threading
from pathlib import PurePath
from typing import Callable
from urllib.parse import urlparse

_sink: Callable[[str], None] | None = None
_lock = threading.Lock()


def set_sink(fn: Callable[[str], None] | None) -> None:
    global _sink
    with _lock:
        _sink = fn


_here = threading.local()


def mute(on: bool = True) -> None:
    """この糸（スレッド）の進み具合を出さない。裏の調べものが、いまの会話の画面に混ざらないように（2026-12-21）"""
    _here.mute = on


def step(text: str) -> None:
    if getattr(_here, "mute", False):
        return
    fn = _sink
    if fn and text:
        try:
            fn(text)
        except Exception:  # noqa: BLE001 進み具合が出せなくても、答えは続ける
            pass


def _short(s, n: int = 48) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _name(path) -> str:
    return PurePath(str(path or "")).name or _short(path)


def tool(name: str, inp: dict | None) -> str:
    """Claude の道具の使い方 → 持ち主に見せる1行"""
    inp = inp if isinstance(inp, dict) else {}
    if name == "Read":
        p = PurePath(str(inp.get("file_path") or ""))
        return f"読んでいます：{p.parent.name + '／' if p.parent.name else ''}{_name(p)}"
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return f"書きかえています：{_name(inp.get('file_path') or inp.get('notebook_path'))}"
    if name == "Grep":
        where = _name(inp.get("path")) if inp.get("path") else ""
        return f"探しています：「{_short(inp.get('pattern'), 40)}」" + (f"（{where}の中）" if where else "")
    if name in ("Glob", "LS"):
        return "ファイルを探しています"
    if name == "Bash":
        return f"コマンドを動かしています：{_short(inp.get('description') or inp.get('command'), 60)}"
    if name == "WebSearch":
        return f"ウェブで調べています：「{_short(inp.get('query'), 30)}」"
    if name == "WebFetch":
        return f"ページを読んでいます：{urlparse(str(inp.get('url') or '')).hostname or ''}"
    if name == "TodoWrite":
        todos = [t for t in inp.get("todos") or [] if isinstance(t, dict)]
        done = sum(1 for t in todos if t.get("status") == "completed")
        now = next((t.get("activeForm") or t.get("content") for t in todos if t.get("status") == "in_progress"), "")
        return f"手順 {done}/{len(todos)}" + (f"：{_short(now, 36)}" if now else "")
    if name in ("Task", "Agent"):
        return f"手分けして調べています：{_short(inp.get('description'), 30)}"
    return f"{name} を使っています"
