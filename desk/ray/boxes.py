"""カメラモード：Gemini の枠（point_at）が、Mac で見つけた同じ物の枠からどれだけずれるかを測る（2026-12-09）

Gemini の枠が数センチ下にずれて見える原因を調べるための記録。
画面が point_at を受けるたびに、Gemini の枠と、Mac の中（MediaPipe）で見つけた枠を並べて送ってくるので、
~/.ray/live-boxes.jsonl に1行ずつ残す（映像は入れない。位置の数字だけ）。

集計：python -m ray.boxes
- 同じ物の組（名前が同じ・いちばん近い枠。名前が合わなければ、いちばん重なる枠）ごとに、中心のずれを出す
- ずれが画面の上でも下でも同じなら「全体が同じだけずれている」、上の物ほど下に・下の物ほど上にずれるなら
  「真ん中に寄っている」（横長の映像を、Gemini が中で正方形に合わせている疑い）と分かる
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

LOG = Path("~/.ray/live-boxes.jsonl")
KEEP = 5000  # 残す行の数（古いものから消す）


def save(body: dict, path: Path = LOG) -> dict:
    """画面から届いた1回分を残す"""
    p = path.expanduser()
    keys = ("label", "cls", "gemini", "video", "sent", "mirror", "age_ms", "snapped", "source", "at_send", "now")
    row = {k: body.get(k) for k in keys}
    if not (isinstance(row["gemini"], list) and len(row["gemini"]) == 4):
        return {"ok": False, "error": "枠の形がちがいます"}
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    lines = p.read_text(encoding="utf-8").splitlines()
    if len(lines) > KEEP:
        p.write_text("\n".join(lines[-KEEP:]) + "\n", encoding="utf-8")
    return {"ok": True}


def _iou(a: list, b: list) -> float:
    y0, x0, y1, x1 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, y1 - y0) * max(0, x1 - x0)
    area = lambda r: max(0, r[2] - r[0]) * max(0, r[3] - r[1])
    u = area(a) + area(b) - inter
    return inter / u if u else 0.0


def _center(b: list) -> tuple[float, float]:
    return (b[0] + b[2]) / 2, (b[1] + b[3]) / 2  # (縦, 横)


def pair(row: dict, which: str = "at_send") -> dict | None:
    """Gemini の枠と組になる Mac の枠。名前が同じ物でいちばん近いもの、無ければいちばん重なるもの"""
    g = row.get("gemini") or []
    tracks = [t for t in (row.get(which) or []) if isinstance(t.get("box"), list) and len(t["box"]) == 4]
    if len(g) != 4 or not tracks:
        return None
    gy, gx = _center(g)
    same = [t for t in tracks if row.get("cls") and t.get("name") == row["cls"]]
    if same:
        t = min(same, key=lambda t: (_center(t["box"])[0] - gy) ** 2 + (_center(t["box"])[1] - gx) ** 2)
        how = "名前"
    else:
        t = max(tracks, key=lambda t: _iou(t["box"], g))
        if _iou(t["box"], g) < .1:
            return None
        how = "重なり"
    ty, tx = _center(t["box"])
    return {"how": how, "dy": gy - ty, "dx": gx - tx, "y": ty, "x": tx,
            "dh": (g[2] - g[0]) - (t["box"][2] - t["box"][0])}


SOURCES = {"live": "Gemini Live の枠", "live+hand": "Gemini Live の枠（手・指。画面では Mac の手に合わせた）",
           "locate": "取り直した枠（ふつうの Gemini に細かい写真で聞き直した）"}


def report_all(rows: list[dict]) -> str:
    """出どころ（Gemini Live の枠・取り直した枠）ごとに集計する"""
    if not rows:
        return report([])
    srcs = sorted({r.get("source") or "live" for r in rows}, key=lambda s: list(SOURCES).index(s) if s in SOURCES else 9)
    return "\n\n".join(f"■ {SOURCES.get(s, s)}\n" + report([r for r in rows if (r.get("source") or "live") == s]) for s in srcs)


def report(rows: list[dict]) -> str:
    """ずれの集計（0〜1000 の単位。1000 が映像の高さ・幅いっぱい）。
    取り直した枠は、聞き直した写真と同じとき（now）の Mac の枠と比べる"""
    ps = [p for p in (pair(r, "now" if r.get("source") == "locate" else "at_send") for r in rows) if p]
    same = sum(1 for a, b in zip(rows, rows[1:]) if a.get("gemini") == b.get("gemini"))
    note = f"\nGemini が直前と同じ枠をくり返した回数：{same}（多いなら、新しい映像を見ずに前の位置を答えている疑い）" if same else ""
    if not ps:
        return f"記録 {len(rows)} 件。Mac の枠と組にできたものがまだありません（カメラモードで「これ何？」と何回か聞いてください）" + note
    mean = lambda xs: sum(xs) / len(xs) if xs else 0.0
    out = [f"記録 {len(rows)} 件のうち、組にできたもの {len(ps)} 件（名前 {sum(p['how'] == '名前' for p in ps)}・重なり {sum(p['how'] == '重なり' for p in ps)}）",
           f"中心のずれの平均：縦 {mean([p['dy'] for p in ps]):+.0f}（＋は下）・横 {mean([p['dx'] for p in ps]):+.0f}（＋は右。送った映像の向き）",
           f"高さのちがいの平均：{mean([p['dh'] for p in ps]):+.0f}（＋は Gemini の枠が縦に大きい）",
           "画面の高さで分けた縦のずれ："]
    for lo, hi, name in ((0, 333, "上"), (333, 667, "まん中"), (667, 1001, "下")):
        part = [p["dy"] for p in ps if lo <= p["y"] < hi]
        out.append(f"  {name}の物：{mean(part):+.0f}（{len(part)} 件）" if part else f"  {name}の物：記録なし")
    if len(ps) >= 3:  # 縦のずれを、物の高さの位置で直線にあてはめる（傾きが負なら真ん中寄り）
        ys, ds = [p["y"] for p in ps], [p["dy"] for p in ps]
        my, md = mean(ys), mean(ds)
        var = sum((y - my) ** 2 for y in ys)
        if var:
            k = sum((y - my) * (d - md) for y, d in zip(ys, ds)) / var
            out.append(f"縦のずれ ≒ {md - k * my:+.0f} {k:+.2f}×（物の高さの位置）")
            out.append("→ 傾きが 0 に近い：全体が同じだけずれている／傾きが負：真ん中に寄っている（正方形に合わせている疑い）")
    sizes = {(tuple(r.get("video") or []), tuple(r.get("sent") or [])) for r in rows}
    out.append("映像の大きさ（カメラ → 送った大きさ）：" + "、".join(f"{v[0]}×{v[1]} → {s[0]}×{s[1]}" for v, s in sizes if len(v) == 2 and len(s) == 2))
    ages = [r["age_ms"] for r in rows if isinstance(r.get("age_ms"), (int, float)) and r["age_ms"] >= 0]
    if ages:
        out.append(f"送った映像から枠が届くまで：平均 {mean(ages) / 1000:.1f} 秒")
    return "\n".join(out) + note


def load(path: Path = LOG) -> list[dict]:
    p = path.expanduser()
    if not p.exists():
        return []
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


if __name__ == "__main__":
    print(report_all(load(Path(sys.argv[1]) if len(sys.argv) > 1 else LOG)))
