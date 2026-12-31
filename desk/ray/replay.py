"""一度作った説明のプレゼンを、とっておいて使い回す（2026-12-31。2回目からは AI を呼ばない＝0トークン。画面も話も同じ）

とっておくのは、いつ聞いても答えが変わらない一般的な説明だけ：
- 「〇〇について教えて」「〇〇とは」「〇〇の仕組みを説明して」の形で、持ち主・日付・最新・調べもの・天気などの話でないもの（topic）
- 新しい会話の1つ目の質問への答え（前の話を受けた答えは、別の日に出すと話が合わない）
- 中身が答えの中に全部書いてある画面が2枚以上のもの（予定や家計のように、Ray が記録から描く画面は入れない）
- ウェブやファイルを読まずに答えたもの
「作り直して」で、とっておいた分を消して新しく作る（local.HybridBrain.ask）。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

from . import scenes, waiting
from .route import _explains, brief_ask, explain_ask

KEEP = 200
STATIC = {"text", "table", "steps", "diagram", "chart", "timeline", "comparison", "calc"}
FRESH_RE = re.compile(r"今日|本日|今週|今月|今年|今夜|現在|最近|最新|近況|話題|流行|人気|ランキング|相場|予報|結果|順位|\d{4}年")
REDO_RE = re.compile(r"^(?:今の|さっきの|この|その)?(?:説明|プレゼン(?:テーション)?|答え)?(?:を|は)?(?:もう(?:一|1)[度回])?(?:新しく)?"
                     r"(?:作り直し|作りなおし|つくり直し|つくりなおし|(?<=新しく)作っ)て(?:ください|くれる|ほしい|もらえる|よ|ね)?$")
# 何の説明かが、その文だけで決まる言い方だけ（2026-12-31：「〇〇を教えて」を全部受けると、「3番も教えて」「続きを話して」まで拾った）
_TELL = r"(?:教えて|説明して|解説して|紹介して|プレゼンして|話して|知りたい)(?:ください|くれる|ほしい|もらえる|よ|ね)?"
_TOPIC_RE = re.compile(
    r"^(?:(?:ねえ|ねぇ|えっと|じゃあ|ちなみに)(?=.{4}))?(?:"
    r"(?P<a>.{2,30}?)(?:に?ついて|とは|って(?:何|なに)|は(?:何|なに))(?:ですか|でしょうか|なの)?"
    r"|(?P<b>.{2,30}?の(?:仕組み|しくみ|違い|ちがい|特徴|歴史|意味|原理|使い方|選び方|作り方|淹れ方|やり方|方法|理由|メリット|デメリット|あらすじ))(?:を|って|は)?(?:何|なに)?(?:ですか)?"
    r")(?P<more>もう少し|もっと)?(?:(?P<x>詳しく|くわしく)|分かりやすく|わかりやすく)?(?:" + _TELL + r")?$")
# 前の話や画面を指している（それだけでは何のことか分からない）
_POINT_RE = re.compile(r"^(?:続き|つづき|もっと|詳し|くわし|自己|やり方|\d+(?:番目?|つ目|枚目|個目)?(?:の|も|$))|もう少し|もっと|君|きみ|あなた|直近")
_lock = threading.Lock()


def _flat(text: str) -> str:
    return re.sub(r"[。？！?!、,\s]+", "", unicodedata.normalize("NFKC", text))


def redo(text: str) -> bool:
    return bool(REDO_RE.match(_flat(text)))


def topic(text: str, private: bool = False) -> str:
    """使い回してよい説明の質問なら、その見出し。違えば空。private：持ち主の話かもしれない（言葉の説明「〇〇とは」だけ通す）
    記号は残す（C と C++ と C# を混ぜない）。「詳しく」は別の答えとしてとっておく"""
    if brief_ask(text) or FRESH_RE.search(text) or not _explains(text, True) or (private and not explain_ask(text)):
        return ""
    m = _TOPIC_RE.match(_flat(text))
    if not m:
        return ""
    n = m["a"] or m["b"]
    return "" if _POINT_RE.search(n) else n.lower() + ("（詳しく）" if m["more"] or m["x"] else "")


def keepable(pieces: list[str]) -> bool:
    kinds = [sc.kind for p in pieces if scenes.has_directive(p) for sc in scenes.parse(p)]
    return len(kinds) >= 2 and all(k in STATIC for k in kinds)


class Store:
    def __init__(self, cfg: dict, clock=time.time):
        c = cfg.get("present", {})
        self.days = float(c.get("reuse_days", 30)) if c.get("enabled", True) else 0
        self.path = Path(c.get("file") or "~/.ray/decks.json").expanduser()
        self.clock = clock

    def _read(self) -> dict:
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        old = self.clock() - self.days * 86400
        return {k: v for k, v in d.items() if isinstance(v, dict) and v.get("at", 0) > old} if isinstance(d, dict) else {}

    def _write(self, d: dict) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
            with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"（プレゼンをとっておけませんでした：{e}）")

    def get(self, key: str) -> dict | None:
        v = self._read().get(key) if key and self.days > 0 else None
        return v if v and v.get("pieces") and v.get("answer") and v.get("by") else None

    def put(self, key: str, answer: str, by: str, pieces: list[str]) -> bool:
        pieces = [p for p in pieces if waiting.split(p) is None and p.strip()]  # 「確認します。」などの待ちのひとことは残さない
        if not key or self.days <= 0 or not keepable(pieces):
            return False
        with _lock:
            d = self._read()
            d.pop(key, None)
            d[key] = {"at": self.clock(), "by": by, "answer": answer, "pieces": pieces}
            self._write(dict(list(d.items())[-KEEP:]))
        return True

    def drop(self, key: str) -> None:
        with _lock:
            d = self._read()
            if d.pop(key, None):
                self._write(d)
