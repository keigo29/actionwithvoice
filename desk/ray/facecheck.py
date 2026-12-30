"""顔チェック：カメラに顔を映して、心拍数を測る（映像脈波・rPPG）。段階 A（2026-12-26）

心臓が打つたびに、顔の細い血管の血の量が少し変わり、肌の色（とくに緑）がごくわずかに動く。それをカメラで拾う。
- 顔を見つけて肌の色を平均するのは、RayIsland の中の画面（ui/face.html・MediaPipe Face Landmarker）。映像は残さず、どこにも送らない
- ここに届くのは、1コマごとの「おでこ・左ほお・右ほおの色の平均」と顔の位置だけ。計算が終わったら捨てる
- 脈の取り出しは POS 法（Wang ほか 2017, Algorithmic Principles of Remote PPG）を論文の式から書いたもの。numpy だけで動く
- 測れたか怪しいときは、数字を出さずに「測れませんでした」と理由を言う
- 残すのは Cmd の Data/face/YYYY-MM-DD.json に、数字だけ（健康の記録。無料枠には渡さない）
医療機器の代わりにはならない。傾向を見るためのもの
"""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from pathlib import Path

import numpy as np

DIR = "Data/face"
FS = 30.0                 # そろえ直す1秒あたりのコマ数
BAND = (0.75, 2.5)        # 心拍とみなす範囲（毎分45〜150）。座って測るので、これより外は使わない
MIN_SEC = 10.0            # 顔がこれだけ続けて映っていれば測れる
LONG_SEC = 29.0           # これより短い映像は、たまたま脈に見える揺れを拾いやすいので、SHORT_SNR と、3か所・全部の窓の一致を求める
MIN_FPS = 12.0
MAX_GAP = 0.5             # これより長く顔が見えなかった所は、つながない
DARK, BRIGHT = 45, 235    # 肌の明るさ（0〜255）の下と上
MAX_MOVE = 0.10           # 1秒の間に顔が動いた幅（顔の幅を 1 として）。中央の値がこれを超えたら測らない
WIN, STEP = 12.0, 2.0     # 心拍が安定しているかを見る窓（秒）
AGREE_BPM = 6.0           # 窓どうし・場所どうしの違いの許す幅
MIN_AGREE = 0.7           # 同じ心拍を示した窓の割合
MIN_SNR = 0.32            # 脈の山（と、その倍の所）に集まった力の割合
SHORT_SNR = 0.55
ROIS = ("おでこ", "左ほお", "右ほお")
WIDTH = 13                # 1コマの数：時刻(ms)・3か所の RGB・顔の中心 x, y・顔の幅

START_RE = re.compile(r"^(?:今日の|今朝の)?(?:顔(?:の)?チェック|顔で(?:体調|心拍)(?:を)?(?:チェック|見て|測って|測定))"
                      r"(?:を)?(?:お願い(?:します)?|開始|スタート|始めて|はじめて|して|する|したい|やって|て)?(?:ください|ね)?[。.!！]?$")
STOP_RE = re.compile(r"^顔(?:の)?チェック(?:を|は)?(?:やめて|やめる|止めて|中止|終わり|終了|キャンセル)(?:ください)?[。.!！]?$")
ASK_RE = re.compile(r"^(?:今日の|今朝の|さっきの|前の|最近の)?顔(?:の)?チェックの(?:結果|記録|心拍(?:数)?)(?:は|を(?:教えて|見せて|読んで)|を?教えて)?(?:ください)?[?？。]?$")
TOPIC_RE = re.compile(r"顔(?:の)?チェック|心拍|脈拍")  # この話は、学習しない段も含めて、無料枠に渡さない

WHY = {
    "short": "顔が映っている時間が足りませんでした。",
    "lost": "顔が続けて映っている時間が足りませんでした。",
    "fps": "カメラの映像が遅すぎました。明るい所で試してください。",
    "dark": "顔が暗く映っています。明かりをつけて試してください。",
    "bright": "顔が明るすぎます。光が直接当たらない向きで試してください。",
    "moved": "顔が動いていました。頭を止めて試してください。",
    "weak": "脈の動きをはっきり取れませんでした。明るい所で、頭を止めて試してください。",
    "camera": "カメラを使えませんでした。マックの設定のプライバシーで、カメラの許可を確かめてください。",
    "model": "顔を見つける準備ができませんでした。",
    "timeout": "上の小さな窓から返事がありませんでした。レイを起動し直して試してください。",
    "bad": "届いた数字が読めませんでした。",
}


class CannotMeasure(Exception):
    """測れなかった。code は WHY の名前"""

    def __init__(self, code: str):
        super().__init__(WHY[code])
        self.code = code


def parse(samples) -> np.ndarray:
    """画面から届いた並びを確かめて、時刻の順の表にする"""
    if not isinstance(samples, list) or len(samples) > 6000:
        raise CannotMeasure("bad")
    if not samples:
        raise CannotMeasure("short")
    try:
        a = np.array(samples, dtype=float)
    except (TypeError, ValueError):
        raise CannotMeasure("bad") from None
    if a.ndim != 2 or a.shape[1] != WIDTH or not np.isfinite(a).all():
        raise CannotMeasure("bad")
    if (a[:, 1:10] < 0).any() or (a[:, 1:10] > 255).any() or (a[:, 12] <= 0).any():
        raise CannotMeasure("bad")
    a = a[np.argsort(a[:, 0], kind="stable")]
    a = a[np.concatenate([[True], np.diff(a[:, 0]) > 0])]
    a[:, 0] = (a[:, 0] - a[0, 0]) / 1000.0
    return a


def pos(rgb: np.ndarray, fs: float = FS) -> np.ndarray:
    """POS 法：RGB の並び（n×3）から脈の波を取り出す。明るさ全体のゆれは打ち消し合う"""
    n, w = len(rgb), int(math.ceil(1.6 * fs))
    out = np.zeros(n)
    for i in range(n - w + 1):
        c = rgb[i:i + w]
        c = c / np.maximum(c.mean(axis=0), 1e-6)
        s1 = c[:, 1] - c[:, 2]
        s2 = c[:, 1] + c[:, 2] - 2 * c[:, 0]
        h = s1 + s1.std() / max(s2.std(), 1e-9) * s2
        out[i:i + w] += h - h.mean()
    return out


def spectrum(x: np.ndarray, fs: float = FS) -> tuple[np.ndarray, np.ndarray]:
    size = max(4096, 1 << math.ceil(math.log2(len(x))))
    p = np.abs(np.fft.rfft((x - x.mean()) * np.hanning(len(x)), size)) ** 2
    return np.fft.rfftfreq(size, 1 / fs), p


def peak(x: np.ndarray, fs: float = FS) -> tuple[float, float]:
    """いちばん強い周期（毎分）と、そこに集まった力の割合（0〜1）"""
    f, p = spectrum(x, fs)
    idx = np.flatnonzero((f >= BAND[0]) & (f <= BAND[1]))
    k = idx[np.argmax(p[idx])]
    near = lambda c: np.abs(f - c) <= 0.12
    total = p[(f >= BAND[0]) & (f <= BAND[1] * 2)].sum()
    if k in (idx[0], idx[-1]) or total <= 0:  # 端にはり付いた山は、脈ではなくゆっくりした揺れ
        return f[k] * 60, 0.0
    a, b, c = p[k - 1], p[k], p[k + 1]
    d = 0.5 * (a - c) / (a - 2 * b + c) if a - 2 * b + c else 0.0
    return float((f[k] + d * (f[1] - f[0])) * 60), float(p[near(f[k]) | near(2 * f[k])].sum() / total)


def analyze(samples, strict: bool = False) -> dict:
    """心拍数を出す。怪しければ CannotMeasure。strict は、長い映像にも短いときの厳しい条件を使う（自動で測るとき）"""
    a = parse(samples)
    t = a[:, 0]
    span = float(t[-1])
    if span < MIN_SEC:
        raise CannotMeasure("short")
    gaps = np.diff(t)
    # いちばん長く、とぎれずに顔が映っていた所だけを使う
    cuts = [0, *(np.flatnonzero(gaps > MAX_GAP) + 1), len(t)]
    i, j = max(zip(cuts, cuts[1:]), key=lambda c: t[c[1] - 1] - t[c[0]])
    a, t = a[i:j], t[i:j]
    seconds = float(t[-1] - t[0])
    if seconds < MIN_SEC:
        raise CannotMeasure("lost")
    fps = (len(t) - 1) / seconds
    if fps < MIN_FPS:
        raise CannotMeasure("fps")
    light = float(np.median(a[:, 1:10]))
    if np.median(a[:, 2:10:3]) < DARK:
        raise CannotMeasure("dark")
    if np.median(a[:, 1:10:3]) > BRIGHT:  # 赤がいちばん先に振り切れる
        raise CannotMeasure("bright")

    grid = np.arange(t[0], t[-1], 1 / FS)
    at = lambda col: np.interp(grid, t, a[:, col])
    width = float(np.median(a[:, 12]))
    lag = int(FS)
    x, y = at(10), at(11)
    move = np.hypot(x[lag:] - x[:-lag], y[lag:] - y[:-lag]) / width
    if np.median(move) > MAX_MOVE:
        raise CannotMeasure("moved")

    waves = [pos(np.stack([at(1 + 3 * r + c) for c in range(3)], axis=1)) for r in range(3)]
    waves = [w / max(w.std(), 1e-9) for w in waves]
    each = [peak(w) for w in waves]
    both = np.sum([w * s for w, (_, s) in zip(waves, each)], axis=0)  # はっきり取れた場所ほど重く足す
    hr, snr = peak(both)
    short = seconds < LONG_SEC
    strict = strict or short
    n = int(min(WIN, seconds * 0.6) * FS)
    step = max(1, (len(both) - n) // 6) if short else int(STEP * FS)
    parts = [peak(both[k:k + n])[0] for k in range(0, len(both) - n + 1, step)]
    agree = float(np.mean([abs(p - hr) <= AGREE_BPM for p in parts]))
    places = sum(abs(h - hr) <= AGREE_BPM for h, _ in each)
    if snr < (SHORT_SNR if strict else MIN_SNR) or agree < (1.0 if strict else MIN_AGREE) or places < (3 if strict else 2):
        raise CannotMeasure("weak")
    return {"hr": int(round(hr)), "quality": round(min(1.0, snr) * agree, 2), "seconds": round(seconds, 1),
            "fps": round(fps, 1), "light": int(round(light))}


# ---------------------------------------------------------------- 記録（Cmd の Data/face/YYYY-MM-DD.json）

def valid(d, day: str) -> bool:
    """書く前と読むときの形の確かめ"""
    if not isinstance(d, dict) or d.get("date") != day or not isinstance(d.get("checks"), list):
        return False
    for c in d["checks"]:
        if not isinstance(c, dict) or type(c.get("hr")) is not int or not 40 <= c["hr"] <= 160:
            return False
        try:
            if dt.datetime.fromisoformat(c["datetime"]).date().isoformat() != day:
                return False
        except (KeyError, TypeError, ValueError):
            return False
    return True


def record(cmd_dir: str | Path, result: dict, now: dt.datetime) -> Path:
    """その日のファイルに1回分を足す。前の中身の形が崩れていたら、上書きせずに ValueError"""
    day = now.date().isoformat()
    path = Path(cmd_dir).expanduser() / DIR / f"{day}.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"date": day, "checks": []}
    if not valid(data, day):
        raise ValueError(f"{path.name} の形が崩れています")
    data["checks"].append({"datetime": now.isoformat(timespec="seconds"), **result})
    if not valid(data, day):
        raise ValueError("書こうとした記録の形が崩れています")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def history(cmd_dir: str | Path, days: int = 30, today: dt.date | None = None) -> list[dict]:
    """これまでの記録（古い順）。形の崩れたファイルは飛ばす"""
    since = ((today or dt.date.today()) - dt.timedelta(days=days - 1)).isoformat()
    out: list[dict] = []
    for f in sorted((Path(cmd_dir).expanduser() / DIR).glob("????-??-??.json")):
        if f.stem < since:
            continue
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if valid(d, f.stem):
            out += d["checks"]
    return out


def last_time(cmd_dir: str | Path, today: dt.date) -> dt.datetime | None:
    """いちばん新しい記録の時刻（自動で測るかを決める）"""
    rows = history(cmd_dir, 3, today)
    return dt.datetime.fromisoformat(rows[-1]["datetime"]) if rows else None


def history_text(cmd_dir: str | Path, days: int = 30, today: dt.date | None = None) -> str:
    rows = history(cmd_dir, days, today)
    return f"顔チェックの心拍数（カメラで測った目安。この{days}日）：" + (
        "、".join(f"{c['datetime'][5:16].replace('T', ' ')} {c['hr']}" for c in rows[-30:]) or "記録なし")


def last_spoken(cmd_dir: str | Path, today: dt.date) -> str:
    """「顔チェックの結果は」への返事（AI は使わない）"""
    rows = history(cmd_dir, 90, today)
    if not rows:
        return "顔チェックの記録は、まだありません。"
    c = rows[-1]
    at = dt.datetime.fromisoformat(c["datetime"])
    when = "今日" if at.date() == today else f"{at.month}月{at.day}日"
    return f"いちばん新しい顔チェックは、{when}の{at.hour}時{at.minute}分です。心拍数は{c['hr']}くらいでした。"


def spoken(result: dict) -> str:
    return f"心拍数は{result['hr']}くらいです。記録しました。"


def failed(code: str) -> str:
    return "測れませんでした。" + WHY.get(code, WHY["bad"])
