"""振り分けの分類モデル（段階1：見るだけ。2026-12-14）

「何の話か」を小さなモデルにも当てさせて、記録に残すだけ。振り分けは今までどおり言葉のルール（route.py）で決める。
1〜2週間ためて、ルールと食い違ったところを --intent-check で見る（段階2で、ルールの漏れを拾うのに使うか決める）。

- 持ち主の話かどうか（maybe_owner・personal・is_sensitive）は、モデルに決めさせない。段階2でも、モデルが変えてよいのは
  「外に出さない」側だけにする
- モデルは、文字の並び（1〜3文字）の重みを並べただけのもの（ロジスティック回帰）。文章を作る AI ではない
- モデルのファイルは JSON（重みの数字だけ）。読み込んでもプログラムは動かない（pickle は使わない）
- 学習のデータ（会話の記録）は Mac の ~/.ray/intent/ にだけ置く。Kaggle などに出してよいのは、
  持ち主の話をまるごと除いた data-outside.csv だけ
"""

from __future__ import annotations

import csv
import json
import math
import re
import unicodedata
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import pcops
from .route import (AMOUNT_RE, CMD_TOPIC_RE, DEEP_SEARCH_RE, EDIT_RE, MONEY_ASK_RE, MONEY_REPORT_RE,
                    NEAR_RE, PERSONAL_ID_RE, RAY_SELF_RE, SCHEDULE_RE, SEARCH_RE, TODO_ASK_RE, WRITE_ASK_RE,
                    health_kinds, is_chat, is_code, is_sensitive, is_weather, maybe_owner, owns, personal)

LABELS = ("weather", "search", "deep_search", "general", "chat", "code", "cmd_read", "cmd_write",
          "schedule", "money", "health", "pc_op", "ray_self")
NGRAMS = (1, 2, 3)
MAX_MODEL_BYTES = 30 * 1024 * 1024
FIELDS = ["datetime", "question", "brain", "why", "rule", "label", "check"]

# 直後にこう言い直したら、前の振り分けが外れていたかもしれない
REASK_RE = re.compile(r"^(?:違う|ちがう|ちがいます|そうじゃな|そういうことじゃな|そっちじゃな|いや[、,]|クロードに|claudeに|"
                      r"ちゃんと調べ|調べて(?:よ|ください)?$)", re.I)
REASK_SEC = 120

# 実際に答えた頭 → ラベル（ルールで決まらなかったときの仮ラベル）
BRAIN_LABELS = {"opencode": "cmd_read", "local": "general", "gemini": "general"}
GENERIC_BRAINS = {"local", "gemini"}  # なんでも答える頭。ルールと違っても、見直しの印は付けない


# ------------------------------------------------------------ 特徴とモデル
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


def model_path(cfg: dict) -> Path:
    from .chats import ray_home

    return Path(cfg.get("intent", {}).get("model") or ray_home(cfg) / "intent" / "model.json").expanduser()


def data_dir(cfg: dict) -> Path:
    from .chats import ray_home

    return ray_home(cfg) / "intent"


_CACHE: dict[str, tuple[float, IntentModel | None]] = {}


def _cached(path: Path) -> IntentModel | None:
    """ファイルが変わったら読み直す。読めなければ None（そのことは1回だけ知らせる）"""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    key = str(path)
    if key in _CACHE and _CACHE[key][0] == mtime:
        return _CACHE[key][1]
    try:
        model = IntentModel.load(path)
    except Exception as e:  # noqa: BLE001
        print(f"振り分けのモデルを読めませんでした：{e}")
        model = None
    _CACHE[key] = (mtime, model)
    return model


def shadow(cfg: dict, text: str) -> dict:
    """見るだけ：記録に足す {"intent", "intent_p"}。使わない設定・モデルが無い・失敗したときは {}（会話は止めない）"""
    if not cfg.get("intent", {}).get("enabled") or not text:
        return {}
    try:
        model = _cached(model_path(cfg))
        if model is None:
            return {}
        label, p = model.predict(text)
        return {"intent": label, "intent_p": round(p, 3)}
    except Exception as e:  # noqa: BLE001
        print(f"振り分けのモデルで当てられませんでした：{e}")
        return {}


# ------------------------------------------------------------ 言葉のルールでのラベル
def rule_label(text: str, cfg: dict) -> str:
    """今の言葉のルールなら何の話とみなすか。ルールで決まらなければ ""（段階2で、モデルに拾わせたいところ）

    段の表（local.py の STAGES）の順番に近い順で見る。実際の振り分けは前のやり取りなどでも変わるので、目安
    """
    t = text.split("（今の質問）\n")[-1].strip()
    cmd_dir = cfg.get("cmd_dir", "")
    if RAY_SELF_RE.search(t):
        return "ray_self"
    if pcops.wanted(cfg, t):
        return "pc_op"
    if MONEY_REPORT_RE.search(t) or MONEY_ASK_RE.search(t):
        return "money"
    if is_code(t):
        return "code"
    if is_weather(t):
        return "weather"
    if health_kinds(t):
        return "health"
    if TODO_ASK_RE.search(t) or (SCHEDULE_RE.search(t) and not EDIT_RE.search(t)):
        return "schedule"
    if WRITE_ASK_RE.search(t) or EDIT_RE.search(t):
        return "cmd_write"
    if DEEP_SEARCH_RE.search(t):
        return "deep_search"
    if SEARCH_RE.search(t) or NEAR_RE.search(t):
        return "search"
    if CMD_TOPIC_RE.search(t) or (cmd_dir and owns(t, cmd_dir)):
        return "cmd_read"
    if is_chat(t):
        return "chat"
    return ""


# ------------------------------------------------------------ 学習のデータ
def load_logs(cfg: dict, days: int | None = None) -> list[dict]:
    """Cmd の Data/ray/ の記録を、古い順に（days を渡せば、その日数分だけ）"""
    from . import promptcheck

    rows = promptcheck.load(cfg, days if days is not None else 100000)
    rows.sort(key=lambda d: d.get("datetime", ""))
    return [d for d in rows if (d.get("question") or "").strip() and not d["question"].startswith("添付画像")]


def _why(d: dict) -> str:
    u = d.get("usage")
    return (u.get("why") or "") if isinstance(u, dict) else ""


def weak_rows(cfg: dict, logs: list[dict]) -> list[dict]:
    """記録 → 仮ラベルつきの行。check に、人が見直したほうがよいわけを書く"""
    out = []
    for i, d in enumerate(logs):
        q = d["question"].strip()
        brain, why = d.get("brain") or "", _why(d)
        rule = rule_label(q, cfg)
        guess = BRAIN_LABELS.get(brain, "")
        if why == "code":
            guess = "code"
        checks = []
        if not rule:
            checks.append("ルールで決まらない")
        elif guess and guess != rule and brain not in GENERIC_BRAINS:
            checks.append(f"ルールは{rule}・答えたのは{brain}")
        nxt = logs[i + 1] if i + 1 < len(logs) else None
        if nxt and REASK_RE.search(nxt["question"].strip()) and _gap(d, nxt) <= REASK_SEC:
            checks.append("直後に言い直し")
        out.append({"datetime": d.get("datetime", ""), "question": q, "brain": brain, "why": why,
                    "rule": rule, "label": rule or guess, "check": "・".join(checks)})
    return out


def _gap(a: dict, b: dict) -> float:
    try:
        return (datetime.fromisoformat(b["datetime"]) - datetime.fromisoformat(a["datetime"])).total_seconds()
    except (KeyError, ValueError):
        return float("inf")


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict], fields: list[str] = FIELDS) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:  # Excel・Numbers で文字化けしないよう BOM つき
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def merge(old: list[dict], new: list[dict]) -> list[dict]:
    """作り直しても、人が直した label と check（見直し済みの印）は残す"""
    kept = {(r.get("datetime"), r.get("question")): r for r in old}
    out = []
    for r in new:
        prev = kept.get((r["datetime"], r["question"]))
        if prev and prev.get("label") != prev.get("rule"):
            r = {**r, "label": prev.get("label", "")}  # 人が書き換えたラベル
        if prev and prev.get("check", "").startswith("済"):
            r = {**r, "check": prev["check"]}
        out.append(r)
    return out


# 中身が持ち主のデータの話になるラベル。文に持ち主の言葉が無くても、外には出さない
PRIVATE_LABELS = {"money", "health", "schedule", "cmd_read", "cmd_write"}


def outside_ok(text: str, cfg: dict, label: str = "") -> bool:
    """Mac の外（Kaggle）に出してよい文か：持ち主の話・機微な話・個人を特定できそうなもの・金額は出さない"""
    cmd_dir = cfg.get("cmd_dir", "")
    if label in PRIVATE_LABELS or rule_label(text, cfg) in PRIVATE_LABELS:
        return False
    return not (maybe_owner(text, cmd_dir) or personal(text) or is_sensitive(text)
                or PERSONAL_ID_RE.search(text) or AMOUNT_RE.search(text))


def make_dataset(cfg: dict) -> tuple[Path, Path, int, int]:
    """data.csv（Mac だけ・人が label を直す）と data-outside.csv（外に出してよい行だけ）を作る。直したラベルは残す"""
    folder = data_dir(cfg)
    path = folder / "data.csv"
    rows = merge(read_csv(path), weak_rows(cfg, load_logs(cfg)))
    write_csv(path, rows)
    outside = [{"question": r["question"], "label": r["label"]} for r in rows
               if r["label"] and outside_ok(r["question"], cfg, r["label"])]
    out_path = write_csv(folder / "data-outside.csv", outside, ["question", "label"])
    return path, out_path, len(rows), len(outside)


# ------------------------------------------------------------ 学習（Mac で。scikit-learn が要る）
def train(cfg: dict, min_count: int = 2, seed: int = 0) -> tuple[Path, str]:
    """data.csv の label で学習して、モデルの JSON と、結果のまとめ（文）を返す"""
    try:
        from sklearn.feature_extraction import DictVectorizer
        from sklearn.linear_model import LogisticRegression
        from sklearn.metrics import classification_report
        from sklearn.model_selection import train_test_split
    except ImportError as e:
        raise RuntimeError("学習には scikit-learn が要ります（pip install scikit-learn）") from e

    rows = [r for r in read_csv(data_dir(cfg) / "data.csv") if r.get("label") in LABELS]
    if len(rows) < 20:
        raise RuntimeError(f"ラベルのついた行が{len(rows)}件しかありません（20件以上にしてから学習してください）")
    texts, ys = [r["question"] for r in rows], [r["label"] for r in rows]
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
        labels = list(clf.classes_)
        coef = clf.coef_ if len(labels) > 2 else [[-c for c in clf.coef_[0]], list(clf.coef_[0])]
        bias = list(clf.intercept_) if len(labels) > 2 else [-clf.intercept_[0], clf.intercept_[0]]
        names = vec.get_feature_names_out()
        weights = {}
        for j, name in enumerate(names):
            w = [float(coef[i][j]) for i in range(len(labels))]
            if max(abs(x) for x in w) >= 1e-3:
                weights[str(name)] = w
        return IntentModel(labels, [float(b) for b in bias], weights)

    report = ""
    if test_idx:
        vec, clf = fit(tr)
        m = to_model(vec, clf)
        test = sorted(test_idx)
        pred = [m.predict(texts[i])[0] for i in test]
        report = classification_report([ys[i] for i in test], pred, zero_division=0)
    vec, clf = fit(range(len(ys)))  # 本番のモデルは全部で学習し直す
    model = to_model(vec, clf)
    model.meta = {"rows": len(ys), "labels": dict(counts), "trained": datetime.now().isoformat(timespec="seconds")}
    path = model.save(model_path(cfg))
    summary = [f"学習しました：{len(ys)}件・並び{len(model.weights)}種類 → {path}",
               "ラベルごとの件数：" + "、".join(f"{k} {v}" for k, v in counts.most_common())]
    if report:
        summary += [f"取っておいた{len(test_idx)}件で数え直した結果：", report]
    else:
        summary.append("件数が少ないので、数え直しはしていません")
    return path, "\n".join(summary)


# ------------------------------------------------------------ 食い違いの一覧（--intent-check）
def check_report(cfg: dict, days: int = 14, examples: int = 5) -> str:
    """直近の記録で、モデルの当て（記録に残したもの。無ければ今のモデルで当てる）と、言葉のルールを比べる"""
    logs = load_logs(cfg, days)
    model = _cached(model_path(cfg))
    pairs = []
    for d in logs:
        q = d["question"].strip()
        label, p = d.get("intent"), d.get("intent_p")
        if not label and model is not None:
            label, p = model.predict(q)
        if label:
            pairs.append((q, rule_label(q, cfg), label, float(p or 0)))
    if not pairs:
        return (f"直近{days}日に、モデルの当てがある記録がありません。"
                "[intent] enabled = true にして、--intent-train でモデルを作ってから使ってください")
    seen: set[str] = set()
    pairs = [x for x in pairs if not (x[0] in seen or seen.add(x[0]))]  # 同じ文は1回だけ数える
    same = sum(1 for _, r, m, _ in pairs if r == m)
    undecided = [x for x in pairs if not x[1]]
    differ = [x for x in pairs if x[1] and x[1] != x[2]]
    lines = [f"直近{days}日の{len(pairs)}件：ルールとモデルが同じ {same}件（{same / len(pairs):.0%}）",
             f"ルールで決まらなかったもの {len(undecided)}件（段階2でモデルに拾わせたいところ）",
             f"ルールとモデルが違うもの {len(differ)}件"]
    if undecided:
        lines.append("\n■ ルールで決まらなかったもの（モデルの当て・確からしさ）")
        for q, _, m, p in sorted(undecided, key=lambda x: -x[3])[:examples * 2]:
            lines.append(f"- {m}（{p:.2f}）：{q[:40]}")
    if differ:
        lines.append("\n■ ルールとモデルが違うもの（ルール → モデル）")
        for (r, m), n in Counter((r, m) for _, r, m, _ in differ).most_common(8):
            lines.append(f"- {r} → {m}：{n}件")
            for q, _, _, p in [x for x in differ if (x[1], x[2]) == (r, m)][:examples]:
                lines.append(f"    {q[:40]}（{p:.2f}）")
    return "\n".join(lines)
