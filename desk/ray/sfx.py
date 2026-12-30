"""効果音：ホログラムの画面のような、短く柔らかい電子音を、その場で合成して鳴らす

音はファイルを持たず、Python だけで作る（numpy などは使わない）。一度作った音は
一時フォルダに取っておき、次の起動からはそれを使う。鳴らすのは macOS の afplay。
（画面の Web Audio で鳴らさないのは、一度も押していない画面の音を Safari が止めるため）

決まり（2026-12-30。前は、画面が変わるたびに、声に重ねて同じ「開く」音を鳴らしていた）：
  - 状態は言葉と画面で伝える。音は、始まり・終わり・失敗などの大事な出来事だけ。場面が進むだけなら無音
  - 0.12〜0.25 秒（起動と終了だけ長い）。声よりずっと小さく
  - ホログラムの画面らしさ：丸い基本の音に、ガラスのような倍音（3〜8kHz）・薄い空気・短い残響を重ねる（_holo）。
    どれも主役にしない。パネルの音は、パネルの出る側から中央へ動く
  - 声が出ている間は鳴らさない（talking）。音が鳴り終わるまで、声は待つ（left を speech.Speaker が見る）
  - 同じ出来事は、音色をそろえて高さと長さだけ変えた VARIANTS 個から、前と違うものを選ぶ

  boot   起動：低い音が広がる          quit   終了：起動の音がすぼまる
  listen 聞き取り開始                  open   返事の最初のパネルが出る
  lock   自分で選んだパネルへ移る      mark   同じパネルの中で、光らせる所が変わる
  tick   表・年表・手順の現在の行が進む  ask    深掘りの候補・知らせ・確認
  done   完了                          error  失敗
  close・ack は iPhone の画面が使う（机の Ray では鳴らさない）。ack は記録の入り切りのキーの返事にも使う
  alarm  タイマーのアラーム（気づいてもらう音なので、上の決まりの外）
"""

from __future__ import annotations

import datetime as dt
import math
import random
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path

RATE = 44100
VERSION = 13  # 音の作り方を変えたら上げる（取っておいた音を作り直す）
PITCH = 0.5  # 音の高さの倍率。0.5 が下の「音」に書いた高さ（1 で1オクターブ上）。config の sfx.pitch で変えられる
_pitch = PITCH
VARIANTS = 3
TAU = 2 * math.pi


# ---------------------------------------------------------------- 部品

def _n(dur: float) -> int:
    return max(1, int(dur * RATE))


def _env(n: int, attack: float, curve: float = 4.0) -> list[float]:
    """立ち上がり（秒）と、指数で消えていくカーブ"""
    a = max(1, int(attack * RATE))
    out = []
    for i in range(n):
        if i < a:
            out.append(i / a)
        else:
            t = (i - a) / max(1, n - a)
            out.append(math.exp(-curve * t) * (1 - t))
    return out


def _hz(f: float, fixed: bool) -> float:
    return f if fixed else f * _pitch / PITCH


def _fm(dur, carrier, ratio=1.41, index=3.0, attack=0.002, curve=5.0, amp=1.0, index_decay=4.0,
        glide=1.0, fixed=False, trem=0.0, trem_depth=0.0) -> list[float]:
    """FM 合成。ratio が整数でないと、金属やガラスのような、この世のものでない響きになる。
    index は明るさ（倍音の多さ）で、時間とともに暗くなる"""
    n = _n(dur)
    c0 = _hz(carrier, fixed)
    env = _env(n, attack, curve)
    pc = pm = 0.0
    out = []
    for i in range(n):
        t = i / max(1, n - 1)
        c = c0 * glide ** t
        pm += TAU * c * ratio / RATE
        pc += TAU * c / RATE
        idx = index * math.exp(-index_decay * t)
        v = math.sin(pc + idx * math.sin(pm))
        if trem:
            v *= 1 - trem_depth * (0.5 + 0.5 * math.sin(TAU * trem * i / RATE))
        out.append(v * env[i] * amp)
    return out


def _mix(dst: list[float], src: list[float], at: float = 0.0, gain: float = 1.0) -> None:
    s = int(at * RATE)
    need = s + len(src)
    if need > len(dst):
        dst.extend([0.0] * (need - len(dst)))
    for i, v in enumerate(src):
        dst[s + i] += v * gain


def _comb(x, d, fb, damp):
    buf, out, idx, lp = [0.0] * d, [], 0, 0.0
    for v in x:
        y = buf[idx]
        lp = y * (1 - damp) + lp * damp
        buf[idx] = v + lp * fb
        idx = (idx + 1) % d
        out.append(y)
    return out


def _allpass(x, d, g=0.5):
    buf, out, idx = [0.0] * d, [], 0
    for v in x:
        b = buf[idx]
        y = -v + b
        buf[idx] = v + b * g
        idx = (idx + 1) % d
        out.append(y)
    return out


def _reverb(x: list[float], size: float = 0.8, spread: int = 0) -> list[float]:
    """小さなリバーブ（4つのくし形フィルター＋2つのオールパス）。空間に投影された広がり"""
    combs = [1116, 1188, 1277, 1356]
    acc = [0.0] * len(x)
    for d in combs:
        for i, v in enumerate(_comb(x, d + spread, 0.70 + 0.12 * size, 0.3)):
            acc[i] += v * 0.25
    for d in (556, 441):
        acc = _allpass(acc, d + spread)
    return acc


def _space(mono: list[float], tail: float, delay=0.11, feedback=0.35, wet=0.25, verb=0.25,
           size=0.8) -> tuple[list[float], list[float]]:
    """左右に跳ねるディレイと、左右で少し違うリバーブ"""
    mono = mono + [0.0] * _n(tail)
    d = _n(delay)
    left, right = list(mono), list(mono)
    bl, br = [0.0] * len(mono), [0.0] * len(mono)
    for i in range(len(mono)):
        if i >= d:
            bl[i] = mono[i - d] + br[i - d] * feedback
            br[i] = bl[i - d] * feedback
        left[i] += bl[i] * wet
        right[i] += br[i] * wet * 1.3
    if verb:
        rl, rr = _reverb(mono, size), _reverb(mono, size, spread=23)
        for i in range(len(mono)):
            left[i] += rl[i] * verb
            right[i] += rr[i] * verb
    return left, right


def _write(path: Path, left: list[float], right: list[float], peak_db: float = -3.0) -> Path:
    peak = max(1e-9, max(max(abs(v) for v in left), max(abs(v) for v in right)))
    g = 10 ** (peak_db / 20) / peak
    fade = _n(0.02)  # 最後のプツッを防ぐ
    n = len(left)
    frames = bytearray()
    for i in range(n):
        f = min(1.0, (n - i) / fade)
        frames += struct.pack("<hh", int(left[i] * g * f * 32767), int(right[i] * g * f * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(frames))
    return path


def _lowpass(src: list[float], cutoff: float) -> list[float]:
    """高いところを削って、輪郭をやわらげる（1次のローパス）"""
    a = math.exp(-TAU * cutoff / RATE)
    y, out = 0.0, []
    for v in src:
        y = (1 - a) * v + a * y
        out.append(y)
    return out


def _swell(n: int, attack: float, curve: float = 3.0) -> list[float]:
    """ふくらんで、なめらかに消える形（立ち上がりも丸い）"""
    a = max(1, _n(attack))
    out = []
    for i in range(n):
        if i < a:
            out.append(0.5 - 0.5 * math.cos(math.pi * i / a))  # 丸い立ち上がり
        else:
            t = (i - a) / max(1, n - a)
            out.append(math.exp(-curve * t) * (1 - t) ** 0.5)
    return out


def _soft(dur: float, f0: float, f1: float | None = None, attack: float = 0.025, curve: float = 3.0, warm: float = 0.15) -> list[float]:
    """丸い電子音：ほぼ正弦波に、1オクターブ上を少しだけ（warm）。立ち上がりも丸い"""
    n = _n(dur)
    a, b = _hz(f0, False), _hz(f0 if f1 is None else f1, False)
    env, ph, out = _swell(n, attack, curve), 0.0, []
    for i in range(n):
        ph += TAU * a * (b / a) ** (i / max(1, n - 1)) / RATE
        out.append((math.sin(ph) + warm * math.sin(2 * ph)) * env[i])
    return out


def _seq(*parts: tuple) -> list[float]:
    """(始まりの秒, 大きさ, 音) を重ねる"""
    out: list[float] = []
    for at, gain, src in parts:
        _mix(out, src, at, gain)
    return out


def _air(dur: float, f0: float, f1: float, attack: float = 0.05, curve: float = 2.5, seed: int = 0) -> list[float]:
    """空気の層：ノイズを、f0→f1 に動く帯だけ通す。大きさは 1 にそろえる（薄さは、重ねるときの倍率で決める）"""
    rnd, n, low, band, out = random.Random(seed), _n(dur), 0.0, 0.0, []
    a, b, env = _hz(f0, False), _hz(f1, False), _swell(n, attack, curve)
    for i in range(n):
        w = 2 * math.sin(math.pi * min(a * (b / a) ** (i / max(1, n - 1)), RATE / 7) / RATE)
        low += w * band
        band += w * (rnd.uniform(-1, 1) - low - band / 1.4)
        out.append(band * env[i])
    top = max(map(abs, out)) or 1.0
    return [v / top for v in out]


def _glass(dur: float, f: float, attack: float = 0.02, curve: float = 4.0) -> list[float]:
    """倍音の層：基本の音の上に、3〜8kHz のガラスのような薄い音。少しずれた比で濁らせ、光の粒のようにちらつかせる"""
    n, base = _n(dur), _hz(f, False)
    while base < 3000:
        base *= 2  # 何オクターブ上でも、基本の音とにごらない高さ
    parts = [(h, g) for h, g in ((base, 1.0), (base * 1.503, 0.5), (base * 2.01, 0.25)) if 3000 <= h <= 8000]
    env, out = _swell(n, attack, curve), []
    for i in range(n):
        t = i / RATE
        v = sum(g * math.sin(TAU * h * t) * (0.7 + 0.3 * math.sin(TAU * (23 + 8 * m) * t)) for m, (h, g) in enumerate(parts))
        out.append(v * env[i] / 1.75)
    return out


def _pan(src: list[float], a: float, b: float, dur: float) -> tuple[list[float], list[float]]:
    """a から b へ、dur 秒で動かす（-1 が左、1 が右）"""
    n, left, right = _n(dur), [], []
    for i, v in enumerate(src):
        u = min(1.0, i / n)
        p = (a + (b - a) * u * u * (3 - 2 * u) + 1) * math.pi / 4
        left.append(v * math.cos(p) * 1.414)
        right.append(v * math.sin(p) * 1.414)
    return left, right


def _holo(base: list[float], total: float, glass: list[float] = (), air: tuple | None = None, side: str = "", wide: float = 0.5,
          room: float = 0.3, close_in: bool = False) -> tuple[list[float], list[float]]:
    """基本の音に、倍音・空気・残響を重ねて、左右に動かす。total 秒で、残響まで消える
    side：left・right はそこから中央へ、空はまん中から左右（wide まで）へ広がる。close_in なら、広がった所から中央へ集まる"""
    move = total * 0.7
    base, layer = _lowpass(base, 2200), [v * GLASS for v in glass]
    if side:
        a = -0.85 if side == "left" else 0.85
        if air:
            _mix(layer, _air(*air), 0, AIR)
        tracks = [_pan(base, a * 0.6, 0, move), _pan(layer, a, 0, move)]
    else:
        ends = (wide, 0.0) if close_in else (0.0, wide)
        tracks = [(base, base)]
        for sign in (-1, 1):  # 左右で別のノイズにして、広がりを出す
            half = [v * 0.6 for v in layer]
            if air:
                _mix(half, _air(*air, seed=1 + sign), 0, AIR * 0.7)
            tracks.append(_pan(half, sign * ends[0], sign * ends[1], move))
    n = _n(total)
    sums: tuple[list[float], list[float]] = ([0.0] * n, [0.0] * n)
    for t in tracks:
        for ch in (0, 1):
            _mix(sums[ch], t[ch])
    dry = [(a + b) / 2 for a, b in zip(sums[0][:n], sums[1])]  # 残響は中央に置く（始まった側に残ると、中央へ動いて聞こえない）
    out = []
    for ch in (0, 1):
        x = sums[ch][:n]
        if room:  # 短いはね返り（13〜41 ミリ秒）と、小さな残響。左右で時間をずらす
            for ms, g in ((13, 0.5), (23, 0.4), (41, 0.3)) if ch == 0 else ((17, 0.5), (29, 0.4), (37, 0.3)):
                d = _n(ms / 1000)
                for i in range(d, n):
                    x[i] += dry[i - d] * g * room
            for i, v in enumerate(_reverb(dry, 0.5, spread=23 * ch)):
                x[i] += v * room
        k = _n(min(0.12, total * 0.4))  # 終わりへ向けて、なめらかに消す
        for i in range(n - k, n):
            x[i] *= 0.5 + 0.5 * math.cos(math.pi * (i - (n - k)) / k)
        out.append(x)
    return out[0], out[1]


GLASS, AIR = 0.16, 0.26  # 基本の音を 1 としたときの、倍音と空気の大きさ。上げると耳につく


# ---------------------------------------------------------------- 音（k：高さの倍率、d：長さの倍率。変化をつけるため）
# 0.12〜0.25 秒は、残響が消えるまでの長さ。そのぶん、基本の音は短くしてある

def boot(k=1.0, d=1.0, side=""):
    """低い音から、5度・オクターブ・その上へ広がり、空気が左右に開いて、最後に光の粒が残る"""
    base = _seq(*((at * d, g, _soft((1.2 - at) * d, f * k * .97, f * k, attack=0.25, curve=2.5, warm=0.25))
                  for at, g, f in ((0.0, 1.0, 131), (0.15, 0.7, 196), (0.32, 0.5, 262), (0.5, 0.3, 392))))
    glass = _seq((0.45 * d, 1.6, _glass(0.75 * d, 392 * k, attack=0.25, curve=3)))
    return _holo(base, 1.35 * d, glass, (1.25 * d, 350 * k, 2600 * k, 0.55, 2.5), wide=0.95, room=0.45)


def quit_(k=1.0, d=1.0, side=""):
    """起動の逆：広がっていた空気と音が、低い1つの音に集まる"""
    base = _seq(*((0.0, g, _soft(ln * d, f * k, end * k, attack=0.06, curve=2.5, warm=0.25))
                  for ln, g, f, end in ((0.4, 0.3, 392, 262), (0.55, 0.5, 262, 196), (0.7, 0.7, 196, 131), (0.8, 1.0, 131, 98))))
    return _holo(base, 0.95 * d, _glass(0.4 * d, 392 * k, attack=0.05), (0.75 * d, 2400 * k, 300 * k, 0.12, 2.5), wide=0.95, room=0.4, close_in=True)


def listen(k=1.0, d=1.0, side=""):
    base = _seq((0, 0.8, _soft(0.07 * d, 523 * k)), (0.045 * d, 1.0, _soft(0.09 * d, 659 * k)))
    return _holo(base, 0.2 * d, _seq((0.045 * d, 0.7, _glass(0.09 * d, 659 * k))), (0.12 * d, 900 * k, 1800 * k), room=0.25)


def open_(k=1.0, d=1.0, side=""):
    """薄い風が通り、光の粒を残す"""
    return _holo([v * 0.7 for v in _soft(0.15 * d, 330 * k, 494 * k, attack=0.045)], 0.23 * d,
                 _seq((0.04 * d, 1.2, _glass(0.13 * d, 494 * k, attack=0.03))), (0.19 * d, 700 * k, 2800 * k, 0.07), side, wide=0.9, room=0.4)


def close(k=1.0, d=1.0, side=""):
    return _holo([v * 0.7 for v in _soft(0.13 * d, 494 * k, 330 * k, attack=0.03)], 0.2 * d,
                 _glass(0.09 * d, 494 * k), (0.15 * d, 2400 * k, 600 * k, 0.04), side, wide=0.8, room=0.3, close_in=True)


def lock(k=1.0, d=1.0, side=""):
    base = _seq((0, 0.6, _soft(0.055 * d, 330 * k)), (0.045 * d, 1.0, _soft(0.08 * d, 440 * k, curve=5)))
    return _holo(base, 0.22 * d, _seq((0.045 * d, 1.0, _glass(0.1 * d, 440 * k))), (0.1 * d, 1600 * k, 800 * k, 0.03), side, room=0.45)


def mark(k=1.0, d=1.0, side=""):
    """小さなガラス：基本の音を引っこめて、倍音を前に"""
    return _holo([v * 0.6 for v in _soft(0.1 * d, 698 * k, curve=5, warm=0.05)], 0.18 * d, _seq((0, 1.8, _glass(0.13 * d, 698 * k, curve=5))), room=0.35)


def tick(k=1.0, d=1.0, side=""):
    """目盛りを刻む：短い粒を3つ"""
    at = tuple(enumerate((0.5, 0.7, 1.0)))
    return _holo(_seq(*((i * 0.04 * d, g, _soft(0.045 * d, 587 * k, attack=0.022, curve=5)) for i, g in at)), 0.19 * d,
                 _seq(*((i * 0.04 * d, g, _glass(0.045 * d, 587 * k)) for i, g in at)), room=0.25)


def ask(k=1.0, d=1.0, side=""):
    base = _seq((0, 1.0, _soft(0.17 * d, 440 * k, attack=0.045)), (0.03 * d, 0.6, _soft(0.14 * d, 659 * k, attack=0.045)))
    return _holo(base, 0.23 * d, _seq((0.03 * d, 0.7, _glass(0.14 * d, 659 * k, attack=0.04))), (0.16 * d, 800 * k, 1500 * k, 0.06), room=0.35)


def done(k=1.0, d=1.0, side=""):
    base = _seq((0, 0.7, _soft(0.07 * d, 523 * k)), (0.045 * d, 0.8, _soft(0.07 * d, 659 * k)), (0.09 * d, 1.0, _soft(0.085 * d, 784 * k)))
    return _holo(base, 0.23 * d, _seq((0.09 * d, 1.0, _glass(0.11 * d, 784 * k))), (0.15 * d, 1000 * k, 2600 * k, 0.06), wide=0.7, room=0.35)


def error(k=1.0, d=1.0, side=""):
    """低い2音。倍音と残響は弱く、空気は付けない（はっきり聞こえるように）"""
    base = _seq((0, 1.0, _soft(0.095 * d, 247 * k, warm=0.4)), (0.09 * d, 1.0, _soft(0.115 * d, 196 * k, 185 * k, warm=0.4)))
    return _holo(base, 0.22 * d, [v * 0.4 for v in _glass(0.06 * d, 247 * k, curve=6)], room=0.1)


def ack(k=1.0, d=1.0, side=""):
    return _holo(_soft(0.11 * d, 587 * k, curve=4), 0.18 * d, _glass(0.09 * d, 587 * k), room=0.25)


def alarm() -> list[float]:
    """タイマーのアラーム：ガラスのような2つの高い音を2回。くり返して鳴らす（alarm.py）。高さは pitch で変えない"""
    out: list[float] = []
    for at in (0.0, 0.32):
        _mix(out, _fm(0.14, 1320, ratio=2.0, index=1.2, attack=0.004, curve=5.0, amp=0.9, fixed=True), at, 1.0)
        _mix(out, _fm(0.2, 1760, ratio=2.0, index=1.2, attack=0.004, curve=4.0, amp=0.9, fixed=True), at + 0.14, 1.0)
    return out


SOUNDS = {"boot": boot, "quit": quit_, "listen": listen, "open": open_, "close": close, "lock": lock, "mark": mark,
          "tick": tick, "ask": ask, "done": done, "error": error, "ack": ack, "alarm": alarm}
NAMES = tuple(SOUNDS)
PEAK_DB = {"boot": -11.0, "quit": -13.0, "mark": -20.0, "tick": -20.0, "lock": -18.0, "error": -14.0, "alarm": -4.0}
PEAK = -16.0  # 上に無い音。声（VOICEVOX は -3 くらい）より、ずっと小さく
VARY = ((1.0, 1.0), (1.0595, 0.92), (0.9439, 1.08))  # (高さ, 長さ)。半音ずつ。大きく変えると、同じ出来事に聞こえなくなる
ALWAYS = ("listen", "boot", "quit")  # 押した・呼んだ返事と、始まり・終わり：声を止めた直後でも鳴らす
GAP = 1.0  # 前の音から、この秒数は次を鳴らさない（完了→パネルが開く、などが続けて鳴らないように）
TAIL = 0.1  # afplay が鳴り始めるまでの遅れ


SIDED = {"open": ("", "left", "right"), "lock": ("", "left", "right")}  # 動く向きのある音。空は、まん中から広がる


def files(name: str, side: str = "") -> list[str]:
    """音のファイルの名前。1つ目は「名前.wav」（iPhone はこれを取りに来る）。向きのある音は「名前-left.wav」など"""
    name += f"-{side}" if side and side in SIDED.get(name, ()) else ""
    return [name] + ([] if name == "alarm" else [f"{name}-{i}" for i in range(2, VARIANTS + 1)])


ALL = tuple(f for n in SOUNDS for side in SIDED.get(n, ("",)) for f in files(n, side))


def render(folder: Path, pitch: float = PITCH, paths: dict[str, Path] | None = None) -> dict[str, Path]:
    """全部の音を folder に WAV で書く（もうあるものは作らない）。pitch は音の高さの倍率。paths には、できた音から順に入れる（起動の音が先）"""
    global _pitch
    _pitch = pitch
    folder.mkdir(parents=True, exist_ok=True)
    paths = {} if paths is None else paths
    for name, make in SOUNDS.items():
        for side in SIDED.get(name, ("",)):
            for f, (k, d) in zip(files(name, side), VARY):
                p = folder / f"{f}.wav"
                if p.exists():  # 前に作った音
                    paths[f] = p
                    continue
                left, right = _space(make(), 0.2, wet=0.05, verb=0.08) if name == "alarm" else make(k, d, side)
                made = _write(p.with_suffix(".tmp"), left, right, peak_db=PEAK_DB.get(name, PEAK))
                paths[f] = made.replace(p)  # 書きかけの音を、次の起動で使わないように
    return paths


def night_span(text: str) -> tuple[dt.time, dt.time] | None:
    """「22:00-07:00」→ 始まりと終わり。空・読めない形なら None（夜だけ小さくするのをやめる）"""
    try:
        a, b = (dt.time.fromisoformat(x.strip().zfill(5)) for x in str(text).split("-"))
        return a, b
    except ValueError:
        return None


class Sfx:
    """効果音を鳴らす。afplay が無い（Mac 以外）ときや、切ってあるときは何もしない"""

    def __init__(self, cfg: dict, popen=subprocess.Popen, which=shutil.which, folder: Path | None = None,
                 now=dt.datetime.now, clock=time.monotonic):
        c = cfg.get("sfx", {})
        self.enabled = bool(c.get("enabled", True)) and bool(which("afplay"))
        self.volume = float(c.get("volume", 0.5))
        self.night, self.night_volume = night_span(c.get("night", "")), float(c.get("night_volume", 0.25))
        self.now, self.clock = now, clock
        self.talking = lambda: False  # 声が出ているか（__main__ が Speaker をつなぐ）
        self.until, self.used = -1e9, {}  # いまの音が終わる時刻・出来事ごとに前に使った音
        self.pitch = float(c.get("pitch", PITCH))
        self.popen = popen
        self.paths: dict[str, Path] = {}
        self.ready = threading.Event()
        if self.enabled:
            self.folder = folder or Path(tempfile.gettempdir()) / f"ray-sfx-v{VERSION}-p{self.pitch:g}"
            threading.Thread(target=self._prepare, args=(self.folder,), daemon=True).start()

    def _prepare(self, folder: Path) -> None:
        try:
            self.paths = {}
            render(folder, self.pitch, self.paths)
        except Exception as e:  # 効果音が作れなくても、会話は止めない
            print(f"効果音を作れませんでした：{e}")
        finally:
            self.ready.set()

    def level(self) -> float:
        """いまの音量。夜の間は night_volume（ふだんの音量より大きくはしない）"""
        if self.night:
            (a, b), t = self.night, self.now().time()
            if (a <= t < b) if a <= b else (t >= a or t < b):
                return min(self.volume, self.night_volume)
        return self.volume

    def left(self) -> float:
        """いまの音が鳴り終わるまでの秒数。声は、これを待ってから話し始める"""
        return max(0.0, self.until - self.clock())

    def play(self, name: str, wait: float = 0.0, side: str = "") -> None:
        """side：音が動き始める側（left・right）。空なら、まん中から広がる"""
        if not self.enabled or self.level() <= 0:
            return
        if name not in ALWAYS and (self.talking() or self.clock() < self.until + GAP):  # 声にも、前の音にも重ねない
            return
        if wait:
            self.ready.wait(wait)
        some = [f for f in files(name, side) if f in self.paths] if name in SOUNDS else []
        if not some:
            return
        pick = random.choice([f for f in some if f != self.used.get(name)] or some)
        self.used[name], p = pick, self.paths[pick]
        print(f"（音：{name}）")  # 何の音がいつ鳴ったかを、ログで確かめられるように（2026-12-27）
        if p.exists():
            with wave.open(str(p)) as w:
                self.until = self.clock() + w.getnframes() / w.getframerate() + TAIL
            self._afplay(p)
        elif self.ready.is_set():
            # 起動中に一時フォルダの音が消えた：裏で作り直してから鳴らす（会話は待たせない）
            self.ready.clear()
            threading.Thread(target=self._restore, args=(pick,), daemon=True).start()

    def _restore(self, name: str) -> None:
        self._prepare(self.folder)
        p = self.paths.get(name)
        if p and p.exists():
            self._afplay(p)

    def _afplay(self, p: Path, volume: float | None = None):
        return self.popen(["afplay", "-v", f"{self.level() if volume is None else volume:g}", str(p)],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def start(self, name: str, volume: float | None = None):
        """鳴らして、止められるようにプロセスを返す（アラーム用）。鳴らせなければ None"""
        if not self.enabled:
            return None
        self.ready.wait(5)
        p = self.paths.get(name)
        return self._afplay(p, volume) if p and p.exists() else None
