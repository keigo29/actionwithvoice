"""振り分けの分類モデルの芯：特徴・モデル・学習（Ray の Mac と Kaggle の両方で使う。2026-12-14）

このファイルは標準ライブラリだけで動く（学習の fit_model だけ scikit-learn が要る）。Ray のほかの部品を import しない。
Kaggle で学習するときは、Ray がこのファイルの中身を Kaggle に送るスクリプトの頭に貼る（desk/kaggle/intent/）。
特徴の作り方を変えたら、Mac で学習したモデルも Kaggle で学習したモデルも作り直すこと。
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter
from pathlib import Path

LABELS = ("weather", "search", "deep_search", "general", "chat", "code", "cmd_read", "cmd_write",
          "schedule", "money", "health", "pc_op", "ray_self")
NGRAMS = (1, 2, 3)
MAX_MODEL_BYTES = 30 * 1024 * 1024


def features(text: str) -> dict[str, float]:
    """文 → 1〜3文字の並びの数（長さ1にそろえる）。学習と判定で同じものを使う"""
    t = unicodedata.normalize("NFKC", text.split("（今の質問）\n")[-1]).lower().strip()
    t = re.sub(r"\s+", " ", t)
    t = f"^{t}$"
    counts: Counter[str] = Counter()
    for n in NGRAMS:
        for i in range(len(t) - n + 1):
            counts[t[i:i + n]] += 1
    norm = math.sqrt(sum(v * v for v in counts.values())) or 1.0
    return {k: v / norm for k, v in counts.items()}


class IntentModel:
    """JSON の重み：{"v":1, "labels":[...], "bias":[...], "weights":{"並び":[ラベルごとの重み]}}"""

    def __init__(self, labels: list[str], bias: list[float], weights: dict[str, list[float]], meta: dict | None = None):
        self.labels, self.bias, self.weights, self.meta = labels, bias, weights, meta or {}

    @classmethod
    def load(cls, path: str | Path) -> "IntentModel":
        path = Path(path).expanduser()
        if path.stat().st_size > MAX_MODEL_BYTES:
            raise ValueError("モデルのファイルが大きすぎます")
        d = json.loads(path.read_text(encoding="utf-8"))
        labels, bias, weights = d.get("labels"), d.get("bias"), d.get("weights")
        if d.get("v") != 1 or not isinstance(labels, list) or not isinstance(weights, dict):
            raise ValueError("モデルの形が違います")
        if any(x not in LABELS for x in labels) or not isinstance(bias, list) or len(bias) != len(labels):
            raise ValueError("モデルのラベルが違います")
        n = len(labels)
        for k, w in weights.items():
            if not isinstance(k, str) or not isinstance(w, list) or len(w) != n:
                raise ValueError("モデルの重みの形が違います")
        return cls(labels, [float(b) for b in bias], {k: [float(x) for x in w] for k, w in weights.items()}, d.get("meta"))

    def save(self, path: str | Path) -> Path:
        path = Path(path).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        w = {k: [round(x, 4) for x in v] for k, v in self.weights.items()}
        data = {"v": 1, "labels": self.labels, "bias": [round(b, 4) for b in self.bias], "weights": w, "meta": self.meta}
        path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        return path

    def predict(self, text: str) -> tuple[str, float]:
        """いちばん当てはまるラベルと、その確からしさ（0〜1）"""
        z = list(self.bias)
        for k, v in features(text).items():
            w = self.weights.get(k)
            if w:
                for i, x in enumerate(w):
                    z[i] += x * v
        top = max(z)
        e = [math.exp(x - top) for x in z]
        i = max(range(len(z)), key=z.__getitem__)
        return self.labels[i], e[i] / sum(e)


def fit_model(texts: list[str], ys: list[str], min_count: int = 2, seed: int = 0) -> tuple[IntentModel, str, int]:
    """学習して（モデル、取っておいた2割で数え直した結果の文、その件数）を返す。モデルは全部で学習し直したもの"""
    from sklearn.feature_extraction import DictVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import classification_report
    from sklearn.model_selection import train_test_split

    counts = Counter(ys)
    # 数え直し用に2割を取っておく（1件しかないラベルは全部学習に回す）
    can_split = [i for i, y in enumerate(ys) if counts[y] >= 2]
    test_idx: set[int] = set()
    if len(can_split) >= 10:
        _, test = train_test_split(can_split, test_size=0.2, random_state=seed,
                                   stratify=[ys[i] for i in can_split] if min(counts[ys[i]] for i in can_split) >= 5 else None)
        test_idx = set(test)
    tr = [i for i in range(len(ys)) if i not in test_idx]

    def fit(idx):
        df: Counter[str] = Counter()
        for i in idx:
            df.update(features(texts[i]).keys())
        keep = {k for k, c in df.items() if c >= min_count}
        vec = DictVectorizer()
        x = vec.fit_transform([{k: v for k, v in features(texts[i]).items() if k in keep} for i in idx])
        # 正則化は弱め（C=10）。scikit-learn 1.10 からは alpha=1/C で渡す
        strength = {"alpha": 0.1} if "alpha" in LogisticRegression().get_params() else {"C": 10.0}
        clf = LogisticRegression(max_iter=2000, **strength)
        clf.fit(x, [ys[i] for i in idx])
        return vec, clf

    def to_model(vec, clf) -> IntentModel:
        labels = [str(x) for x in clf.classes_]
        coef = clf.coef_ if len(labels) > 2 else [[-c for c in clf.coef_[0]], list(clf.coef_[0])]
        bias = list(clf.intercept_) if len(labels) > 2 else [-clf.intercept_[0], clf.intercept_[0]]
        weights = {}
        for j, name in enumerate(vec.get_feature_names_out()):
            w = [float(coef[i][j]) for i in range(len(labels))]
            if max(abs(x) for x in w) >= 1e-3:
                weights[str(name)] = w
        return IntentModel(labels, [float(b) for b in bias], weights)

    report = ""
    if test_idx:
        m = to_model(*fit(tr))
        test = sorted(test_idx)
        report = classification_report([ys[i] for i in test], [m.predict(texts[i])[0] for i in test], zero_division=0)
    model = to_model(*fit(range(len(ys))))
    model.meta = {"rows": len(ys), "labels": dict(counts)}
    return model, report, len(test_idx)


def accuracy(model: IntentModel, texts: list[str], ys: list[str]) -> float:
    if not texts:
        return 0.0
    return sum(1 for t, y in zip(texts, ys) if model.predict(t)[0] == y) / len(texts)
