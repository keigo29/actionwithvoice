"""空耳から学び直す（段階2：見分け役を学ぶ。2026-12-14）

openWakeWord が反応したあとに、もう1段「本当に呼び名か」を見分ける小さなモデル（見分け役）を、Mac の中で学ぶ。
- 学ぶ材料：段階1でためた本物の呼びかけと空耳の特徴（~/.ray/wake/features/）と、Kaggle で公開の音の特徴から
  探してきた「いまのモデルが反応しかけた音」（hard_neg.npy。持ち主の音ではない。kaggle/wake/mine_body.py）
- **持ち主の音・特徴は Mac の外に出さない。** Kaggle に上げるのは、いまの呼び名のモデル（model.onnx）だけ
- 見分け役は、16×96 の特徴から 288 個の数（コマごとの平均・ばらつき・最後の4コマの平均）を作り、ロジスティック回帰で
  点を出すだけ。重みは JSON（読み込んでもプログラムは動かない。pickle は使わない）
- ためた記録の2割（番号で決める）は学びに使わず、試験に取っておく。試験で、本物の呼びかけを min_recall（既定95%）以上
  通し、空耳を min_cut（既定30%）以上止めたときだけ合格。入れ替えは言われてから（--wake-use・--kaggle use wake）

numpy が要る（openWakeWord と一緒に入っている）
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
from datetime import datetime
from pathlib import Path

FRAMES, DIMS = 16, 96
VEC = DIMS * 3
MAX_MODEL_BYTES = 200_000
MAX_HARD = 50_000
MAX_HARD_BYTES = 200 * 1024 * 1024
MIN_EACH = 20        # 学ぶのに要る件数（本物・空耳それぞれ）
MIN_TEST = 5         # 試験に要る件数（それぞれ）
TRAIN_WHYS = {"pos": {"whisper", "no_pause"}, "neg": {"whisper", "said_not_called", "no_pause"}}
KEEP_OLD = 3


def home(cfg: dict) -> Path:
    from .wakelog import home as h

    return h(cfg)


def verifier_path(cfg: dict) -> Path:
    return home(cfg) / "verifier.json"


# ------------------------------------------------------------ 見分け役
def vec(windows):
    """(N, 16, 96) → (N, 288)：コマごとの平均・ばらつき・最後の4コマの平均"""
    import numpy as np

    x = np.asarray(windows, dtype=np.float32).reshape(-1, FRAMES, DIMS)
    return np.concatenate([x.mean(axis=1), x.std(axis=1), x[:, -4:, :].mean(axis=1)], axis=1)


class Verifier:
    def __init__(self, mu, sd, w, b: float, cut: float, meta: dict | None = None):
        self.mu, self.sd, self.w, self.b, self.cut = list(mu), list(sd), list(w), float(b), float(cut)
        self.meta = meta or {}

    def prob(self, windows):
        import numpy as np

        z = (vec(windows) - np.asarray(self.mu)) / np.asarray(self.sd)
        return 1.0 / (1.0 + np.exp(-np.clip(z @ np.asarray(self.w) + self.b, -30, 30)))

    def ok(self, window) -> bool:
        return float(self.prob(window)[0]) >= self.cut

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        r = lambda xs: [round(float(x), 6) for x in xs]  # noqa: E731
        path.write_text(json.dumps({"v": 1, "kind": "ray-wake-verifier", "mu": r(self.mu), "sd": r(self.sd),
                                    "w": r(self.w), "b": round(self.b, 6), "cut": round(self.cut, 6),
                                    "meta": self.meta}), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "Verifier":
        """形を確かめてから読む（数の並びだけ。違えば ValueError）"""
        if path.stat().st_size > MAX_MODEL_BYTES:
            raise ValueError("見分け役のファイルが大きすぎます")
        d = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(d, dict) or d.get("v") != 1 or d.get("kind") != "ray-wake-verifier":
            raise ValueError("見分け役の形が違います")
        nums = []
        for k in ("mu", "sd", "w"):
            xs = d.get(k)
            if not isinstance(xs, list) or len(xs) != VEC:
                raise ValueError(f"見分け役の {k} の長さが違います")
            nums += xs
        nums += [d.get("b"), d.get("cut")]
        if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) for x in nums):
            raise ValueError("見分け役に数でないものがあります")
        if not 0 < d["cut"] < 1 or any(s <= 0 for s in d["sd"]):
            raise ValueError("見分け役の値がおかしいです")
        meta = d.get("meta") if isinstance(d.get("meta"), dict) else {}
        return cls(d["mu"], d["sd"], d["w"], d["b"], d["cut"], meta)


def fit(pos, neg, hard=None, epochs: int = 400, l2: float = 1e-2, recall: float = 0.98) -> Verifier:
    """ロジスティック回帰（numpy だけ）。重みは 本物 5割・空耳 3.5割・探してきた音 1.5割（無ければ 本物 5割・空耳 5割）"""
    import numpy as np

    groups = [(vec(pos), 1.0, 0.5)]
    if hard is not None and len(hard):
        groups += [(vec(neg), 0.0, 0.35), (vec(hard), 0.0, 0.15)]
    else:
        groups += [(vec(neg), 0.0, 0.5)]
    x = np.concatenate([g[0] for g in groups])
    y = np.concatenate([np.full(len(g[0]), g[1]) for g in groups])
    sw = np.concatenate([np.full(len(g[0]), g[2] / max(1, len(g[0]))) for g in groups])
    mu = x.mean(axis=0)
    sd = np.maximum(x.std(axis=0), 1e-3)
    z = (x - mu) / sd
    w, b = np.zeros(z.shape[1]), 0.0
    lr = 1.0
    for _ in range(epochs):
        p = 1.0 / (1.0 + np.exp(-np.clip(z @ w + b, -30, 30)))
        g = (p - y) * sw
        w -= lr * (z.T @ g + l2 * w)
        b -= lr * g.sum()
    v = Verifier(mu, sd, w, b, 0.5)
    pos_p = np.sort(v.prob(pos))
    # 学んだ本物の呼びかけを recall（98%）以上通す線。0.5 より上げない（空耳を止めすぎない側にはしない）
    v.cut = float(min(0.5, max(1e-4, pos_p[int(len(pos_p) * (1 - recall))] - 1e-6)))
    return v


# ------------------------------------------------------------ 材料
def held_out(sid: str) -> bool:
    """試験に取っておく2割（番号で決めるので、何度作り直しても同じ）"""
    return int(hashlib.sha256(sid.encode()).hexdigest(), 16) % 5 == 0


def local_sets(cfg: dict) -> dict:
    """{"train_pos", "train_neg", "test_pos", "test_neg"}：段階1でためた特徴（(N,16,96)）"""
    import numpy as np

    from . import wakelog

    sets = {k: [] for k in ("train_pos", "train_neg", "test_pos", "test_neg")}
    d = home(cfg)
    for r in wakelog.load(cfg):
        if r["kind"] not in TRAIN_WHYS or r["why"] not in TRAIN_WHYS[r["kind"]] or not r.get("features"):
            continue
        p = d / r["features"]
        if p.is_symlink() or not p.is_file() or not str(p.resolve()).startswith(str(d.resolve())):
            continue
        try:
            arr = np.load(p, allow_pickle=False)
        except (OSError, ValueError):
            continue
        if arr.shape != (FRAMES, DIMS) or not np.isfinite(arr).all():
            continue
        sets[("test_" if held_out(r["id"]) else "train_") + r["kind"]].append(arr.astype(np.float32))
    return {k: np.stack(v) if v else np.zeros((0, FRAMES, DIMS), np.float32) for k, v in sets.items()}


def load_hard(path: Path):
    """Kaggle で探してきた音の特徴（hard_neg.npy）を、形を確かめてから読む（pickle は受け取らない）"""
    import numpy as np

    if path.is_symlink() or not path.is_file():
        raise ValueError("hard_neg.npy がありません")
    if path.stat().st_size > MAX_HARD_BYTES:
        raise ValueError("hard_neg.npy が大きすぎます")
    arr = np.load(path, allow_pickle=False)
    if arr.ndim != 3 or arr.shape[1:] != (FRAMES, DIMS) or arr.dtype not in (np.float16, np.float32):
        raise ValueError(f"hard_neg.npy の形が違います（{arr.shape}・{arr.dtype}）")
    if len(arr) > MAX_HARD:
        raise ValueError("hard_neg.npy の件数が多すぎます")
    arr = arr.astype(np.float32)
    if not np.isfinite(arr).all():
        raise ValueError("hard_neg.npy に数でないものがあります")
    return arr


# ------------------------------------------------------------ 学ぶ・試す
def train_and_test(cfg: dict, hard=None, out: Path | None = None) -> dict:
    """見分け役を学んで、取っておいた2割で試す。{"passed", "recall", "cut_rate", ...}。out に verifier.json を置く"""
    s = local_sets(cfg)
    n = {k: len(v) for k, v in s.items()}
    if n["train_pos"] < MIN_EACH or n["train_neg"] < MIN_EACH:
        raise ValueError(f"学ぶには、本物の呼びかけと空耳の特徴が{MIN_EACH}件ずつ要ります"
                         f"（いま {n['train_pos']}件・{n['train_neg']}件。段階1でためる）")
    if n["test_pos"] < MIN_TEST or n["test_neg"] < MIN_TEST:
        raise ValueError(f"試験に取っておく分が足りません（本物 {n['test_pos']}件・空耳 {n['test_neg']}件。{MIN_TEST}件ずつ要る）")
    v = fit(s["train_pos"], s["train_neg"], hard)
    rec = float((v.prob(s["test_pos"]) >= v.cut).mean())
    cut_rate = float((v.prob(s["test_neg"]) < v.cut).mean())
    w = cfg.get("wake", {})
    need_rec, need_cut = float(w.get("min_recall", 0.95)), float(w.get("min_cut", 0.3))
    v.meta = {"trained": datetime.now().astimezone().isoformat(timespec="seconds"), "counts": n,
              "hard": 0 if hard is None else int(len(hard)), "recall": round(rec, 3), "cut_rate": round(cut_rate, 3)}
    result = {"passed": rec >= need_rec and cut_rate >= need_cut, "recall": round(rec, 3), "cut_rate": round(cut_rate, 3),
              "need_recall": need_rec, "need_cut": need_cut, "counts": n, "hard": v.meta["hard"]}
    if out is not None:
        result["verifier"] = str(v.save(out / "verifier.json"))
    return result


def describe(r: dict) -> str:
    n = r["counts"]
    lines = [f"学んだもの：本物の呼びかけ {n['train_pos']}件・空耳 {n['train_neg']}件・Kaggle で探してきた音 {r['hard']}件",
             f"試験（学びに使っていない 本物 {n['test_pos']}件・空耳 {n['test_neg']}件）：",
             f"  本物の呼びかけを通した {r['recall']:.0%}（合格は{r['need_recall']:.0%}以上）",
             f"  空耳を止めた {r['cut_rate']:.0%}（合格は{r['need_cut']:.0%}以上）"]
    lines.append("合格です。--wake-use で使い始めます" if r["passed"] else "不合格なので、使えません（もっとためてから学び直す）")
    return "\n".join(lines)


# ------------------------------------------------------------ 入れ替える・戻す
def use(path: Path, cfg: dict) -> str:
    Verifier.load(path)  # 取ってきてから変えられていないか、もう一度確かめる
    cur = verifier_path(cfg)
    if cur.exists():
        old = cur.parent / "old"
        old.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cur, old / f"verifier-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        for p in sorted(old.glob("verifier-*.json"))[:-KEEP_OLD]:
            p.unlink()
    cur.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, cur)
    return "見分け役を使い始めました（動いている Ray にもすぐ効きます）。戻すときは --wake-rollback"


def rollback(cfg: dict) -> str:
    cur = verifier_path(cfg)
    olds = sorted((cur.parent / "old").glob("verifier-*.json"))
    if olds:
        Verifier.load(olds[-1])
        shutil.copy2(olds[-1], cur)
        olds[-1].unlink()
        return f"1つ前の見分け役に戻しました（{olds[-1].name}）"
    if cur.exists():
        cur.unlink()
        return "見分け役を外しました（学び直す前と同じ動きに戻ります）"
    raise ValueError("見分け役は使っていません")


class Active:
    """動いているウェイクワードが使う見分け役（ファイルが変わったら読み直す。読めなければ使わない）"""

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.mtime: float | None = None
        self.v: Verifier | None = None

    def get(self) -> Verifier | None:
        p = verifier_path(self.cfg)
        try:
            m = p.stat().st_mtime
        except OSError:
            self.mtime, self.v = None, None
            return None
        if m != self.mtime:
            self.mtime = m
            try:
                self.v = Verifier.load(p)
            except Exception as e:  # noqa: BLE001
                print(f"見分け役を読めませんでした（使いません）：{e}")
                self.v = None
        return self.v

    def says_no(self, features) -> bool:
        """見分け役が「空耳」と言ったか。見分け役が無い・特徴が無い・失敗したときは False（いままでどおり）"""
        v = self.get()
        if v is None or features is None:
            return False
        try:
            return not v.ok(features)
        except Exception:  # noqa: BLE001
            return False
