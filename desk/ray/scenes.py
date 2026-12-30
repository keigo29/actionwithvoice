"""返事を「場面」に分ける。

Claude の返事の中で、行の頭が「@画面」の行は画面の指示（種類と JSON）、
それ以外の行は読み上げる文。指示の行から次の指示の行までが1つの場面になる。

    @画面 calendar {"range": "week"}
    今週は予定が4つあります。
    @画面 calendar {"range": "week", "highlight": ["2026-11-18 19:00"]}
    火曜の19時から飲み会です。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from . import guard

# JSON の終わりの括弧がずれていても指示の行として受ける（Groq が「…]]]」と } を書き忘れた。読み取りは loads_loose）
DIRECTIVE_RE = re.compile(r"^\s*[@＠](?:画面|screen)\s+([^\s{]+)\s*(\{.*)?\s*$", re.I)


def loads_loose(raw: str):
    """1行の JSON を読む。終わりの括弧の数ずれ（多い・足りない）だけは直して読む。だめなら {}"""
    raw = raw.strip()
    tries = [raw]
    body = raw.rstrip("]}")
    for tail in ("}", "]}", "]]}", "\"]]}", "\"}"):
        tries.append(body + tail)
    for t in tries:
        try:
            v = json.loads(t)
            return v if isinstance(v, dict) else {}
        except json.JSONDecodeError:
            try:
                v, _ = json.JSONDecoder().raw_decode(t)  # 正しい JSON のあとに余計な括弧
                if isinstance(v, dict):
                    return v
            except json.JSONDecodeError:
                pass
    return {}


@dataclass
class Scene:
    speech: str = ""
    kind: str | None = None
    params: dict = field(default_factory=dict)
    visual: dict | None = None  # visuals.build の結果


# 書き崩れた画面の指示：「@workout {…}」「@クロード workout {…}。話す文」（Codex が書いた）。知っている種類のときだけ直す
KNOWN = ("calendar|note|todos|habits|body|kakei|workout|weather|diff|web|sources|table|steps|calc|confirm|text|diagram|chart|image|link|timeline|comparison")
_LOOSE_RE = re.compile(r"^\s*[@＠]\s*(?:画面|screen|クロード|claude)?\s*(" + KNOWN + r")\s*(\{.*)$", re.I)


_OPEN_RE = re.compile(r"^\s*[@＠]\s*(?:画面|screen|クロード|claude)?\s*[^\s{]+\s*(\{.*)$", re.I)


def _join_split_json(lines: list[str], most: int = 80) -> list[str]:
    """指示の JSON を何行にも分けて書いたもの（Gemini）を1行につなぐ。閉じなければそのまま（2026-12-22）"""
    def closed(raw: str) -> bool:
        try:
            json.JSONDecoder().raw_decode(raw)
            return True
        except json.JSONDecodeError:
            return False

    out, i = [], 0
    while i < len(lines):
        line = lines[i]
        m = _OPEN_RE.match(line)
        if m and not closed(m.group(1)):
            raw, j = m.group(1), i + 1
            while j < len(lines) and j < i + most and not closed(raw):
                raw += " " + lines[j].strip()
                j += 1
            if closed(raw):
                out.append(line[:m.start(1)] + raw)
                i = j
                continue
        out.append(line)
        i += 1
    return out


def normalize(text: str) -> str:
    """書き崩れた指示を「@画面 種類 {JSON}」の行に直し、同じ行のうしろに続く話す文は次の行に分ける"""
    out = []
    for line in _join_split_json((text or "").splitlines()):
        m = _LOOSE_RE.match(line)
        if m:
            raw = m.group(2)
            try:
                _, end = json.JSONDecoder().raw_decode(raw)
            except json.JSONDecodeError:
                end = len(raw)
            rest = raw[end:].lstrip("。、 　")
            out.append(f"@画面 {m.group(1).lower()} {raw[:end]}")
            if rest.strip():
                out.append(rest)
            continue
        out.append(line)
    return "\n".join(out)


def has_directive(text: str) -> bool:
    return any(DIRECTIVE_RE.match(line) for line in normalize(text).splitlines())


def parse(text: str) -> list[Scene]:
    scenes: list[Scene] = []
    cur = Scene()
    for line in normalize(text).splitlines():
        m = DIRECTIVE_RE.match(line)
        if m:
            if cur.speech.strip() or cur.kind:
                scenes.append(cur)
            params = loads_loose(m[2]) if m[2] else {}
            cur = Scene(kind=m[1], params=params)
        elif line.strip():
            cur.speech = guard.join([cur.speech, line])
    if cur.speech.strip() or cur.kind:
        scenes.append(cur)
    return scenes


def strip_directives(text: str) -> str:
    """ログや読み上げ用に、指示の行を消した文"""
    return guard.join(l for l in normalize(text).splitlines() if l.strip() and not DIRECTIVE_RE.match(l))
