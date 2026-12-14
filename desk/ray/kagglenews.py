"""Kaggle の新しいコンペを、朝のまとめで知らせる（2026-12-14）

- [kaggle] compe_words の言葉（既定は音声・会話まわり）で、新しく始まったコンペを探す（kaggle competitions list）
- Kaggle に送るのは探す言葉だけ。持ち主の記録・会話は送らない
- 1日1回まで。一度知らせたコンペは二度と言わない（~/.ray/training/news/state.json）
- はじめて探した日は、いま出ているものを「知っている」ことにして黙る（昔のコンペを一度に読み上げないため）
- 取ってきた中身（名前・締め切り）は、形を確かめてから使う。名前は Kaggle の URL の最後の部分だけを使う
"""

from __future__ import annotations

import json
import re

from . import kagglerun

JOB = "news"
DEFAULT_WORDS = ["speech", "audio", "voice"]
MAX_SEEN = 500
MAX_TELL = 2
REF_RE = re.compile(r"^(?:https://www\.kaggle\.com/(?:c|competitions)/)?([a-z0-9][a-z0-9-]{1,80})/?$")


def slug_of(ref: str) -> str:
    """「https://www.kaggle.com/competitions/abc-def」・「abc-def」→「abc-def」（形が違えば ""）"""
    m = REF_RE.match(str(ref or "").strip().lower())
    return m.group(1) if m else ""


def title_of(slug: str) -> str:
    return slug.replace("-", " ")


def parse_list(out: str) -> list[dict]:
    """kaggle competitions list --format json の出力 → [{"slug", "deadline", "reward"}]（先頭の「Next Page Token」行は飛ばす）"""
    i = out.find("[")
    if i < 0:
        return []
    try:
        rows = json.loads(out[i:])
    except ValueError:
        return []
    got = []
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict):
            continue
        slug = slug_of(r.get("ref", ""))
        if slug:
            got.append({"slug": slug, "deadline": str(r.get("deadline") or "")[:10],
                        "reward": str(r.get("reward") or "")[:30]})
    return got


def search(word: str) -> list[dict]:
    out = kagglerun.kaggle(["competitions", "list", "-s", word, "--sort-by", "recentlyCreated", "--format", "json"],
                           timeout=30)
    return parse_list(out)


def check(cfg: dict, today: str) -> list[dict]:
    """新しく見つかったコンペ（今日もう探した・はじめて探した日は []）。見つけたものは「知っている」に足す"""
    k = cfg.get("kaggle", {})
    if not k.get("compe", True):
        return []
    state = kagglerun.load_state(cfg, JOB)
    if state.get("checked_on") == today:
        return []
    found: dict[str, dict] = {}
    for word in list(k.get("compe_words") or DEFAULT_WORDS)[:5]:
        try:
            for c in search(str(word)):
                found.setdefault(c["slug"], c)
        except kagglerun.KaggleError as e:
            print(f"（Kaggle：コンペを探せませんでした：{e}）")
            return []  # 探せなかった日は「探した」にしない（次に起動したとき、もう一度）
    first = "seen" not in state
    seen = list(state.get("seen") or [])
    new = [c for s, c in found.items() if s not in seen]
    state["seen"] = (seen + [c["slug"] for c in new])[-MAX_SEEN:]
    state["checked_on"] = today
    kagglerun.save_state(cfg, JOB, state)
    return [] if first else new


def spoken(new: list[dict]) -> str:
    """朝のまとめに足す1〜2文"""
    if not new:
        return ""
    names = "、".join(title_of(c["slug"]) for c in new[:MAX_TELL])
    more = f"ほか{len(new) - MAX_TELL}件" if len(new) > MAX_TELL else ""
    head = new[0]
    due = f"締め切りは{_date(head['deadline'])}です。" if head.get("deadline") and len(new) == 1 else ""
    return f"Kaggle に、新しいコンペが{len(new)}件出ました。{names}{more}。{due}"


def _date(iso: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", iso)
    return f"{int(m.group(2))}月{int(m.group(3))}日" if m else iso
