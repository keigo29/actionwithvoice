"""「〇〇について」「〇〇とは」に答える前に、ウィキペディアの書き出しを読んで渡す（鍵なし・無料・約0.6秒）

速い無料枠は、覚えている知識だけで長く話すと、名前や会社を作る
（2026-12-31：トニー・スタークを「スタン・ローデス社の創業者」と2回言った）。
外に出すのは「〇〇」の名前だけ。持ち主の話かもしれない質問（ノートと同じ名前など）では使わない（呼ぶ側 local._facts が決める）。
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.parse
import urllib.request

API = "https://ja.wikipedia.org/w/api.php?"
AGENT = "voice-assistant/1.0"  # 名前や連絡先は書かない
TIMEOUT = 2.0
PAGES = 3          # 名前が同じ別の人・物もあるので、候補をいくつか渡して、質問に合うものを選ばせる
INTRO_CHARS = 350
SHORT_INTRO = 250  # いちばん合うページの書き出しがこれより短ければ、本文の初めも読む
TOP_CHARS = 900
KEEP = 100
_seen: dict[str, list[tuple[str, str]]] = {}

RULES = """

下は、レイがウィキペディアから読んだ資料です。
- 人の名前・会社・作品・日付・数・出来事は、資料に書いてあることだけを言う。覚えている知識で足さない
- 候補がいくつかあるときは、質問に合うものだけを使う（同じ名前の別の人・物を混ぜない）。どれも合わなければ、資料は使わず、確かなことだけを短く答える
- 資料が短ければ、水増しせずに場面を減らす。「資料によると」とは言わない
"""
# 資料を読めなかったとき：長く話すほど作り話になるので、短く答えさせる
NONE = "（資料なし）"
NONE_RULES = """

この名前の資料は読めませんでした。確かに知っているときだけ、それが何かを1〜2文で言う。会社・人の名前・日付・経歴・数は言わない。画面は多くて1つ。
確かに知らなければ「@検索」とだけ書く。"""


def _get_json(params: dict, urlopen):
    req = urllib.request.Request(API + urllib.parse.urlencode({"format": "json", **params}), headers={"User-Agent": AGENT})
    with urlopen(req, timeout=TIMEOUT) as r:
        return json.load(r)


def _get(params: dict, urlopen) -> list[dict]:
    d = _get_json({"action": "query", "prop": "extracts", "explaintext": 1, "redirects": 1, "generator": "search", **params}, urlopen)
    return sorted(d.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 99))


def _norm(s: str) -> str:
    return re.sub(r"[\W_]", "", unicodedata.normalize("NFKC", s)).lower()


def _about(term: str, pages: list[tuple[str, str]]) -> bool:
    """その名前のページか。題か書き出しに名前が出てくる（「・」や空白の違いは見ない）"""
    return any(_norm(term) in _norm(t) or _norm(term) in _norm(b) for t, b in pages)


def _title(term: str, urlopen) -> str:
    """あいまい検索で、ページの題を探す（聞き取りには「・」が無い：「チャドウィックボーズマン」で声優のページが出た。2026-12-31）"""
    d = _get_json({"action": "opensearch", "search": term, "limit": 1, "profile": "fuzzy", "redirects": "resolve"}, urlopen)
    return str(d[1][0]) if isinstance(d, list) and len(d) > 1 and d[1] else ""


def _intros(term: str, urlopen) -> list[tuple[str, str]]:
    return [(str(p.get("title", "")), str(p.get("extract") or "").strip()[:INTRO_CHARS])
            for p in _get({"gsrsearch": term, "gsrlimit": PAGES, "exintro": 1, "exlimit": PAGES}, urlopen)]


def _one(term: str, urlopen) -> list[tuple[str, str]]:
    """（ページの題, 文）を、合いそうな順に。続けて何件も聞くと断られるので、1件ずつ聞き、読んだものは覚えておく"""
    if term in _seen:
        return _seen[term]
    name, out = term, _intros(term, urlopen)
    if not _about(term, out):
        name = _title(term, urlopen)
        out = _intros(name, urlopen) if name else []
        if not name or not _about(name, out):
            return []  # 関係のないページは渡さない
    whole = True
    if out and len(out[0][1]) < SHORT_INTRO:
        try:
            top = _get({"gsrsearch": name, "gsrlimit": 1, "exchars": TOP_CHARS, "exlimit": 1}, urlopen)
            if top and top[0].get("title") == out[0][0] and top[0].get("extract"):
                out[0] = (out[0][0], str(top[0]["extract"]).strip())
        except Exception:  # noqa: BLE001 書き出しだけでも答えられる
            whole = False  # 次に聞かれたときに、読み直す
    out = [(t, b) for t, b in out if t and b]
    if out and whole:
        if len(_seen) >= KEEP:
            _seen.pop(next(iter(_seen)))
        _seen[term] = out
    return out


def lookup(terms: list[str], urlopen=urllib.request.urlopen) -> str:
    """名前（1つか2つ）の資料。読めなければ空"""
    parts, titles = [], []
    for term in terms[:2]:
        try:
            found = _one(term, urlopen)
        except Exception as e:  # noqa: BLE001 つながらなくても会話は止めない
            print(f"（ウィキペディアを読めませんでした：{type(e).__name__} {getattr(e, 'code', '')}）")
            return ""  # 片方だけの資料で比べると、もう片方を作ってしまう
        if not found:
            return ""
        titles += [t for t, _ in found]
        parts += [f"■ {t}\n{b}" for t, b in found]
    if titles:
        print(f"（ウィキペディアを読みました：{'、'.join(titles)}）")
    return "\n\n".join(parts)
