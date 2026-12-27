"""振り分けの分類モデル（段階1：見るだけ・段階2：ルールの漏れを拾う。2026-12-14）

段階1（shadow）：「何の話か」を小さなモデルにも当てさせて、記録に残すだけ。
段階2（pickup。[intent] use = true のときだけ）：言葉のルール（route.py）で決まらない質問に限って、モデルの当てを使う。
  - お金・体調・予定の話と当てたら、外の段（無料枠・Gemini・検索）に渡さない（Codex・Claude へ）
  - Cmd の話（読む・書く）と当てたら、学習しうる外の段（無料枠・Gemini・検索）に渡さない
  - 調べものと当てたら、無料枠が答える前に検索の経路へ（外に出す範囲は変わらない。もともと無料枠に渡る質問）
  - ルールで決まる質問・確からしさが min_p に届かない当ては、使わない（今までどおり）
段階3（[intent] override = true のときだけ）：ルールが外に出す側（天気・調べもの・雑談）と決めた質問でも、
  モデルがお金・体調・予定・Cmd の話と強く当てたら（override_min_p 以上）、外に出さない側を取る。逆向き（外へ）は取らない

- 持ち主の話かどうか（maybe_owner・personal・is_sensitive）は、モデルに決めさせない。段階2でも、モデルが変えてよいのは
  「外に出さない」側だけにする
- モデルは、文字の並び（1〜3文字）の重みを並べただけのもの（ロジスティック回帰）。文章を作る AI ではない
- モデルのファイルは JSON（重みの数字だけ）。読み込んでもプログラムは動かない（pickle は使わない）
- 学習のデータ（会話の記録）は Mac の ~/.ray/intent/ にだけ置く。Kaggle などに出してよいのは、
  持ち主の話をまるごと除いた data-outside.csv だけ
"""

from __future__ import annotations

import csv
import re
from collections import Counter
from datetime import datetime
from pathlib import Path

from . import pcops
from .intentcore import LABELS, IntentModel, features, fit_model  # noqa: F401（ほかの部品とテストが使う）
from .route import (AMOUNT_RE, CMD_TOPIC_RE, DEEP_SEARCH_RE, EDIT_RE, MONEY_ASK_RE, MONEY_REPORT_RE,
                    NEAR_RE, PERSONAL_ID_RE, RAY_SELF_RE, SCHEDULE_RE, SEARCH_RE, TODO_ASK_RE, WRITE_ASK_RE,
                    health_kinds, is_chat, is_code, is_sensitive, is_weather, maybe_owner, owns, personal)

FIELDS = ["datetime", "question", "brain", "why", "rule", "label", "check"]

# 直後にこう言い直したら、前の振り分けが外れていたかもしれない
REASK_RE = re.compile(r"^(?:違う|ちがう|ちがいます|そうじゃな|そういうことじゃな|そっちじゃな|いや[、,]|クロードに|claudeに|"
                      r"ちゃんと調べ|調べて(?:よ|ください)?$)", re.I)
REASK_SEC = 120

# 実際に答えた頭 → ラベル（ルールで決まらなかったときの仮ラベル）
BRAIN_LABELS = {"opencode": "cmd_read",  # 2026-12-27 に外した。前の記録を読むために残す
                "local": "general", "gemini": "general"}
GENERIC_BRAINS = {"local", "gemini"}  # なんでも答える頭。ルールと違っても、見直しの印は付けない


# ------------------------------------------------------------ 特徴とモデル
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


# ------------------------------------------------------------ 段階2：ルールの漏れを拾う
MINE_LABELS = {"money", "health", "schedule"}  # 自分のことの話：外の段に渡さない
SEARCH_LABELS = {"search", "deep_search"}
PICK_MIN_P = 0.85
OVERRIDE_MIN_P = 0.9
# 段階3でモデルが上書きしてよい、ルールのラベル（外の段に渡る話だけ。コード・Ray 自身・PC 操作・持ち主の話は上書きしない）
OVERRIDABLE = {"weather", "search", "deep_search", "general", "chat"}


def pickup(cfg: dict, text: str) -> dict:
    """段階2：ルールで決まらない質問だけ、モデルの当てで振り分けを足す。
    返すのは {"label", "p", "do"}（do は mine・private・search）。使わないときは {}（会話は止めない）
    モデルが変えてよいのは「外に出さない」側と、無料枠より先に検索を試すことだけ。外に出す側へは変えない"""
    got = guess(cfg, text)
    if got.get("over"):
        print(f"（ルールでは {got['over']} ですが、モデルが {got['label']}（{got['p']:.2f}）と当てたので外に出しません）")
    elif got:
        print(f"（ルールで決まらないので、モデルの当て {got['label']}（{got['p']:.2f}）で振り分けました）")
    return got


def kept_inside(cfg: dict, text: str) -> bool:
    """段階2・3で「外に出さない」側に寄せた質問か（あとのやり取りでも、外の段に渡さないため）"""
    return guess(cfg, text).get("do") in ("mine", "private")


def guess(cfg: dict, text: str) -> dict:
    """pickup の中身（何も表示しない）"""
    c = cfg.get("intent", {})
    if not (c.get("enabled") and c.get("use")) or not text:
        return {}
    rule = rule_label(text, cfg)
    if rule and not (c.get("override") and rule in OVERRIDABLE):
        return {}
    try:
        model = _cached(model_path(cfg))
        if model is None:
            return {}
        label, p = model.predict(text)
    except Exception:  # noqa: BLE001  読めないモデルは _cached が1回だけ知らせる。会話は止めない
        return {}
    if rule:  # 段階3：ルールと食い違うときは、外に出さない側への上書きだけ（より強い確からしさで）
        if label not in PRIVATE_LABELS or p < float(c.get("override_min_p", OVERRIDE_MIN_P)):
            return {}
        return {"label": label, "p": round(p, 3), "do": "mine" if label in MINE_LABELS else "private", "over": rule}
    if p < float(c.get("min_p", PICK_MIN_P)):
        return {}
    if label in MINE_LABELS:
        do = "mine"
    elif label in PRIVATE_LABELS:
        do = "private"
    elif label in SEARCH_LABELS and c.get("search", True):
        do = "search"
    else:
        return {}
    return {"label": label, "p": round(p, 3), "do": do}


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
# 外に出すかどうかだけに使う、お金・予定・体の言葉（振り分けのルールより広く取る。「食費はいくら」は振り分けでは調べものになる）
PRIVATE_WORDS_RE = re.compile(r"食費|生活費|家賃|光熱費|給料|給与|ボーナス|貯金|貯蓄|口座|残高|クレジット|カード|ローン|借金|税金|保険"
                              r"|支払|払った|買った|予定|スケジュール|約束|病院|薬|体重|体調|睡眠|寝た|起きた|気分|彼女|彼氏|家族|母|父")


def outside_ok(text: str, cfg: dict, label: str = "") -> bool:
    """Mac の外（Kaggle）に出してよい文か：持ち主の話・機微な話・個人を特定できそうなもの・金額は出さない"""
    cmd_dir = cfg.get("cmd_dir", "")
    if label in PRIVATE_LABELS or rule_label(text, cfg) in PRIVATE_LABELS or PRIVATE_WORDS_RE.search(text):
        return False
    if MONEY_ASK_RE.search(text) or TODO_ASK_RE.search(text) or health_kinds(text):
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
    import importlib.util

    if importlib.util.find_spec("sklearn") is None:
        raise RuntimeError("学習には scikit-learn が要ります（pip install scikit-learn）")
    rows = [r for r in read_csv(data_dir(cfg) / "data.csv") if r.get("label") in LABELS]
    if len(rows) < 20:
        raise RuntimeError(f"ラベルのついた行が{len(rows)}件しかありません（20件以上にしてから学習してください）")
    texts, ys = [r["question"] for r in rows], [r["label"] for r in rows]
    model, report, n_test = fit_model(texts, ys, min_count, seed)
    model.meta["trained"] = datetime.now().isoformat(timespec="seconds")
    model.meta["where"] = "mac"
    path = model.save(model_path(cfg))
    summary = [f"学習しました：{len(ys)}件・並び{len(model.weights)}種類 → {path}",
               "ラベルごとの件数：" + "、".join(f"{k} {v}" for k, v in Counter(ys).most_common())]
    if report:
        summary += [f"取っておいた{n_test}件で数え直した結果：", report]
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
    picked = _picked_report(logs, examples)
    if picked:
        lines += picked
    return "\n".join(lines)


def _picked_report(logs: list[dict], examples: int) -> list[str]:
    """段階2・3：モデルの当てで振り分けたもの（記録の intent_pick）と、その直後に言い直されたもの"""
    picked, missed, over = Counter(), [], []
    for i, d in enumerate(logs):
        pick = d.get("intent_pick")
        if not isinstance(pick, dict) or not pick.get("label"):
            continue
        picked[pick["label"]] += 1
        if pick.get("over"):
            over.append((d["question"].strip(), pick["over"], pick["label"]))
        nxt = logs[i + 1] if i + 1 < len(logs) else None
        if nxt and REASK_RE.search(nxt["question"].strip()) and _gap(d, nxt) <= REASK_SEC:
            missed.append((d["question"].strip(), pick["label"]))
    if not picked:
        return []
    total = sum(picked.values())
    out = [f"\n■ 段階2：モデルの当てで振り分けたもの {total}件（直後に言い直し {len(missed)}件）",
           "  " + "・".join(f"{k} {n}件" for k, n in picked.most_common())]
    for q, label in missed[:examples]:
        out.append(f"  言い直し：{label}：{q[:40]}")
    if over:
        out.append(f"  うち段階3（ルールより外に出さない側を取った）{len(over)}件")
        for q, r, label in over[:examples]:
            out.append(f"    {r} → {label}：{q[:40]}")
    return out
