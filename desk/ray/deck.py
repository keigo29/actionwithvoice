"""場面データ（プレゼンの台本）：返事の場面の列を、決まった形の JSON にする（2026-12-30）

- 台本は「何を話して、どのパネルを見せるか」だけを持つ。「まだ／説明中／済み」は台本に入れず、
  再生する側（app.py の play）が持つ（statuses で作る）
- パネルの中身は、これまでの画面の種類（visuals.py の calendar・kakei など）をそのまま使う。
  その種類は panel.data.view に入れ、panel.type は下の7つのどれかにする
- 光らせる所だけが違う場面は、同じパネル（同じ panel.id）にまとめる
- from_json で、手で書いた・ほかで作った台本も再生できる（python -m ray --present 台本.json）
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

from . import shots
from .scenes import Scene

PANEL_TYPES = ("text", "image", "link", "chart", "table", "timeline", "comparison")
# これまでの画面の種類 → panel.type
TYPE_OF = {"text": "text", "note": "text", "calc": "text", "diff": "text", "image": "image", "diagram": "image",
           "link": "link", "web": "link", "sources": "link",
           "chart": "chart", "body": "chart", "kakei": "chart", "workout": "chart", "weather": "chart", "habits": "chart",
           "table": "table", "todos": "table", "timeline": "timeline", "steps": "timeline", "calendar": "timeline",
           "comparison": "comparison"}
# 深掘りの候補を書いてこなかったときの、種類ごとの候補
DEEPEN = {"text": ["理由を詳しく", "具体例を見せる"], "image": ["仕組みを詳しく", "具体例を見せる"],
          "link": ["要点を詳しく", "ほかの出典も調べる"], "chart": ["内訳を詳しく", "前と比べる"],
          "table": ["大事な所を詳しく", "おすすめを1つに絞る"], "timeline": ["次にやることを詳しく", "理由を詳しく"],
          "comparison": ["違いを詳しく", "おすすめを1つに絞る"]}
DEEPEN_MAX = 3
# 場面の指示の JSON のうち、パネルの中身ではなく場面のもの（同じパネルかを見分けるときは外す）
SCENE_KEYS = ("subtitle", "focus", "highlight", "current", "deepen", "deepen_candidates", "panel")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _text(v) -> str | None:
    s = str(v).strip() if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""
    return s or None


def web_url(v) -> str | None:
    """http(s) のアドレスだけ通す（javascript: などを画面のリンクにしない）"""
    s = _text(v) or ""
    return s if re.match(r"https?://[^\s/]+", s, re.I) else None


def candidates(v, ptype: str) -> list[str]:
    got = [x for x in (_text(x) for x in (v if isinstance(v, list) else [])) if x]
    return [x[:40] for x in got[:DEEPEN_MAX]] or list(DEEPEN[ptype])


def local_image(path: str, root: Path, out: Path | None = None) -> str | None:
    """Cmd の中の画像を、画面から見える場所（/shot/）に写す。Cmd の外・画像でないもの・無いものは None"""
    try:
        root = Path(root).expanduser().resolve()
        p = (root / Path(path).expanduser()).resolve()
        if not p.is_relative_to(root) or p.suffix.lower() not in IMAGE_EXT or not p.is_file():
            return None
        out = out or shots.SHOT_DIR
        out.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha1(f"{p}{p.stat().st_mtime_ns}".encode()).hexdigest()[:16] + p.suffix.lower()
        if not (out / name).exists():
            shutil.copyfile(p, out / name)
        return f"/shot/{name}"
    except (OSError, ValueError):
        return None


def _panel(sc: Scene, pid: str) -> tuple[dict, object]:
    """(panel, highlight)。highlight は台本の場面のほうに置くので、data からは抜く"""
    v = sc.visual or {"kind": sc.kind, "data": dict(sc.params)}
    kind, data = v["kind"], dict(v.get("data") or {})
    ptype = TYPE_OF.get(kind, "text")
    title = _text(data.pop("title", None)) or _text(sc.params.get("title"))
    for k in SCENE_KEYS:
        if k not in ("highlight", "current"):
            data.pop(k, None)
    mark = data.pop("highlight", None) or None
    cur = data.pop("current", None)
    if kind == "steps":
        mark = cur if isinstance(cur, int) else 0
    body = _text(data.pop("body", None)) or _text(data.pop("text", None) if kind == "text" else None)
    image = link = None
    if kind == "web":
        body, link, image = _text(data.pop("quote", None)) or body, web_url(data.pop("url", None)), data.pop("shot", None)
    elif kind == "image":
        image, link = data.pop("image", None), web_url(data.pop("link", None))
    if kind not in PANEL_TYPES:
        data["view"] = kind
    return {"id": pid, "type": ptype, "title": title, "body": body, "image": image, "link": link, "data": data or None}, mark


def _key(sc: Scene) -> str:
    named = _text(sc.params.get("panel"))
    if named:
        return "id:" + named
    return json.dumps([sc.kind, {k: v for k, v in sc.params.items() if k not in SCENE_KEYS}], ensure_ascii=False, sort_keys=True)


def build(deck: list[Scene]) -> list[dict]:
    """場面の列 → 台本。絵の無い場面（話すだけ）は panel が null で、寄せる先は直前のパネルのまま"""
    ids: dict[str, str] = {}
    names = {n for n in (_text(sc.params.get("panel")) for sc in deck) if n}
    out: list[dict] = []
    focus = None
    for i, sc in enumerate(deck, 1):
        panel = mark = None
        if sc.kind or sc.visual:
            k = _key(sc)
            if k not in ids:
                pid = _text(sc.params.get("panel"))
                n = len(ids) + 1
                while not pid or (pid in ids.values()):
                    pid = f"panel-{n}" if f"panel-{n}" not in names else None
                    n += 1
                ids[k] = pid
            panel, mark = _panel(sc, ids[k])
            want = _text(sc.params.get("focus"))
            focus = want if want in ids.values() else panel["id"]
        title = (panel or {}).get("title")
        out.append({"id": f"scene-{i}", "index": i, "total": len(deck), "title": title, "speech": sc.speech,
                    "subtitle": subtitle(sc), "panel": panel, "focus": focus, "highlight": mark,
                    "deepen_candidates": candidates(sc.params.get("deepen_candidates") or sc.params.get("deepen"),
                                                    panel["type"]) if panel else []})
    return out


def side(row: dict, no: int = 1) -> str:
    """パネルが出る側（left・right。中央と下は空）。画面（index.html の panelRole）と同じ決まり。効果音の向きに使う"""
    p = row["panel"] or {}
    title, kind = p.get("title") or "", p.get("type")
    if re.search(r"人物|プロフィール|略歴|補足|参考|メモ|注意|豆知識", title) or kind == "link":
        return "right"
    if kind == "text":
        return "left" if no == 1 or re.search(r"結論|要点|答え|まとめ", title) else "right"
    return ""


def subtitle(sc: Scene) -> str:
    return _text(sc.params.get("subtitle")) or sc.speech


def panels(script: list[dict]) -> list[dict]:
    """台本に出てくるパネルを、出る順に1つずつ（中身は、いちばん後の場面のもの）"""
    got = {s["panel"]["id"]: s["panel"] for s in script if s["panel"]}
    return list(got.values())


def statuses(n: int, pos: int, seen: int, speaking: bool) -> list[str]:
    """再生の状態。todo（まだ）／now（説明中）／done（済み）。台本には入れない"""
    return ["now" if speaking and i == pos else "done" if i <= seen else "todo" for i in range(n)]


def from_json(raw) -> list[Scene]:
    """台本の JSON（場面のリスト、または {"scenes": [...]}）→ 場面の列。形が違えば ValueError（どこが違うかを日本語で）
    id・index・total は並び順から付け直す（書きまちがいで再生が崩れないように）"""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ValueError(f"JSON として読めません（{e}）") from None
    rows = raw.get("scenes") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not rows:
        raise ValueError("場面のリストがありません")
    out, known = [], set()
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict) or not isinstance(r.get("speech"), str):
            raise ValueError(f"{i}番目の場面に speech（話す文）がありません")
        p = r.get("panel")
        if p is None:
            out.append(Scene(speech=r["speech"], params={"subtitle": r.get("subtitle")}))
            continue
        if not isinstance(p, dict) or p.get("type") not in PANEL_TYPES or not _text(p.get("id")):
            raise ValueError(f"{i}番目の場面の panel に、id と type（{'・'.join(PANEL_TYPES)}）が要ります")
        data = p.get("data")
        if data is not None and not isinstance(data, dict):
            raise ValueError(f"{i}番目の場面の panel.data は、{{…}} の形か null にしてください")
        known.add(p["id"])
        if r.get("focus") is not None and r["focus"] not in known:
            raise ValueError(f"{i}番目の場面の focus「{r['focus']}」のパネルが、まだ出ていません")
        data, mark = dict(data or {}), r.get("highlight")
        view = data.pop("view", None)
        if view is not None and view not in TYPE_OF:
            raise ValueError(f"{i}番目の場面の panel.data.view「{view}」は、知らない種類です")
        kind = view or ("web" if p["type"] == "link" else p["type"])
        body = {"title": p.get("title") or r.get("title") or ""}
        if kind == "web":
            body.update(url=web_url(p.get("link")) or "", quote=p.get("body") or "")
        else:
            body.update({k: p[k] for k in ("body", "image", "link") if p.get(k)})
        if mark is not None:
            body["current" if kind == "steps" else "highlight"] = mark
        extra = {"subtitle": r.get("subtitle"), "panel": p["id"], "focus": r.get("focus"),
                 "deepen_candidates": r.get("deepen_candidates")}
        sc = Scene(speech=r["speech"], kind=kind, params={**data, **body, **{k: v for k, v in extra.items() if v}})
        if view:  # 中身はもう集めてある（Cmd から集め直さない）
            sc.visual = {"kind": kind, "data": {**data, **body}}
        out.append(sc)
    return out


# ---------------------------------------------------------------- 深掘り

_MORE = r"(?:もっと|もう少し|もうちょっと)?(?:詳しく|くわしく|深掘り|ふかぼり|掘り下げ)(?:して|する|て)?(?:教えて|説明して|聞かせて|お願い|知りたい)?(?:ください|くれる|します|です)?[。！!？?\s]*$"
HERE_RE = re.compile(r"^(?:レイ[、。,\s]*)?(?:そこ|ここ|それ|これ|そのパネル|このパネル|今の(?:ところ|所|話)?|さっきの(?:ところ|所)?)(?:を|は|について|のこと)?[、\s]*" + _MORE)
BARE_RE = re.compile(r"^" + _MORE)
NUM_RE = re.compile(r"^(\d{1,2}|[一二三四五六七八九十])(?:番目?|つ目|枚目|個目)?(?:のパネル)?(?:を|の|について|は)?[、\s]*(?:" + _MORE + r")?$")
QUOTED_RE = re.compile(r"^「(.+?)」[：:の、\s]*(.+?)[。！!\s]*$")
BACK_RE = re.compile(r"^(?:通常の?(?:対話|会話)|ふつうの?(?:対話|会話)|普通の?(?:対話|会話)|対話|会話)に?(?:戻る|戻って|戻して|もどる|もどって)(?:ください)?[。！!\s]*$")
DONE_RE = re.compile(r"^(?:いい(?:です|よ)?|大丈夫(?:です)?|もういい(?:です|よ)?|終わり(?:で|です)?|おわり|十分(?:です)?|なし|ない(?:です)?|結構(?:です)?)[。！!\s]*$")
_NO_HEAD_RE = re.compile(r"^(?:いいえ|いえいえ|いえ|いや|ううん)[、。,\s]*")


def after_no(text: str) -> str:
    """「いいえ、〇〇して」の〇〇して（深掘りは断って、別の頼みを続けて言った）。断っただけなら空
    （2026-12-31：「いいえプロジェクト減量を消しこのプランを入れて」が、断りとだけ取られて頼みが消えた）"""
    m = _NO_HEAD_RE.match(text.strip())
    rest = text.strip()[m.end():] if m else ""
    return rest if len(rest) >= 6 and not DONE_RE.match(rest) and not re.match(r"(?:もう)?(?:いらない|要らない|しなくて|やめ|大丈夫|結構|いい)", rest) else ""


_KANJI = {c: i for i, c in enumerate("一二三四五六七八九十", 1)}


def deepen(script: list[dict], target: str | None, text: str, asked: bool = False) -> tuple[str, dict] | None:
    """深掘りの頼みなら（頼む文, そのパネル）。違えば None（ふつうの質問として扱う）
    target：いま（または最後に）説明したパネル。asked：「深掘りしますか？」と聞いた直後（番号や「はい」だけでも受ける）"""
    ps = panels(script)
    if not ps:
        return None
    by_id = {p["id"]: p for p in ps}
    here = by_id.get(target) or ps[-1]
    offers = {}
    for s in script:
        for c in s["deepen_candidates"]:
            offers.setdefault(s["panel"]["id"], []).append(c)
    t = text.strip()
    end = t.rstrip("。！!？? ")
    if m := QUOTED_RE.match(t):  # 画面のボタン：「題」の理由を詳しく
        p = next((p for p in ps if p["title"] == m[1]), None)
        return (ask_text(p, m[2]), p) if p else None
    if HERE_RE.match(t) or (asked and BARE_RE.match(t)):
        return ask_text(here, ""), here
    m = NUM_RE.match(t)
    if m and (asked or BARE_RE.search(t[m.end(1):]) or re.search(_MORE, t)):
        n = _KANJI.get(m[1]) or int(m[1])
        return (ask_text(ps[n - 1], ""), ps[n - 1]) if 1 <= n <= len(ps) else None
    for p in [here, *ps]:  # 候補の言葉そのもの
        if end in offers.get(p["id"], []):
            return ask_text(p, end), p
    for p in ps:  # 「結論を詳しく」。題だけは、聞いた直後だけ
        if p["title"] and t.startswith(p["title"]):
            rest = re.sub(r"^(?:を|の|について|は)[、\s]*", "", t[len(p["title"]):])
            if BARE_RE.match(rest) or rest.rstrip("。！!？? ") in offers.get(p["id"], []) or (asked and not rest.strip("。！!？? ")):
                return ask_text(p, "" if BARE_RE.match(rest) else rest.rstrip("。！!？? ")), p
    return None


def ask_text(panel: dict, want: str) -> str:
    """頭に渡す文。パネルの中身は書かない（前のやり取りは、これまでの決まりのまま頭が持っている）"""
    want = want.strip("。 ") or "詳しく"
    if not re.search(r"(?:教えて|見せて|見せる|調べ|絞[るっ]|比べ|説明)", want):
        want += "教えて"
    want = re.sub(r"見せる$", "見せて", re.sub(r"絞る$", "絞って", re.sub(r"比べる$", "比べて", re.sub(r"調べる$", "調べて", want))))
    return f"さっきの説明の「{(panel['title'] or panel['body'] or '最後の所')[:40]}」について、{want}"
