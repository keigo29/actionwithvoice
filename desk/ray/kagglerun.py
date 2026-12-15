"""Ray から Kaggle を動かす（段階1：ターミナルから。2026-12-14）。振り分けの分類モデル（intent）と、空耳から学び直す（wake）

wake（空耳から学び直す・段階2）：上げるのは、いまの呼び名のモデル（model.onnx）だけ。持ち主の音・特徴は上げない。
Kaggle で公開の音の特徴から「いまのモデルが反応しかけた音」を探してきて（hard_neg.npy）、見分け役は Mac で学ぶ（wakemodel.py）

  python -m ray --kaggle run intent       データを非公開の Dataset に上げて、Kaggle で学習を始める
  python -m ray --kaggle status intent    様子を見る（実行中・終わった・失敗した）
  python -m ray --kaggle fetch intent     結果を取ってきて、Mac で試験する（入れ替えはしない）
  python -m ray --kaggle use intent       試験に通ったモデルに入れ替える（前のモデルは3つまで残す）
  python -m ray --kaggle rollback intent  1つ前のモデルに戻す
  python -m ray --kaggle quota            Kaggle の GPU の残り（今週）

決まり（Notes の設計「Ray から Kaggle を動かす」）
- Kaggle の公式コマンド（pip install kaggle）を呼ぶだけ。鍵は kaggle auth login か KAGGLE_API_TOKEN（keys.env）で、Ray は読まない
- 上げるのは data-outside.csv（持ち主の話・お金・体調・予定・Cmd の話を除いた行）だけ。Dataset と Notebook は非公開で作る
- 取ってきたものは信用しない：model.json は大きさと形を検査してから読む（pickle などは受け取らない）
- 入れ替えるのは、Kaggle に出していない行での試験に通ったときだけ。勝手には入れ替えない（use で入れ替える）
- 進み具合は ~/.ray/training/<job>/state.json に残す（Ray を起動し直しても続きから見られる）
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

from . import intent, intentcore

JOBS = ("intent", "wake")
DATASET_SLUG = "ray-intent-data"
KERNEL_SLUG = "ray-intent-train"
SLUGS = {"intent": (DATASET_SLUG, KERNEL_SLUG), "wake": ("ray-wake-data", "ray-wake-mine")}
BODY = Path(__file__).resolve().parent.parent / "kaggle" / "intent" / "train_body.py"
WAKE_BODY = Path(__file__).resolve().parent.parent / "kaggle" / "wake" / "mine_body.py"
WAKE_OUTPUT_FILES = {"hard_neg.npy": 200 * 1024 * 1024, "report.json": 1024 * 1024}
MAX_ONNX_BYTES = 20 * 1024 * 1024
RUN_TIMEOUT = 2 * 3600        # Kaggle で動かす上限（秒）
READY_WAIT = 300              # 上げたデータが使えるようになるまで待つ上限（秒）
KEEP_OLD = 3                  # 入れ替える前のモデルを残す数
MIN_TEST = 10                 # 試験に使う行がこれより少なければ、Kaggle に出した行も含めて試す（甘めになる）
OUTPUT_FILES = {"model.json": intentcore.MAX_MODEL_BYTES, "report.json": 1024 * 1024}


class KaggleError(RuntimeError):
    pass


# ------------------------------------------------------------ Kaggle のコマンド
def kaggle(args: list[str], run=subprocess.run, timeout: float = 300) -> str:
    exe = shutil.which("kaggle")
    if not exe:
        raise KaggleError("kaggle コマンドがありません（pip install kaggle のあと kaggle auth login）")
    try:
        p = run([exe, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise KaggleError(f"kaggle {args[0]} {args[1] if len(args) > 1 else ''} が{timeout:.0f}秒で終わりませんでした") from e
    if p.returncode != 0:
        msg = (p.stderr or p.stdout or "").strip()[-300:]
        raise KaggleError(f"kaggle {' '.join(args[:2])} が失敗しました：{msg}")
    return p.stdout or ""


def username(cfg: dict) -> str:
    name = (cfg.get("kaggle", {}).get("username") or os.environ.get("KAGGLE_USERNAME") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name):
        raise KaggleError("config.toml の [kaggle] username に、Kaggle のユーザー名を書いてください")
    return name


def parse_status(text: str) -> str:
    """kaggle kernels status の出力 → queued / running / complete / error / cancelled / unknown"""
    t = text.lower()
    for word, status in (("cancel", "cancelled"), ("error", "error"), ("fail", "error"), ("complete", "complete"),
                         ("running", "running"), ("queued", "queued")):
        if word in t:
            return status
    return "unknown"


# ------------------------------------------------------------ 置き場所と進み具合
def work_dir(cfg: dict, job: str) -> Path:
    from .chats import ray_home

    return ray_home(cfg) / "training" / job


def load_state(cfg: dict, job: str) -> dict:
    try:
        return json.loads((work_dir(cfg, job) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(cfg: dict, job: str, state: dict) -> None:
    d = work_dir(cfg, job)
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def _job(job: str) -> str:
    if job not in JOBS:
        raise KaggleError(f"知らない学習です：{job}（いまは {'・'.join(JOBS)} だけ）")
    return job


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _minutes(since: str) -> int:
    try:
        return max(0, int((datetime.now().astimezone() - datetime.fromisoformat(since)).total_seconds() // 60))
    except (TypeError, ValueError):
        return 0


# ------------------------------------------------------------ 上げるものを作る
def prepare_dataset(cfg: dict, user: str) -> tuple[Path, int]:
    """data-outside.csv を作り直して、Dataset のフォルダ（中身はそれと説明だけ）に置く"""
    _, outside, _, n = intent.make_dataset(cfg)
    if n < 20:
        raise KaggleError(f"外に出してよい行が{n}件しかありません（20件以上にしてから。--intent-data で見直す）")
    d = work_dir(cfg, "intent") / "dataset"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    shutil.copy(outside, d / "data-outside.csv")
    meta = {"title": DATASET_SLUG, "id": f"{user}/{DATASET_SLUG}", "licenses": [{"name": "other"}]}
    (d / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return d, n


def prepare_wake_dataset(cfg: dict, user: str) -> tuple[Path, int]:
    """空耳から学び直す：いまの呼び名のモデル（model.onnx）だけを置く。持ち主の音・特徴は置かない"""
    from .wake import is_builtin
    from .wakemodel import local_sets
    model = str(cfg.get("wake", {}).get("model") or "")
    src = Path(model).expanduser()
    if not model or is_builtin(model) or not src.is_file() or src.suffix != ".onnx":
        raise KaggleError("[wake] model に、自分で学習させた .onnx のファイルを指定してください（内蔵の呼び名では学び直せません）")
    if src.stat().st_size > MAX_ONNX_BYTES:
        raise KaggleError("呼び名のモデルが大きすぎます")
    try:
        n = {k: len(v) for k, v in local_sets(cfg).items()}
    except ImportError as e:
        raise KaggleError("numpy が要ります（openWakeWord と一緒に入ります）") from e
    if n["train_pos"] < 20 or n["train_neg"] < 20:
        raise KaggleError(f"Mac で学ぶ材料が足りません（本物の呼びかけ {n['train_pos']}件・空耳 {n['train_neg']}件。"
                          "20件ずつためてから。--wake-report で見る）")
    d = work_dir(cfg, "wake") / "dataset"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    shutil.copy(src, d / "model.onnx")
    slug = SLUGS["wake"][0]
    meta = {"title": slug, "id": f"{user}/{slug}", "licenses": [{"name": "other"}]}
    (d / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return d, n["train_pos"] + n["train_neg"]


def kernel_script(job: str = "intent") -> str:
    """Kaggle で動かすスクリプト：intentcore.py の中身 ＋ train_body.py（特徴の作り方を Mac とそろえる）。wake は mine_body.py"""
    if job == "wake":
        return WAKE_BODY.read_text(encoding="utf-8")
    core = Path(intentcore.__file__).read_text(encoding="utf-8")
    return core.rstrip() + "\n\n\n" + BODY.read_text(encoding="utf-8")


def prepare_kernel(cfg: dict, user: str, job: str = "intent") -> Path:
    d = work_dir(cfg, job) / "kernel"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    (d / "train.py").write_text(kernel_script(job), encoding="utf-8")
    ds, kn = SLUGS[job]
    # wake：公開の特徴を取ってくるのでインターネットを使う（Kaggle の電話番号の確認が要る）。GPU は使わない
    meta = {"id": f"{user}/{kn}", "title": kn, "code_file": "train.py", "language": "python",
            "kernel_type": "script", "is_private": True, "enable_gpu": False, "enable_tpu": False,
            "enable_internet": job == "wake", "dataset_sources": [f"{user}/{ds}"],
            "competition_sources": [], "kernel_sources": [], "model_sources": []}
    (d / "kernel-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return d


# ------------------------------------------------------------ 動かす・見る・取ってくる
def run_job(cfg: dict, job: str = "intent", run=subprocess.run, sleep=time.sleep) -> str:
    job = _job(job)
    state = load_state(cfg, job)
    if state.get("status") in ("queued", "running"):
        raise KaggleError(f"もう動いています（{_minutes(state.get('started', ''))}分前から）。--kaggle status で様子を見てください")
    user = username(cfg)
    data, n = prepare_wake_dataset(cfg, user) if job == "wake" else prepare_dataset(cfg, user)
    ds = f"{user}/{SLUGS[job][0]}"
    try:
        kaggle(["datasets", "status", ds], run=run)
        exists = True
    except KaggleError:
        exists = False
    if exists:
        kaggle(["datasets", "version", "-p", str(data), "-m", f"Ray {_now()}"], run=run)
    else:
        kaggle(["datasets", "create", "-p", str(data)], run=run)  # 初めて：非公開で作る（--public を付けない）
    waited = 0.0
    while parse_dataset_ready(kaggle(["datasets", "status", ds], run=run)) is False:
        if waited >= READY_WAIT:
            raise KaggleError("上げたデータが5分たっても使えるようになりません。少しあとで、もう一度 run してください")
        sleep(10)
        waited += 10
    kernel = prepare_kernel(cfg, user, job)
    kaggle(["kernels", "push", "-p", str(kernel), "-t", str(RUN_TIMEOUT)], run=run)
    save_state(cfg, job, {"status": "queued", "kernel": f"{user}/{SLUGS[job][1]}", "started": _now(), "rows": n})
    if job == "wake":
        return ("Kaggle で、いまの呼び名のモデルが反応しかける音を探し始めました（上げたのはモデルだけ。持ち主の音は上げていません）。"
                "--kaggle status wake で様子を見られます")
    return f"Kaggle で学習を始めました（{n}件。外に出してよい行だけ）。--kaggle status intent で様子を見られます"


def parse_dataset_ready(text: str) -> bool | None:
    """kaggle datasets status の出力 → 使える True／まだ False／分からない None"""
    t = text.strip().lower()
    if "ready" in t:
        return True
    if "pending" in t or "processing" in t:
        return False
    return None


def status(cfg: dict, job: str = "intent", run=subprocess.run) -> str:
    job = _job(job)
    state = load_state(cfg, job)
    if not state.get("kernel"):
        return f"まだ Kaggle で学習していません（--kaggle run {job}）"
    if state.get("status") in ("queued", "running"):
        now = parse_status(kaggle(["kernels", "status", state["kernel"]], run=run))
        if now != "unknown" and now != state["status"]:
            state["status"] = now
            if now in ("complete", "error", "cancelled"):
                state["finished"] = _now()
            save_state(cfg, job, state)
    s = state["status"]
    mins = _minutes(state.get("started", ""))
    return {"queued": f"順番待ちです（{mins}分前に始めました）",
            "running": f"Kaggle で学習中です（{mins}分）",
            "complete": f"終わりました。--kaggle fetch {job} で結果を取ってきて試験します",
            "error": f"Kaggle で失敗しました。Kaggle の Notebook（{SLUGS[job][1]}）のログを見てください",
            "cancelled": "止められました"}.get(s, f"様子が分かりません（{s}）")


def fetch(cfg: dict, job: str = "intent", run=subprocess.run) -> str:
    """結果を取ってきて、形を検査し、Kaggle に出していない行で試験する。入れ替えはしない"""
    job = _job(job)
    status(cfg, job, run=run)
    state = load_state(cfg, job)
    if state.get("status") != "complete":
        raise KaggleError(f"まだ終わっていません（--kaggle status {job}）")
    out = work_dir(cfg, job) / "runs" / datetime.now().strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    kaggle(["kernels", "output", state["kernel"], "-p", str(out), "-o", "-q"], run=run, timeout=600)
    for name, limit in (WAKE_OUTPUT_FILES if job == "wake" else OUTPUT_FILES).items():
        p = out / name
        if not p.is_file() or p.is_symlink():
            raise KaggleError(f"結果に {name} がありません")
        if p.stat().st_size > limit:
            raise KaggleError(f"{name} が大きすぎます")
    if job == "wake":
        return _fetch_wake(cfg, out, state)
    model = intentcore.IntentModel.load(out / "model.json")  # 形が違えば ValueError
    rows = [r for r in intent.read_csv(intent.data_dir(cfg) / "data.csv") if r.get("label") in intentcore.LABELS]
    if not rows:
        raise KaggleError("試験に使う記録がありません（--intent-data で data.csv を作ってから fetch してください）")
    private = [r for r in rows if not intent.outside_ok(r["question"], cfg, r["label"])]
    test, lenient = (private, False) if len(private) >= MIN_TEST else (rows, True)
    acc = intentcore.accuracy(model, [r["question"] for r in test], [r["label"] for r in test])
    need = float(cfg.get("kaggle", {}).get("min_accuracy", 0.8))
    passed = bool(test) and acc >= need
    state["fetched"] = {"dir": str(out), "accuracy": round(acc, 3), "tested": len(test), "lenient": lenient,
                        "passed": passed, "at": _now()}
    save_state(cfg, job, state)
    where = "Kaggle に出した行も含めて試した（甘め）" if lenient else "Kaggle に出していない本物の記録で試した"
    lines = [f"取ってきました：{out}",
             f"試験：{len(test)}件で正解率 {acc:.0%}（{where}。合格は{need:.0%}以上）"]
    lines.append("合格です。--kaggle use intent で入れ替えます" if passed else "不合格なので、入れ替えられません")
    return "\n".join(lines)


def _fetch_wake(cfg: dict, out: Path, state: dict) -> str:
    """探してきた音（hard_neg.npy）を確かめて読み、Mac で見分け役を学んで、取っておいた2割で試す"""
    from . import wakemodel
    hard = wakemodel.load_hard(out / "hard_neg.npy")  # 形が違えば ValueError
    r = wakemodel.train_and_test(cfg, hard, out)
    state["fetched"] = {"dir": str(out), "passed": r["passed"], "recall": r["recall"], "cut_rate": r["cut_rate"],
                        "at": _now()}
    save_state(cfg, "wake", state)
    return f"取ってきました：{out}（探してきた音 {len(hard)}件）\n" + wakemodel.describe(r).replace(
        "--wake-use", "--kaggle use wake（または --wake-use）")


def train_wake_local(cfg: dict) -> int:
    """--wake-train：Kaggle を使わず、Mac にためた分だけで見分け役を学んで試す（探してきた音は使わない）"""
    from . import wakemodel
    out = work_dir(cfg, "wake") / "runs" / ("local-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    try:
        out.mkdir(parents=True)
        r = wakemodel.train_and_test(cfg, None, out)
    except (ValueError, OSError, ImportError) as e:
        print(e)
        return 1
    state = load_state(cfg, "wake")
    state["fetched"] = {"dir": str(out), "passed": r["passed"], "recall": r["recall"], "cut_rate": r["cut_rate"],
                        "at": _now(), "local": True}
    save_state(cfg, "wake", state)
    print(wakemodel.describe(r))
    return 0


def use(cfg: dict, job: str = "intent") -> str:
    job = _job(job)
    f = load_state(cfg, job).get("fetched") or {}
    if job == "wake":
        from . import wakemodel
        if not f.get("passed"):
            raise KaggleError("試験に通った見分け役がありません（--kaggle fetch wake か --wake-train）")
        return wakemodel.use(Path(f["dir"]) / "verifier.json", cfg)
    if not f.get("passed"):
        raise KaggleError("試験に通ったモデルがありません（--kaggle fetch intent）")
    new = Path(f["dir"]) / "model.json"
    intentcore.IntentModel.load(new)  # 取ってきてから変えられていないか、もう一度確かめる
    cur = intent.model_path(cfg)
    old = cur.parent / "old"
    if cur.exists():
        old.mkdir(parents=True, exist_ok=True)
        shutil.copy2(cur, old / f"model-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        for p in sorted(old.glob("model-*.json"))[:-KEEP_OLD]:
            p.unlink()
    cur.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(new, cur)
    return f"入れ替えました（正解率 {f['accuracy']:.0%}）。戻すときは --kaggle rollback intent"


def rollback(cfg: dict, job: str = "intent") -> str:
    if _job(job) == "wake":
        from . import wakemodel
        return wakemodel.rollback(cfg)
    cur = intent.model_path(cfg)
    olds = sorted((cur.parent / "old").glob("model-*.json"))
    if not olds:
        raise KaggleError("戻せる前のモデルがありません")
    intentcore.IntentModel.load(olds[-1])
    shutil.copy2(olds[-1], cur)
    olds[-1].unlink()
    return f"1つ前のモデルに戻しました（{olds[-1].name}）"


def quota_info(run=subprocess.run) -> dict | None:
    """kaggle quota の GPU の行 → {"used": "1.20h", "remaining": "28.80h", "total": "30.00h"}。分からなければ None"""
    text = kaggle(["quota", "--format", "json"], run=run)
    try:
        rows = json.loads(text)
        rows = rows if isinstance(rows, list) else [rows]
        gpu = next(r for r in rows if str(r.get("resource", "")).upper() == "GPU")
        return {k: str(gpu.get(k, "")) for k in ("used", "remaining", "total")}
    except (ValueError, StopIteration, AttributeError):
        return None


def quota(run=subprocess.run) -> str:
    """「GPU：今週 1.20h 使用・残り 28.80h（全部で 30.00h）」"""
    q = quota_info(run=run)
    if not q:
        return "GPU の残りが分かりませんでした"
    return f"GPU：今週 {q['used']} 使用・残り {q['remaining']}（全部で {q['total']}）"


def main(cfg: dict, args: list[str]) -> int:
    """python -m ray --kaggle <run|status|fetch|use|rollback|quota> [intent|wake]"""
    action, job = args[0], (args[1] if len(args) > 1 else "intent")
    actions = {"run": lambda: run_job(cfg, job), "status": lambda: status(cfg, job), "fetch": lambda: fetch(cfg, job),
               "use": lambda: use(cfg, job), "rollback": lambda: rollback(cfg, job), "quota": lambda: quota()}
    if action not in actions:
        print(f"使い方：--kaggle {'|'.join(actions)} [intent|wake]")
        return 2
    try:
        print(actions[action]())
        return 0
    except (KaggleError, ValueError, OSError) as e:
        print(e)
        return 1
