"""早見表：フォルダの場所・再起動のしかた・テストの流し方などを、どの AI にも同じ文で渡す（2026-12-15）

ログでは、Claude が「再起動して」で再起動のやり方を Grep で探したり、Codex がフォルダを探したりして往復が増えていた。
中身は cheatsheet.md（持ち主が直しやすいように、コードとは分ける）。{cmd}・{self}・{chat} は、その Mac の場所に置きかえる。
渡す先：Claude（brain.py）・Codex（codex.py）・OpenCode（opencode.py）・Aider（aider.py）。ファイルを読める AI だけ
（無料枠・Gemini はファイルを読めないので渡さない。送る量が増えるだけのため）。
"""

from __future__ import annotations

from pathlib import Path

SHEET = Path(__file__).with_name("cheatsheet.md")


def text(cfg: dict) -> str:
    """プロンプトに足す早見表（前後に改行つき）。切ってある・ファイルが無いときは空"""
    if not cfg.get("cheatsheet", {}).get("enabled", True):
        return ""
    try:
        body = SHEET.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    from .brain import SELF_DIR, self_dir
    chat = Path(cfg.get("ui", {}).get("chat_dir") or "~/RayChat").expanduser()
    places = {"cmd": str(Path(cfg["cmd_dir"]).expanduser()), "self": str(self_dir(cfg) or SELF_DIR),
              "chat": str(chat) if chat.is_dir() else "~/RayChat"}  # 無いフォルダの場所は書かない
    for k, v in places.items():
        body = body.replace("{" + k + "}", v)
    return f"\n{body}\n"
