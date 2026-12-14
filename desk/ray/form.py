"""筋トレのフォームチェック（家でカメラの前で数回やる・あとで動画を見せる）

Cmd の Notes/音声連携.md「フォームチェック（2026-12-14 決定）」。
- 体の骨組み（肩・ひじ・腰・ひざ・足首など）は、画面（ブラウザ）の MediaPipe Pose Landmarker が見つける。映像は外に送らない
- 画面は、点の動き（1秒に約10回）だけを Ray に送る。ここで回数を数え、決まった目安と比べて、結論と直す所を決める（AI は使わない）
- 結果の文字は Cmd のその日のフォルダの「フォームチェック.md」に残し、数字は Mac の中（~/.ray/form-history.jsonl）に残して前回と比べる
- 筋トレ.md は筋トレメモから作り直すノートなので、そこには書かない
- カメラモード（Gemini Live）では form_check の道具で始め、結果の文字を Gemini に渡して話してもらう
"""

from __future__ import annotations

import json
import math
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

JST = timezone(timedelta(hours=9))

# 画面が送る点の順番（MediaPipe Pose の 33 点のうち、使う 17 点）。left_* は「本人から見て左」
POINTS = ["nose", "l_sh", "r_sh", "l_el", "r_el", "l_wr", "r_wr", "l_hip", "r_hip",
          "l_kn", "r_kn", "l_an", "r_an", "l_heel", "r_heel", "l_toe", "r_toe"]
IDX = {n: i for i, n in enumerate(POINTS)}
MAX_FRAMES = 1500
SEEN = 0.5  # これより見えにくい点は使わない

# 種目：名前・言い方・回数を数えるときの最小の動き（角度か、腕の高さ）
EXERCISES = {
    "squat": {"name": "スクワット", "words": ["スクワット", "squat", "しゃがむ"], "min_range": 30, "view": "横か正面"},
    "bulgarian": {"name": "ブルガリアンスクワット", "words": ["ブルガリアン", "スプリットスクワット", "bulgarian", "split"], "min_range": 30, "view": "横か正面"},
    "rdl": {"name": "ルーマニアンデッドリフト", "words": ["ルーマニアン", "デッドリフト", "rdl", "romanian", "deadlift"], "min_range": 25, "view": "横"},
    "pushup": {"name": "腕立て伏せ", "words": ["腕立て", "プッシュアップ", "push"], "min_range": 30, "view": "横"},
    "lateral": {"name": "サイドレイズ", "words": ["サイドレイズ", "ラテラルレイズ", "lateral", "side raise"], "min_range": 0.4, "view": "正面"},
    "curl": {"name": "ダンベルカール", "words": ["カール", "curl"], "min_range": 45, "view": "横"},
}
NAMES = "・".join(e["name"] for e in EXERCISES.values())
VIEW_JA = {"front": "正面から", "side": "横から", "diag": "ななめから", "lying": "横から（寝た姿勢）", "": "向き不明"}

FORM_PROMPT = f"""
筋トレのフォームを見てほしいと言われたら（「フォーム見て」「スクワット見て」など）、form_check を呼ぶ。見られる種目は {NAMES}。
- 画面が撮り方を声で案内し、持ち主が3〜5回動いて止まるまで、Mac の中で骨組みを測る。その間は黙って待つ（数えなくてよい）。
- 終わると「（フォームチェックの結果：…）」が届く。結論と、直す所を1つか2つだけ、短く言う。前回との違いが書いてあれば、一言そえる。
- 結果は骨組みの点を決まった目安と比べたもの。映像で見えたことと食いちがうときは、結果を先に言い、気づいたことを一言そえてよい。
- 背中の丸まりは骨組みでは測れない。デッドリフト系は、映像で見えたら一言そえる。
- 一覧にない種目（ベンチプレスなど）は form_check を呼ばずに、映像を見て気づいたことだけ言う。"""

FORM_TOOLS = [
    {"name": "form_check",
     "description": "筋トレのフォームを測る。画面が Mac の中で骨組みを見て（映像は送らない）回数を数え、決まった目安と比べる。"
                    "持ち主が動き終わると、結果の文字が届く。持ち主が「フォーム見て」と言ったときに使う",
     "parameters": {"type": "OBJECT", "properties": {
         "exercise": {"type": "STRING", "description": f"種目（{NAMES}）。分からなければ空（動きから決める）"}},
         "required": []}},
]


# ---------------------------------------------------------------- 点と角度

def _p(f: dict, name: str, world: bool = False):
    """点（見えにくければ None）。画面の点は (x, y)、world は (x, y, z) メートル"""
    i = IDX[name]
    try:
        img = f["i"][i]
        if len(img) > 2 and img[2] is not None and float(img[2]) < SEEN:
            return None
        if world:
            w = f["w"][i]
            return (float(w[0]), float(w[1]), float(w[2]))
        return (float(img[0]) * f.get("_ar", 1.0), float(img[1]))  # 横は縦横比をかけて、正方形の目盛りにする
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _angle(a, b, c) -> float | None:
    """b の角度（度）。点は2次元でも3次元でもよい"""
    if a is None or b is None or c is None:
        return None
    u = [x - y for x, y in zip(a, b)]
    v = [x - y for x, y in zip(c, b)]
    nu, nv = math.sqrt(sum(x * x for x in u)), math.sqrt(sum(x * x for x in v))
    if nu < 1e-6 or nv < 1e-6:
        return None
    cos = max(-1.0, min(1.0, sum(x * y for x, y in zip(u, v)) / (nu * nv)))
    return math.degrees(math.acos(cos))


def _mid(a, b):
    if a is None or b is None:
        return a or b
    return tuple((x + y) / 2 for x, y in zip(a, b))


def _dist(a, b) -> float:
    return math.dist(a, b) if a is not None and b is not None else 0.0


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def joint(f: dict, side: str, a: str, b: str, c: str) -> float | None:
    """関節の本当の角度（world の3次元の点で測るので、撮る向きに左右されにくい）"""
    return _angle(_p(f, f"{side}_{a}", True), _p(f, f"{side}_{b}", True), _p(f, f"{side}_{c}", True))


def knee(f, side):
    return joint(f, side, "hip", "kn", "an")


def hip(f, side):
    return joint(f, side, "sh", "hip", "kn")


def elbow(f, side):
    return joint(f, side, "sh", "el", "wr")


def torso_lean(f: dict) -> float | None:
    """上体の傾き（度。まっすぐ立つと 0、床と平行で 90）。画面の点で測る"""
    sh = _mid(_p(f, "l_sh"), _p(f, "r_sh"))
    hp = _mid(_p(f, "l_hip"), _p(f, "r_hip"))
    if sh is None or hp is None:
        return None
    dx, dy = sh[0] - hp[0], sh[1] - hp[1]
    if abs(dx) + abs(dy) < 1e-6:
        return None
    return math.degrees(math.atan2(abs(dx), -dy)) if dy < 0 else 90 + math.degrees(math.atan2(dy, abs(dx) + 1e-9))


def torso_lean_3d(f: dict) -> float | None:
    """上体の傾き（world の3次元の点。正面から撮っても、前後のゆれが分かる）"""
    sh = _mid(_p(f, "l_sh", True), _p(f, "r_sh", True))
    hp = _mid(_p(f, "l_hip", True), _p(f, "r_hip", True))
    if sh is None or hp is None:
        return None
    return _angle((hp[0], hp[1] - 1, hp[2]), hp, sh)  # 真上からの開き（world も y は下がプラス）


def arm_height(f: dict, side: str) -> float | None:
    """手首の高さ（肩と同じで 0、腕を下ろすと約 -1、上に上げるとプラス）"""
    sh, el, wr = _p(f, f"{side}_sh"), _p(f, f"{side}_el"), _p(f, f"{side}_wr")
    n = _dist(sh, el) + _dist(el, wr)
    if sh is None or wr is None or n < 1e-6:
        return None
    return (sh[1] - wr[1]) / n


# ---------------------------------------------------------------- 撮った向き

def view_of(frames: list) -> str:
    """front（正面）・side（横）・diag（ななめ）・lying（寝た姿勢。腕立て伏せ）"""
    leans, ratios = [], []
    for f in frames[:: max(1, len(frames) // 60)]:
        lean = torso_lean(f)
        if lean is not None:
            leans.append(lean)
        ls, rs = _p(f, "l_sh"), _p(f, "r_sh")
        body = _dist(_mid(ls, rs), _mid(_p(f, "l_hip"), _p(f, "r_hip")))
        if ls is not None and rs is not None and body > 1e-6:
            sh = _dist(ls, rs)
            ratios.append(sh / body)
    if leans and statistics.median(leans) > 60:
        return "lying"
    if not ratios:
        return ""
    r = statistics.median(ratios)
    return "front" if r > 0.5 else "side" if r < 0.28 else "diag"


# ---------------------------------------------------------------- 回数を数える

def signal(ex: str, f: dict, side: str = "") -> float | None:
    """回数を数える値。どの種目も「上（始め）で大きく、いちばん下（きつい所）で小さい」向きにそろえる"""
    sides = [side] if side else ["l", "r"]
    if ex in ("squat", "bulgarian"):
        return _mean(knee(f, s) for s in sides)
    if ex == "rdl":
        return _mean(hip(f, s) for s in sides)
    if ex in ("pushup", "curl"):
        return _mean(elbow(f, s) for s in sides)
    if ex == "lateral":
        h = _mean(arm_height(f, s) for s in sides)
        return None if h is None else -h  # 腕を上げるほど小さく
    return None


def _smooth(vals: list[float], k: int = 3) -> list[float]:
    out = []
    for i in range(len(vals)):
        w = vals[max(0, i - k // 2): i + k // 2 + 1]
        out.append(sum(w) / len(w))
    return out


def _pct(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[min(len(s) - 1, max(0, int(round(q * (len(s) - 1)))))]


def reps_of(ts: list[float], vals: list[float], min_range: float) -> list[dict]:
    """上 → 下 → 上 を1回と数える。返すのは各回の始め・いちばん下・終わりの番号"""
    if len(vals) < 5:
        return []
    v = _smooth(vals)
    lo_v, hi_v = _pct(v, 0.05), _pct(v, 0.95)
    rng = hi_v - lo_v
    if rng < min_range:
        return []
    hi, lo = hi_v - 0.35 * rng, lo_v + 0.35 * rng
    reps, state, top, bottom = [], "", 0, 0
    for i, x in enumerate(v):
        if state == "":
            if x > hi:
                state, top = "top", i
        elif state == "top":
            if x > hi:
                top = i
            elif x < lo:
                state, bottom = "down", i
        else:  # down
            if x < v[bottom]:
                bottom = i
            if x > hi:
                if 0.4 <= (ts[i] - ts[top]) / 1000 <= 20:
                    reps.append({"start": top, "bottom": bottom, "end": i})
                state, top = "top", i
    return reps


def guess(frames: list) -> str:
    """種目が分からないとき、動きから決める（決められなければ空）"""
    if not frames:
        return ""
    if view_of(frames) == "lying":
        return "pushup"

    def rng(fn):
        xs = [x for x in (fn(f) for f in frames) if x is not None]
        return (_pct(xs, 0.95) - _pct(xs, 0.05)) if len(xs) >= 5 else 0.0

    kl, kr = rng(lambda f: knee(f, "l")), rng(lambda f: knee(f, "r"))
    if max(kl, kr) >= 40:
        return "bulgarian" if abs(kl - kr) > 25 else "squat"
    if rng(lambda f: _mean(hip(f, s) for s in "lr")) >= 35:
        return "rdl"
    straight = [x for x in (_mean(elbow(f, s) for s in "lr") for f in frames) if x is not None]
    if rng(lambda f: _mean(arm_height(f, s) for s in "lr")) >= 0.5 and straight and statistics.median(straight) > 120:
        return "lateral"
    if rng(lambda f: _mean(elbow(f, s) for s in "lr")) >= 50:
        return "curl"
    return ""


def match_exercise(text: str) -> str:
    """「スクワット」「ブルガリアン」などの言い方から種目の名前（分からなければ空）"""
    t = str(text or "").lower()
    if not t:
        return ""
    if t in EXERCISES:
        return t
    for key in ("bulgarian", "rdl", "squat", "pushup", "lateral", "curl"):  # 「ブルガリアンスクワット」をスクワットにしない
        if any(w.lower() in t for w in EXERCISES[key]["words"]):
            return key
    return ""


# ---------------------------------------------------------------- 見る所

def _item(part: str, bad: int, of: int, note_bad: str, note_ok: str = "", value: str = "") -> dict:
    """bad 回が4割以上なら直す所にする"""
    flagged = bad > 0 and bad * 5 >= of * 2
    return {"part": part, "ok": not flagged, "bad": bad, "of": of,
            "note": note_bad if flagged else note_ok, **({"value": value} if value else {})}


def _unseen(part: str, how: str) -> dict:
    return {"part": part, "ok": None, "note": how}


def _tempo(frames, reps, part="下ろす速さ", down=True, limit=0.5) -> dict | None:
    """下ろす（または戻す）のにかかった秒数。速すぎる回を数える"""
    secs = []
    for r in reps:
        a, b = (r["start"], r["bottom"]) if down else (r["bottom"], r["end"])
        secs.append((frames[b]["t"] - frames[a]["t"]) / 1000)
    if not secs:
        return None
    bad = sum(1 for s in secs if s < limit)
    avg = sum(secs) / len(secs)
    return _item(part, bad, len(secs), f"速すぎます（平均 {avg:.1f}秒）。1〜2秒かけてゆっくり", f"平均 {avg:.1f}秒", f"{avg:.1f}秒")


def _depth_items(frames, reps, fn, part, limit, bad_note, unit="°") -> tuple[dict, list[float]]:
    lows = [fn(frames[r["bottom"]]) for r in reps]
    lows = [x for x in lows if x is not None]
    if not lows:
        return _unseen(part, "点が見えませんでした"), []
    bad = sum(1 for x in lows if x > limit)
    avg = sum(lows) / len(lows)
    return _item(part, bad, len(lows), bad_note.format(avg=avg), f"いちばん下で平均 {avg:.0f}{unit}", f"{avg:.0f}{unit}"), lows


def _same_depth(lows: list[float], part="深さのそろい", limit=12.0) -> dict | None:
    if len(lows) < 3:
        return None
    sd = statistics.pstdev(lows)
    return _item(part, 1 if sd > limit else 0, 1, f"回ごとの深さがばらばらです（ばらつき {sd:.0f}°）。同じ所まで下ろす", "そろっています", f"{sd:.0f}°")


def _side_ja(side: str) -> str:
    return "左" if side == "l" else "右"


def check_squat(frames, reps, view, side="") -> list[dict]:
    items = []
    k = (lambda f: knee(f, side)) if side else (lambda f: _mean(knee(f, s) for s in "lr"))
    depth, lows = _depth_items(frames, reps, k, "しゃがむ深さ", 100,
                               "浅いです（ひざの角度 平均 {avg:.0f}°）。太ももが床と平行くらいまで下ろす")
    items.append(depth)
    if view in ("front", "diag"):
        bad, which = 0, {"l": 0, "r": 0}
        for r in reps:
            f = frames[r["bottom"]]
            hips = _mid(_p(f, "l_hip"), _p(f, "r_hip"))
            hw = _dist(_p(f, "l_hip"), _p(f, "r_hip"))
            if hips is None or hw < 1e-6:
                continue
            hit = False
            for s in ([side] if side else ["l", "r"]):
                kn, an = _p(f, f"{s}_kn"), _p(f, f"{s}_an")
                if kn is None or an is None:
                    continue
                if (abs(an[0] - hips[0]) - abs(kn[0] - hips[0])) / hw > 0.25:  # ひざが足首より内側に入った
                    which[s] += 1
                    hit = True
            bad += hit
        who = "・".join(_side_ja(s) for s in "lr" if which[s] * 5 >= len(reps) * 2) or "ひざ"
        items.append(_item("ひざの向き", bad, len(reps), f"しゃがむと{who}ひざが内に入っています。つま先と同じ向きに開く", "つま先と同じ向きです"))
        shift_bad, lean_to = 0, {"l": 0, "r": 0}
        for r in reps:
            a, b = frames[r["start"]], frames[r["bottom"]]
            ha, hb = _mid(_p(a, "l_hip"), _p(a, "r_hip")), _mid(_p(b, "l_hip"), _p(b, "r_hip"))
            lh, rh = _p(a, "l_hip"), _p(a, "r_hip")
            hw = _dist(lh, rh)
            if ha is None or hb is None or hw < 1e-6:
                continue
            toward_left = (hb[0] - ha[0]) * (1 if lh[0] > rh[0] else -1) / hw
            if abs(toward_left) > 0.25:
                shift_bad += 1
                lean_to["l" if toward_left > 0 else "r"] += 1
        to = "左" if lean_to["l"] >= lean_to["r"] else "右"
        items.append(_item("左右のかたより", shift_bad, len(reps), f"しゃがむと体が{to}に寄っています。両足に同じだけ乗せる", "かたよりはありません"))
    else:
        items.append(_unseen("ひざの向き", "正面から撮ると見られます"))
    if view in ("side", "diag"):
        leans = [torso_lean(frames[r["bottom"]]) for r in reps]
        leans = [x for x in leans if x is not None]
        limit = 45 if side else 60
        if leans:
            bad = sum(1 for x in leans if x > limit)
            avg = sum(leans) / len(leans)
            items.append(_item("上体の傾き", bad, len(leans), f"上体が前に倒れすぎです（平均 {avg:.0f}°）。胸を張って起こす", f"平均 {avg:.0f}°", f"{avg:.0f}°"))
        heel_bad = 0
        for r in reps:
            a, b = frames[r["start"]], frames[r["bottom"]]
            nose, an = _p(a, "nose"), _mid(_p(a, "l_an"), _p(a, "r_an"))
            tall = (an[1] - nose[1]) if nose and an else 0
            ups = []
            for s in ([side] if side else ["l", "r"]):
                ha, hb = _p(a, f"{s}_heel"), _p(b, f"{s}_heel")
                if ha and hb and tall > 1e-6:
                    ups.append((ha[1] - hb[1]) / tall)
            if ups and max(ups) > 0.04:
                heel_bad += 1
        if not side:
            items.append(_item("かかと", heel_bad, len(reps), "かかとが浮いています。足の裏全体で踏む", "ついています"))
    else:
        items.append(_unseen("上体の傾き", "横から撮ると見られます"))
    t = _tempo(frames, reps)
    if t:
        items.append(t)
    s = _same_depth(lows)
    if s:
        items.append(s)
    return items


def check_bulgarian(frames, reps, view, side="") -> list[dict]:
    items = check_squat(frames, reps, view, side)
    if view in ("front", "diag"):
        xs = []
        for f in frames[reps[0]["start"]: reps[-1]["end"] + 1]:
            h, hw = _mid(_p(f, "l_hip"), _p(f, "r_hip")), _dist(_p(f, "l_hip"), _p(f, "r_hip"))
            if h is not None and hw > 1e-6:
                xs.append(h[0] / hw)
        if len(xs) >= 5:
            sd = statistics.pstdev(xs)
            items.append(_item("ふらつき", 1 if sd > 0.3 else 0, 1, "左右にふらついています。前の足の真ん中に重さを乗せる", "安定しています"))
    return [i for i in items if i["part"] != "左右のかたより"]


def check_rdl(frames, reps, view, side="") -> list[dict]:
    hp = lambda f: _mean(hip(f, s) for s in "lr")  # noqa: E731
    items = []
    depth, lows = _depth_items(frames, reps, hp, "倒す深さ", 120,
                               "浅いです（腰の角度 平均 {avg:.0f}°）。お尻を後ろに引いて、上体を床に近づける")
    items.append(depth)
    knees = [_mean(knee(frames[r["bottom"]], s) for s in "lr") for r in reps]
    knees = [x for x in knees if x is not None]
    if knees:
        bent = sum(1 for x in knees if x < 130)
        avg = sum(knees) / len(knees)
        items.append(_item("ひざの曲げ", bent, len(knees), f"ひざを曲げすぎです（平均 {avg:.0f}°）。スクワットにならないよう、ひざは軽くゆるめるだけ",
                           f"平均 {avg:.0f}°", f"{avg:.0f}°"))
    tops = [hp(frames[r["start"]]) for r in reps]
    tops = [x for x in tops if x is not None]
    if tops:
        bad = sum(1 for x in tops if x < 160)
        items.append(_item("上で伸ばし切る", bad, len(tops), "上で腰を伸ばし切っていません。お尻を締めて立つ", "伸びています"))
    items.append(_unseen("背中の丸まり", "骨組みに背骨の点がないので測れません。横から撮った動画を自分の目で確かめる"))
    t = _tempo(frames, reps)
    if t:
        items.append(t)
    s = _same_depth(lows)
    if s:
        items.append(s)
    return items


def check_pushup(frames, reps, view, side="") -> list[dict]:
    el = lambda f: _mean(elbow(f, s) for s in "lr")  # noqa: E731
    items = []
    depth, lows = _depth_items(frames, reps, el, "下ろす深さ", 95, "浅いです（ひじの角度 平均 {avg:.0f}°）。胸が床に近づくまで下ろす")
    items.append(depth)
    tops = [el(frames[r["start"]]) for r in reps]
    tops = [x for x in tops if x is not None]
    if tops:
        bad = sum(1 for x in tops if x < 150)
        items.append(_item("上で伸ばす", bad, len(tops), "上でひじを伸ばし切っていません", "伸びています"))
    if view in ("lying", "side", "diag"):
        sag = pike = n = 0
        for r in reps:
            f = frames[r["bottom"]]
            sh, hp, an = _mid(_p(f, "l_sh"), _p(f, "r_sh")), _mid(_p(f, "l_hip"), _p(f, "r_hip")), _mid(_p(f, "l_an"), _p(f, "r_an"))
            if sh is None or hp is None or an is None or abs(an[0] - sh[0]) < 1e-6:
                continue
            line_y = sh[1] + (an[1] - sh[1]) * (hp[0] - sh[0]) / (an[0] - sh[0])
            dev = (hp[1] - line_y) / _dist(sh, an)
            n += 1
            sag += dev > 0.06
            pike += dev < -0.08
        if n:
            if sag >= pike:
                items.append(_item("体のまっすぐ", sag, n, "腰が落ちています。お腹に力を入れて、肩から足首までまっすぐ", "まっすぐです"))
            else:
                items.append(_item("体のまっすぐ", pike, n, "お尻が上がっています。肩から足首までまっすぐ", "まっすぐです"))
    else:
        items.append(_unseen("体のまっすぐ", "横から撮ると見られます"))
    t = _tempo(frames, reps)
    if t:
        items.append(t)
    s = _same_depth(lows)
    if s:
        items.append(s)
    return items


def _swing(frames, reps, part="反動", limit=8.0) -> dict | None:
    bad, n = 0, 0
    for r in reps:
        leans = [torso_lean_3d(f) for f in frames[r["start"]: r["end"] + 1]]
        leans = [x for x in leans if x is not None]
        if len(leans) < 3:
            continue
        n += 1
        bad += (max(leans) - min(leans)) > limit
    if not n:
        return None
    return _item(part, bad, n, "体をゆらして反動を使っています。上体を止めて、腕だけで動かす", "使っていません")


def check_lateral(frames, reps, view, side="") -> list[dict]:
    items = []
    peaks = {"l": [], "r": []}
    for r in reps:
        seg = frames[r["start"]: r["end"] + 1]
        for s in "lr":
            hs = [x for x in (arm_height(f, s) for f in seg) if x is not None]
            if hs:
                peaks[s].append(max(hs))
    both = [_mean([a, b]) for a, b in zip(peaks["l"], peaks["r"])] or peaks["l"] or peaks["r"]
    if both:
        low = sum(1 for x in both if x < -0.25)
        high = sum(1 for x in both if x > 0.25)
        if high > low:
            items.append(_item("上げる高さ", high, len(both), "上げすぎです。肩の高さで止める", "肩の高さです"))
        else:
            items.append(_item("上げる高さ", low, len(both), "上がり切っていません。手首が肩の高さに来るまで上げる", "肩の高さです"))
    if view in ("front", "diag") and peaks["l"] and peaks["r"]:
        diffs = [a - b for a, b in zip(peaks["l"], peaks["r"])]
        bad = sum(1 for d in diffs if abs(d) > 0.2)
        lower = "左" if sum(diffs) < 0 else "右"
        items.append(_item("左右の高さ", bad, len(diffs), f"{lower}腕が低いです。左右を同じ高さに", "そろっています"))
        shrug = 0
        for r in reps:
            a, b = frames[r["start"]], frames[r["bottom"]]
            ta = _dist(_mid(_p(a, "l_sh"), _p(a, "r_sh")), _mid(_p(a, "l_hip"), _p(a, "r_hip")))
            na, nb = _p(a, "nose"), _p(b, "nose")
            sa, sb = _mid(_p(a, "l_sh"), _p(a, "r_sh")), _mid(_p(b, "l_sh"), _p(b, "r_sh"))
            if None in (na, nb, sa, sb) or ta < 1e-6:
                continue
            if ((sa[1] - na[1]) - (sb[1] - nb[1])) / ta > 0.06:  # 肩が首に近づいた
                shrug += 1
        items.append(_item("肩のすくみ", shrug, len(reps), "肩がすくんでいます。肩を下げたまま腕を上げる", "すくんでいません"))
    else:
        items.append(_unseen("左右の高さ", "正面から撮ると見られます"))
    s = _swing(frames, reps)
    if s:
        items.append(s)
    t = _tempo(frames, reps, part="下ろす速さ", down=False, limit=0.6)
    if t:
        items.append(t)
    return items


def check_curl(frames, reps, view, side="") -> list[dict]:
    el = lambda f: _mean(elbow(f, s) for s in "lr")  # noqa: E731
    items = []
    tops = [el(frames[r["bottom"]]) for r in reps]
    tops = [x for x in tops if x is not None]
    if tops:
        bad = sum(1 for x in tops if x > 65)
        items.append(_item("上げる所", bad, len(tops), "上まで上げ切っていません", "上がっています"))
    downs = [el(frames[r["start"]]) for r in reps]
    downs = [x for x in downs if x is not None]
    if downs:
        bad = sum(1 for x in downs if x < 145)
        items.append(_item("下ろす所", bad, len(downs), "下ろし切っていません。ひじが伸びるまで下ろす", "伸びています"))
    if view in ("side", "diag"):
        drift = 0
        for r in reps:
            f = frames[r["bottom"]]
            angs = []
            for s in "lr":
                sh, e = _p(f, f"{s}_sh"), _p(f, f"{s}_el")
                a = _angle((sh[0], sh[1] + 1), sh, e) if sh and e else None  # 真下からの開き
                if a is not None:
                    angs.append(a)
            if angs and max(angs) > 30:
                drift += 1
        items.append(_item("ひじの位置", drift, len(reps), "上げるとひじが前に出ています。ひじを体の横に止める", "止まっています"))
    else:
        items.append(_unseen("ひじの位置", "横から撮ると見られます"))
    s = _swing(frames, reps, limit=10)
    if s:
        items.append(s)
    t = _tempo(frames, reps, part="下ろす速さ", down=False, limit=0.6)
    if t:
        items.append(t)
    return items


CHECKS = {"squat": check_squat, "bulgarian": check_bulgarian, "rdl": check_rdl, "pushup": check_pushup,
          "lateral": check_lateral, "curl": check_curl}


# ---------------------------------------------------------------- まとめ

def clean(frames, aspect: float = 1.0) -> list[dict]:
    """画面から来た点を確かめて、時間の順に並べる（形がおかしい点は捨てる）"""
    out = []
    try:
        ar = float(aspect) if 0.2 < float(aspect) < 5 else 1.0
    except (TypeError, ValueError):
        ar = 1.0
    for f in (frames or [])[:MAX_FRAMES]:
        if not isinstance(f, dict):
            continue
        i, w = f.get("i"), f.get("w")
        if not (isinstance(i, list) and isinstance(w, list) and len(i) == len(POINTS) and len(w) == len(POINTS)):
            continue
        try:
            t = float(f.get("t"))
            if not all(isinstance(p, list) and len(p) >= 2 and all(isinstance(x, (int, float)) for x in p[:3]) for p in i + w):
                continue
        except (TypeError, ValueError):
            continue
        out.append({"t": t, "i": i, "w": w, "_ar": ar})
    out.sort(key=lambda f: f["t"])
    return out


def analyze(exercise: str, frames, aspect: float = 1.0) -> dict:
    """点の動きから回数を数え、見る所ごとに結果を出す"""
    fs = clean(frames, aspect)
    if len(fs) < 10:
        return {"ok": False, "error": "体の点がほとんど取れませんでした。全身が映るように、明るい所で撮ってください"}
    ex = match_exercise(exercise) or guess(fs)
    if not ex:
        return {"ok": False, "error": f"どの種目か分かりませんでした。種目を選ぶか、言ってください（{NAMES}）"}
    spec = EXERCISES[ex]
    view = view_of(fs)
    side = ""
    if ex in ("bulgarian", "curl"):  # 片足・片腕だけ動くとき：大きく動いた側で数える
        rng = {}
        for s in "lr":
            xs = [x for x in (signal(ex, f, s) for f in fs) if x is not None]
            rng[s] = (_pct(xs, .95) - _pct(xs, .05)) if len(xs) >= 5 else 0
        if abs(rng["l"] - rng["r"]) > 25:
            side = max(rng, key=rng.get)
    pairs = [(f, signal(ex, f, side)) for f in fs]
    pairs = [(f, v) for f, v in pairs if v is not None]
    use = [f for f, _ in pairs]
    reps = reps_of([f["t"] for f in use], [v for _, v in pairs], spec["min_range"])
    base = {"ok": True, "exercise": ex, "name": spec["name"], "view": view, "view_ja": VIEW_JA.get(view, ""),
            "side": _side_ja(side) if side else "", "reps": len(reps)}
    if not reps:
        return {**base, "verdict": "unknown", "items": [], "summary": f"{spec['name']}の動きを数えられませんでした。{spec['view']}から、全身が映るように撮ってください",
                "rep_times": [], "worst": None}
    items = CHECKS[ex](use, reps, view, side)
    flagged = [i for i in items if i["ok"] is False]
    # いちばん崩れた回：見る所ごとに、その回が目安を外れたかを数え直すのは重いので、深さ（いちばん下の値）がいちばん浅い回にする
    bottoms = _bottom_values(use, reps, ex, side)
    worst_k = max(range(len(reps)), key=lambda k: bottoms[k])
    w = reps[worst_k]
    verdict = "fix" if flagged else "ok"
    summary = (f"{spec['name']} {len(reps)}回：大きな崩れはありません" if not flagged
               else f"{spec['name']} {len(reps)}回：{flagged[0]['part']}を直しましょう")
    return {**base, "verdict": verdict, "items": items, "summary": summary,
            "rep_times": [[round(use[r["start"]]["t"]), round(use[r["bottom"]]["t"]), round(use[r["end"]]["t"])] for r in reps],
            "worst": {"index": worst_k + 1, "start": round(use[w["start"]]["t"]), "bottom": round(use[w["bottom"]]["t"]), "end": round(use[w["end"]]["t"])}}


def _bottom_values(frames, reps, ex, side) -> list[float]:
    out = []
    for r in reps:
        v = signal(ex, frames[r["bottom"]], side)
        out.append(v if v is not None else float("-inf"))
    return out


def compare(prev: dict | None, now: dict) -> list[str]:
    """前回の同じ種目と比べた、ひとことずつ"""
    if not prev or prev.get("exercise") != now.get("exercise"):
        return []
    before = {i.get("part"): i.get("ok") for i in prev.get("items") or [] if isinstance(i, dict)}
    out = []
    for i in now.get("items") or []:
        b = before.get(i["part"])
        if b is False and i["ok"] is True:
            out.append(f"{i['part']}は前回より良くなりました")
        elif b is True and i["ok"] is False:
            out.append(f"{i['part']}は前回より崩れています")
        elif b is False and i["ok"] is False:
            out.append(f"{i['part']}は前回と同じ所が残っています")
    return out[:3]


def say_text(r: dict) -> str:
    """声で言う短い文（結論・直す所を2つまで・前回との違い1つ）"""
    if not r.get("ok"):
        return r.get("error", "")
    if r.get("verdict") == "unknown":
        return r.get("summary", "")
    bad = [i for i in r.get("items") or [] if i.get("ok") is False]
    parts = [r["summary"] + "。"] + [f"{i['part']}：{i['note']}。" for i in bad[:2]]
    if r.get("compare"):
        parts.append(r["compare"][0] + "。")
    return "".join(parts)


def gemini_text(r: dict) -> str:
    """カメラモードで Gemini に渡す文字（数字と結果だけ。映像は送らない）"""
    if not r.get("ok"):
        return f"（フォームチェックの結果：測れませんでした。{r.get('error', '')}。持ち主に伝えてください）"
    if r.get("verdict") == "unknown":
        return f"（フォームチェックの結果：{r.get('summary', '')}。持ち主に伝えてください）"
    rows = []
    for i in r.get("items") or []:
        mark = "OK" if i["ok"] else "直す" if i["ok"] is False else "見えない"
        rows.append(f"{i['part']}：{mark}" + (f"（{i['note']}）" if i.get("note") else ""))
    head = f"{r['name']}・{r['view_ja']}・{r['reps']}回・結論 {'大きな崩れなし' if r['verdict'] == 'ok' else '直す所あり' if r['verdict'] == 'fix' else '数えられない'}"
    cmp_ = f"。前回と比べて：{'、'.join(r['compare'])}" if r.get("compare") else ""
    return f"（フォームチェックの結果：{head}。{' ／ '.join(rows)}{cmp_}。結論と直す所を1つか2つ、短く伝えてください）"


# ---------------------------------------------------------------- 残す

def note_path(cmd_dir, now: datetime) -> Path:
    return Path(cmd_dir).expanduser() / now.strftime("%Y/%m/%d") / "フォームチェック.md"


def write_note(cmd_dir, r: dict, source: str, now: datetime | None = None) -> Path:
    """その日のフォルダの「フォームチェック.md」に、結果を1つ足す（無ければ作る）"""
    now = (now or datetime.now(JST)).astimezone(JST)
    p = note_path(cmd_dir, now)
    p.parent.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        p.write_text(f"---\ntags: [プライベート, 筋トレ]\n---\n# {now.strftime('%Y-%m-%d')} フォームチェック\n\n"
                     "Ray のフォームチェックの結果。骨組みの点を Mac の中で測り、決まった目安と比べたもの（映像は残していません）。\n",
                     encoding="utf-8")
    how = {"camera": "カメラ", "video": "動画"}.get(source, "カメラ")
    lines = [f"\n## {now.strftime('%H:%M')} {r['name']}（{how}・{r['view_ja']}・{r['reps']}回）\n"]
    verdict = {"ok": "大きな崩れなし", "fix": "直す所あり", "unknown": "数えられなかった"}.get(r.get("verdict"), "")
    lines.append(f"- 結論：{verdict}" + (f"（{r['side']}側で数えた）" if r.get("side") else ""))
    for i in r.get("items") or []:
        mark = "OK" if i["ok"] else "直す" if i["ok"] is False else "見えない"
        lines.append(f"- {i['part']}：{mark}" + (f"（{i['note']}）" if i.get("note") else ""))
    for c in r.get("compare") or []:
        lines.append(f"- 前回と比べて：{c}")
    with p.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return p


class History:
    """前回と比べるための数字（この Mac の中。Cmd には文字だけ）"""

    def __init__(self, path: str | Path = "~/.ray/form-history.jsonl", keep: int = 300):
        self.path = Path(path).expanduser()
        self.keep = keep

    def rows(self) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if isinstance(d, dict):
                out.append(d)
        return out

    def last(self, exercise: str) -> dict | None:
        for d in reversed(self.rows()):
            if d.get("exercise") == exercise:
                return d
        return None

    def add(self, r: dict, source: str, now: datetime | None = None) -> None:
        now = (now or datetime.now(JST)).astimezone(JST)
        row = {"at": now.strftime("%Y-%m-%d %H:%M"), "source": source, "exercise": r["exercise"], "view": r.get("view", ""),
               "reps": r.get("reps", 0), "verdict": r.get("verdict", ""),
               "items": [{"part": i["part"], "ok": i["ok"], **({"value": i["value"]} if i.get("value") else {})} for i in r.get("items") or []]}
        rows = (self.rows() + [row])[-self.keep:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".part")
        tmp.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in rows), encoding="utf-8")
        tmp.replace(self.path)


def check(cfg: dict, body: dict, history: History, save=None, now: datetime | None = None) -> dict:
    """画面から来た点で測り、前回と比べ、Cmd と Mac に残す。画面と Gemini に返す結果"""
    source = "video" if body.get("source") == "video" else "camera"
    r = analyze(str(body.get("exercise") or ""), body.get("frames"), body.get("aspect") or 1.0)
    if not r.get("ok"):
        r["say"] = say_text(r)
        r["gemini"] = gemini_text(r)
        return r
    if r["verdict"] != "unknown":
        prev = history.last(r["exercise"])
        r["compare"] = compare(prev, r)
        if prev:
            r["prev_at"] = prev.get("at", "")
        try:
            history.add(r, source, now)
        except OSError as e:
            print(f"フォームチェックの数字を残せませんでした：{e}")
    if body.get("keep", True) and r["verdict"] != "unknown":
        try:
            p = write_note(cfg["cmd_dir"], r, source, now)
            r["note"] = str(p)
            if save:
                save(p, f"Ray のフォームチェック {p.parent.name}")
        except OSError as e:
            print(f"フォームチェックの結果を Cmd に書けませんでした：{e}")
    r["say"] = say_text(r)
    r["gemini"] = gemini_text(r)
    print(f"（フォームチェック：{r['name']} {r['reps']}回・{r['view_ja']}・{r['verdict']}）")
    return r
