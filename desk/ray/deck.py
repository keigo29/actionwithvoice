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
# 場面の指示の JSON のうち、パネルの中身ではなく場面のもの（同じパネルかを見分けるときは外す）。deepen は前の台本に残っているもので、使わない
SCENE_KEYS = ("subtitle", "focus", "highlight", "current", "deepen", "deepen_candidates", "panel")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def _text(v) -> str | None:
    s = str(v).strip() if isinstance(v, (str, int, float)) and not isinstance(v, bool) else ""
    return s or None


def web_url(v) -> str | None:
    """http(s) のアドレスだけ通す（javascript: などを画面のリンクにしない）"""
    s = _text(v) or ""
    return s if re.match(r"https?://[^\s/]+", s, re.I) else None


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
                    "subtitle": subtitle(sc), "panel": panel, "focus": focus, "highlight": mark})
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
        extra = {"subtitle": r.get("subtitle"), "panel": p["id"], "focus": r.get("focus")}
        sc = Scene(speech=r["speech"], kind=kind, params={**data, **body, **{k: v for k, v in extra.items() if v}})
        if view:  # 中身はもう集めてある（Cmd から集め直さない）
            sc.visual = {"kind": kind, "data": {**data, **body}}
        out.append(sc)
    return out


# 「通常の対話に戻る」：並べたパネルを片づける
BACK_RE = re.compile(r"^(?:通常の?(?:対話|会話)|ふつうの?(?:対話|会話)|普通の?(?:対話|会話)|対話|会話)に?(?:戻る|戻って|戻して|もどる|もどって)(?:ください)?[。！!\s]*$")
