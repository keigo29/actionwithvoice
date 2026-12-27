"""空耳から学び直す（段階1：集める・しきい値の提案。Mac の中だけ。2026-12-14）

ウェイクワードが反応したときの様子を、Mac の ~/.ray/wake/ にためる。Mac の外（Kaggle など）には出さない。
- 空耳（neg）：Whisper の聞き直しで呼び名ではなかった／反応した直後に「呼んでないよ」と言われた／
  前にひと息が無くて止め、Whisper でも呼び名ではなかった
- 本物の呼びかけ（pos）：聞き直しを通った／ひと息が無くて止めたが、Whisper では呼び名だった（why = no_pause）
- 聞き直しで止めてから10秒以内に呼び直されて通ったら、止めたほうは「たぶん聞き間違い」（unsure）にして数えない
- 残すもの：時刻・種類・点数（反応した瞬間と、その直後の一番高い点）・聞き直しの文字。
  openWakeWord の特徴の数字（16×96。段階2で学び直すときに使う）は、取れたときだけ features/ に置く。
  生の音は keep_audio = true のときだけ audio/ に keep_days 日（既定7）置く
- 1日に、種類ごと daily_max 件（既定30）まで（テレビの同じ番組の音ばかりたまらないように）

しきい値の提案（report）：空耳と本物の呼びかけの点数が分かれていれば、本物を1件も逃さずに空耳を減らせる
しきい値を探して勧める。変えるのは、持ち主が「はい」と言ったとき（--wake-apply でも）だけ。前の値に戻せる
"""

from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path

from .audio import save_wav

FIELDS = ("id", "at", "kind", "why", "score", "peak", "text", "features", "audio")
RECALL_SEC = 10      # 止めてからこの秒数以内に呼び直されて通ったら、止めたほうは聞き間違いとみなす
NOT_CALLED_SEC = 60  # 「呼んでないよ」で空耳にするのは、この秒数以内に通った呼びかけだけ
MIN_EACH = 10        # しきい値を勧めるのに要る件数（空耳・本物それぞれ）
MARGIN = 0.05        # 本物の呼びかけのいちばん低い点から、これだけ下にしきい値を置く
STEP = 0.05
MAX_THRESHOLD = 0.95
KEEP_ROWS_DAYS = 365
LOCK = threading.Lock()


def home(cfg: dict) -> Path:
    from .chats import ray_home

    return ray_home(cfg) / "wake"


# ------------------------------------------------------------ ためる
class Samples:
    def __init__(self, cfg: dict, clock=time.time):
        self.cfg = cfg
        self.clock = clock

    @property
    def w(self) -> dict:
        return self.cfg.get("wake", {})

    def add(self, kind: str, why: str, score: float, peak: float | None = None, text: str = "",
            features=None, audio: bytes | None = None, at: float | None = None) -> dict | None:
        """1件足す（at は反応した時刻）。1日の上限を超えたら足さない（None）"""
        if not self.w.get("collect", True):
            return None
        now = self.clock() if at is None else at
        d = home(self.cfg)
        with LOCK:
            rows = [r for r in load(self.cfg) if now - r["at"] <= KEEP_ROWS_DAYS * 86400]
            today = datetime.fromtimestamp(now).date().isoformat()
            same = sum(1 for r in rows if r["kind"] == kind and _day(r["at"]) == today)
            if same >= int(self.w.get("daily_max", 30)):
                return None
            if kind == "pos":  # 止めた直後に呼び直された：止めたほうは聞き間違いだったかもしれない
                for r in reversed(rows):
                    if now - r["at"] > RECALL_SEC:
                        break
                    if r["kind"] == "neg" and r["why"].startswith("whisper"):
                        r["kind"] = "unsure"
            sid = datetime.fromtimestamp(now).strftime("%Y%m%d-%H%M%S-") + f"{int(now * 1000) % 1000:03d}"
            row = {"id": sid, "at": now, "kind": kind, "why": why, "score": round(float(score), 3),
                   "peak": round(float(peak if peak is not None else score), 3), "text": text[:80],
                   "features": _save_features(d, sid, features), "audio": ""}
            if audio and self.w.get("keep_audio", False):
                (d / "audio").mkdir(parents=True, exist_ok=True)
                save_wav(d / "audio" / f"{sid}.wav", audio)
                row["audio"] = f"audio/{sid}.wav"
            rows.append(row)
            _purge_audio(d, rows, now, float(self.w.get("keep_days", 7)))
            save(self.cfg, rows)
        return row


def _day(at: float) -> str:
    return datetime.fromtimestamp(at).date().isoformat()


def _save_features(d: Path, sid: str, features) -> str:
    """openWakeWord の特徴（16×96 の数字）を .npy で（pickle は使わない）。取れなければ ""（会話は止めない）"""
    if features is None:
        return ""
    try:
        import numpy as np

        arr = np.asarray(features, dtype=np.float32)
        if arr.size == 0 or arr.shape[-1] != 96:
            return ""
        (d / "features").mkdir(parents=True, exist_ok=True)
        np.save(d / "features" / f"{sid}.npy", arr.reshape(-1, 96).astype(np.float16), allow_pickle=False)
        return f"features/{sid}.npy"
    except Exception:  # noqa: BLE001
        return ""


def _purge_audio(d: Path, rows: list[dict], now: float, keep_days: float) -> None:
    """生の音は keep_days 日で消す（特徴の数字と記録は残す）"""
    for r in rows:
        if r.get("audio") and now - r["at"] > keep_days * 86400:
            (d / r["audio"]).unlink(missing_ok=True)
            r["audio"] = ""


def load(cfg: dict) -> list[dict]:
    p = home(cfg) / "samples.jsonl"
    rows = []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if isinstance(r, dict) and isinstance(r.get("at"), (int, float)) and r.get("kind") in ("pos", "neg", "unsure"):
            rows.append({k: r.get(k, "") for k in FIELDS} | {"at": float(r["at"])})
    return rows


def save(cfg: dict, rows: list[dict]) -> None:
    d = home(cfg)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "samples.jsonl.tmp"
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    tmp.replace(d / "samples.jsonl")


def not_called(cfg: dict, now: float | None = None) -> bool:
    """「呼んでないよ」：直前（60秒以内）に通った呼びかけを空耳にする。そういう呼びかけが無ければ False"""
    now = time.time() if now is None else now
    with LOCK:
        rows = load(cfg)
        for r in reversed(rows):
            if now - r["at"] > NOT_CALLED_SEC:
                break
            if r["kind"] == "pos":
                r["kind"], r["why"] = "neg", "said_not_called"
                save(cfg, rows)
                return True
    return False


# ------------------------------------------------------------ しきい値の提案
def suggest(rows: list[dict], current: float) -> dict:
    """{"pos", "neg", "threshold"（勧める値。無ければ None）, "removed"（減る空耳の件数）, "blocked"（ひと息で止めた本物）}"""
    pos = [r["peak"] for r in rows if r["kind"] == "pos" and r["why"] != "no_pause" and r["peak"] != ""]
    neg = [r["peak"] for r in rows if r["kind"] == "neg" and r["why"] not in ("no_pause", "verifier") and r["peak"] != ""
           and r["peak"] >= current]  # いまのしきい値でも反応する空耳だけ（前に上げて止まったものは数えない）
    blocked = sum(1 for r in rows if r["kind"] == "pos" and r["why"] == "no_pause")
    out = {"pos": len(pos), "neg": len(neg), "threshold": None, "removed": 0, "blocked": blocked}
    if len(pos) < MIN_EACH or len(neg) < MIN_EACH:
        return out
    top = min(min(pos) - MARGIN, MAX_THRESHOLD)
    best, removed = None, 0
    t = round(current + STEP, 2)
    while t <= top + 1e-9:
        n = sum(1 for s in neg if s < t)
        if n > removed:
            best, removed = t, n
        t = round(t + STEP, 2)
    if best is not None and removed >= max(1, len(neg) // 5):  # 空耳が2割以上減るときだけ勧める
        out["threshold"], out["removed"] = best, removed
    return out


def report(cfg: dict, days: int = 30, now: float | None = None) -> str:
    now = time.time() if now is None else now
    rows = [r for r in load(cfg) if now - r["at"] <= days * 86400]
    current = float(cfg["wake"]["threshold"])
    if not rows:
        return (f"直近{days}日に、ためた記録がありません。[wake] collect = true（既定）で、"
                "ウェイクワードで呼ぶとたまります")
    kinds = {k: [r for r in rows if r["kind"] == k] for k in ("pos", "neg", "unsure")}
    whys: dict[str, int] = {}
    for r in kinds["neg"]:
        key = WHY_NAMES.get(r["why"].split(":")[0], r["why"])
        whys[key] = whys.get(key, 0) + 1
    s = suggest(rows, current)
    lines = [f"直近{days}日：本物の呼びかけ {len(kinds['pos'])}件・空耳 {len(kinds['neg'])}件・"
             f"たぶん聞き間違い {len(kinds['unsure'])}件（数えない）"]
    if whys:
        lines.append("空耳のわけ：" + "・".join(f"{k} {n}件" for k, n in sorted(whys.items(), key=lambda x: -x[1])))
    lines.append(f"いまのしきい値：{current:g}" + (f"（前は {saved(cfg).get('prev')}）" if saved(cfg).get("prev") else ""))
    lines.append(_hist(kinds["pos"], kinds["neg"]))
    if s["threshold"]:
        lines.append(f"→ しきい値を {s['threshold']:g} にすると、空耳が {s['neg']}件中 {s['removed']}件 消え、"
                     f"本物の呼びかけ {s['pos']}件は1件も逃しません。変えるなら python -m ray --wake-apply")
    elif s["pos"] < MIN_EACH or s["neg"] < MIN_EACH:
        lines.append(f"→ しきい値を勧めるには、本物の呼びかけと空耳が{MIN_EACH}件ずつ要ります（いま {s['pos']}件・{s['neg']}件）")
    else:
        lines.append("→ しきい値を上げても、本物の呼びかけを逃さずに空耳は減らせません（段階2：学び直しの出番）")
    if s["blocked"] >= 3:
        lines.append(f"→ 前にひと息が無くて止めた本物の呼びかけが {s['blocked']}件あります。"
                     "[wake] quiet_before を小さく（0.2 など）すると通りやすくなります")
    return "\n".join(lines)


WHY_NAMES = {"whisper": "聞き直しで違った", "said_not_called": "「呼んでない」と言われた", "no_pause": "前にひと息が無かった",
             "verifier": "見分け役が止めた"}


def _hist(pos: list[dict], neg: list[dict]) -> str:
    """点数の分かれ方（0.5〜1.0 を 0.1 ずつ）"""
    rows = ["点数   本物  空耳"]
    for lo in (0.5, 0.6, 0.7, 0.8, 0.9):
        hi = lo + 0.1
        p = sum(1 for r in pos if r["peak"] != "" and lo <= r["peak"] < hi + (1e-9 if lo == 0.9 else 0))
        n = sum(1 for r in neg if r["peak"] != "" and lo <= r["peak"] < hi + (1e-9 if lo == 0.9 else 0))
        rows.append(f"{lo:.1f}台  {p:>4}  {n:>4}")
    return "\n".join(rows)


# ------------------------------------------------------------ しきい値を変える・戻す
def saved(cfg: dict) -> dict:
    try:
        d = json.loads((home(cfg) / "settings.json").read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def use_saved(cfg: dict) -> None:
    """起動したとき：前に変えたしきい値があれば使う（config.toml より優先。--wake-reset で config.toml の値に戻す）"""
    t = saved(cfg).get("threshold")
    if isinstance(t, (int, float)) and 0 < t < 1:
        cfg["wake"]["threshold"] = float(t)


def apply(cfg: dict, threshold: float) -> None:
    """しきい値を変える（動いているウェイクワードにもすぐ効く。cfg["wake"] を同じものとして見ているため）"""
    if not 0 < threshold < 1:
        raise ValueError("しきい値は 0 と 1 の間です")
    s = saved(cfg)
    prev = s.get("threshold", cfg["wake"]["threshold"])
    d = home(cfg)
    d.mkdir(parents=True, exist_ok=True)
    (d / "settings.json").write_text(json.dumps({"threshold": threshold, "prev": prev,
                                                 "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
    cfg["wake"]["threshold"] = threshold


def reset(cfg: dict, original: float) -> None:
    (home(cfg) / "settings.json").unlink(missing_ok=True)
    cfg["wake"]["threshold"] = original


# ------------------------------------------------------------ 声で
NOT_CALLED_RE = re.compile(r"^(?:いや|違う|ちがう|今の|いまの|今のは|いまのは)?[、,\s]*(?:は)?呼んで(?:ない|いない|ません)")
REPORT_RE = re.compile(r"空耳.{0,8}(?:どれくらい|何回|何件|多い|どう|教えて)")
TUNE_RE = re.compile(r"(?:呼び名|ウェイクワード)の感度(?:を)?(?:下げ|調整|直し)|空耳(?:を)?減らして")
# Ray 自身の呼び名をたずねる言葉。ウェブで調べて「アレクサやOKグーグル」と答えていた（2026-12-26）
# 「例の」は「レイの」の聞き違い。「ウェイクワードとは」「ウェイクワードって何」だけなら、言葉の意味かもしれないので受けない
_WAKE_WORD = r"(?:ウェイクワード|ウエイクワード|呼び名|起動ワード)"
ASK_NAME_RE = re.compile(
    rf"^(?:(?:今|いま|現在|君|きみ|あなた|お前|レイ|れい|例|ray|設定)(?:の|は)?[、\s]*){{1,2}}{_WAKE_WORD}(?:は|って|を)?[、\s]*(?:(?:何|なん|なに|どれ|教え).{{0,8}})?$"
    rf"|^{_WAKE_WORD}(?:は|を)[、\s]*(?:(?:何|なん|なに|どれ|教え).{{0,8}})?$"
    r"|^(?:君|きみ|あなた|お前|レイ|れい|ray)?(?:の(?:こと|事))?(?:は|を)?[、\s]*(?:何|なん)て呼(?:べば|んだら)(?:いい|起き|反応).{0,5}$", re.I)
BUILTIN_SAY = {"hey_jarvis": "ヘイ、ジャービス", "alexa": "アレクサ", "hey_mycroft": "ヘイ、マイクロフト", "hey_rhasspy": "ヘイ、ラスピー"}
YES_RE = re.compile(r"^(?:はい|うん|お願い|おねがい|お願いします|いいよ|オッケー|ok|どうぞ)[。！!]?$", re.I)
CONFIRM_SEC = 60


def call_words(cfg: dict) -> list[str]:
    """Ray を呼ぶ言葉（設定から）。内蔵の呼び名か、confirm_hint に「。」で区切って書いたもの。無ければ names"""
    w = cfg.get("wake", {})
    if w.get("model") in BUILTIN_SAY:
        return [BUILTIN_SAY[w["model"]]]
    words = [x.strip() for x in str(w.get("confirm_hint") or "").split("。") if x.strip()]
    return words or list(w.get("names") or [])[:1]


class WakeVoice:
    """「呼んでないよ」「空耳どれくらい？」「空耳を減らして」→「はい」。Claude は呼ばない"""

    def __init__(self, cfg: dict, clock=time.time):
        self.cfg = cfg
        self.clock = clock
        self.pending: tuple[float, float] | None = None  # (勧めたしきい値, 期限)

    def handle(self, text: str) -> str | None:
        t = text.strip()
        on = self.cfg.get("wake", {}).get("enabled")
        if ASK_NAME_RE.match(t.rstrip("。.？?！! ")):
            words = call_words(self.cfg)
            if on and words:
                return "私を呼ぶ言葉は、" + "か、".join(f"「{x}」" for x in words) + "です。"
            if not on:
                return "今は、呼び名では呼べない設定です。話すキーを押している間に話してください。"
        if not on:
            return None
        if self.pending:
            (th, until), self.pending = self.pending, None
            if self.clock() < until and YES_RE.match(t):
                apply(self.cfg, th)
                return f"呼び名のしきい値を{th:g}にしました。戻すときは、ターミナルで ray の --wake-reset を使ってください。"
        if NOT_CALLED_RE.search(t):
            if not_called(self.cfg, self.clock()):
                return "失礼しました。今の音は空耳として覚えておきます。"
            return None
        if REPORT_RE.search(t) or TUNE_RE.search(t):
            s = suggest(load(self.cfg), float(self.cfg["wake"]["threshold"]))
            head = f"記録では、本物の呼びかけが{s['pos']}件、空耳が{s['neg']}件です。"
            if s["threshold"]:
                self.pending = (s["threshold"], self.clock() + CONFIRM_SEC)
                return (head + f"しきい値を{s['threshold']:g}に上げると、本物の呼びかけを逃さずに、空耳が{s['removed']}件減ります。"
                        "変えてよければ「はい」と言ってください。")
            if s["pos"] < MIN_EACH or s["neg"] < MIN_EACH:
                return head + f"しきい値を決めるには、それぞれ{MIN_EACH}件ずつ要ります。もう少し使ってからにしましょう。"
            return head + "しきい値を上げると本物の呼びかけまで逃すので、今は変えないほうがよさそうです。"
        return None

