"""ウェイクワード（openWakeWord・手元で動くので無料）。呼ばれたら、黙るまで聞き取って渡す

空耳を減らす2つの確かめ（2026-12-14）。「レイ」のような短い呼び名は、「冷蔵庫」「きれい」の中にも同じ音があるため
- 前のひと息（quiet_before）：名前を呼ぶときは「……レイ」と前に間がある。文の途中の「レイ」には間が無いので、呼ばれたとはみなさない
- Whisper の聞き直し（confirm）：反応した瞬間の音を手元の Whisper で文字にし、呼び名で始まっていなければ黙って戻る
  聞き直しの間も、そのあとの声は録り続けるので、「レイ、明日の天気」と続けて話してもよい。音は Mac の外に出ない

空耳から学び直す（段階1。wakelog.py）：反応したときの点数・聞き直しの結果・特徴の数字を Mac の中にためる。
点数は、反応したコマと、そのあと PEAK_FRAMES コマの一番高い点（しきい値を上げたときに通るかを見るため）

段階2（wakemodel.py）：見分け役（~/.ray/wake/verifier.json）があれば、反応したときの特徴を見せ、空耳と言われたら黙って戻る。
見分け役が無い・読めない・特徴が取れないときは、いままでどおり
"""

from __future__ import annotations

import array
import re
import tempfile
import threading
import time
import unicodedata
from collections import deque
from pathlib import Path
from typing import Callable

from . import wakelog, wakemodel
from .audio import RATE, SilenceDetector, rms, save_wav

FRAME = 1280  # 80ms。openWakeWord がこの長さで判定する
FRAME_SEC = FRAME / RATE
QUIET_FLOOR = 300   # これより小さい音は、まわりの音によらず「静か」
QUIET_RATIO = 0.25  # 呼び名のいちばん大きい音の 1/4 以下（約 -12dB）も「静か」。テレビがついていても、呼ぶ声のほうが大きければ通る
PEAK_FRAMES = 6     # 反応したあと、この数のコマ（約0.5秒）も点数を見て、一番高い点を残す
CHECK_WAIT = 5.0    # 聞き取りが終わっても聞き直しの答えが無いとき、待つ上限（秒）。過ぎたら呼ばれたとみなす

# 呼び名の前に付けてよい言葉（「ヘイ、レイ」「ねえレイ」）
CALL_PREFIXES = ("ヘイ", "へい", "hey", "ねえ", "ねぇ", "オーケー", "おーけー", "オッケー", "おっけー", "ok", "okay")
# Whisper が「レイ」1語を漢字やひらがなで書いたもの。文の頭に単独であるときだけ呼び名とみなす（「例えば」「きれい」は違う）
ALONE_NAMES = ("れい", "零", "礼", "霊", "例", "麗", "玲", "令")
_KANA_OR_LATIN = re.compile(r"[ァ-ヺーa-z]")
_PUNCT = "、。，．,.!?！？・…「」『』 　"
WAKE_AFTER = ("起き", "おき")  # 「れい起きて」：呼び名のあとに続いてよい言葉（2026-12-16）
# 「オーケーレイ」を Whisper が聞きちがえた形（「OK らえ」2026-12-17）。オーケーなどのすぐあとに、これだけがあるときに限る
OK_PREFIXES = ("オーケー", "おーけー", "オッケー", "おっけー", "ok", "okay")
NEAR_NAMES = re.compile(r"(?:[られラレ][いぇえーイエェ]?|re[iy]?|ra[iye]?|la[iy]|le[iy]?)")


def is_builtin(model: str) -> bool:
    """openWakeWord に最初から入っている呼び名（hey_jarvis など）か。ファイルの道筋なら False"""
    return bool(model) and "/" not in model and not model.endswith((".onnx", ".tflite"))


def quiet_before(levels: list[float], quiet_sec: float, word_sec: float, frame_sec: float = FRAME_SEC) -> bool:
    """呼ばれる前にひと息あったか。levels は古い順の音の大きさで、最後が反応したコマ

    呼び名は word_sec 以内に言い終わる前提で、最後の word_sec＋quiet_sec の中に、quiet_sec 続く静かなところがあれば通す。
    「静か」は、呼び名の大きさの 1/4 以下か QUIET_FLOOR 以下。マイクを開いたばかりで足りない分は静かだったとみなす。
    """
    if quiet_sec <= 0:
        return True
    need = max(1, round(quiet_sec / frame_sec))
    word = max(1, round(word_sec / frame_sec))
    levels = list(levels)
    limit = max(QUIET_FLOOR, max(levels[-word:], default=0.0) * QUIET_RATIO)
    window = levels[-(word + need):]
    window = [0.0] * (word + need - len(window)) + window
    run = 0
    for level in window:
        run = run + 1 if level <= limit else 0
        if run >= need:
            return True
    return False


def heard_name(text: str, names: list[str]) -> bool:
    """Whisper が書いた文字に、呼び名が1語として入っているか（「レイアウト」「プレイ」「array」の一部は数えない）"""
    t = unicodedata.normalize("NFKC", text).lower().strip(_PUNCT)
    if not t:
        return False
    for name in names:
        n = unicodedata.normalize("NFKC", name).lower()
        if not n:
            continue
        start = 0
        while (i := t.find(n, start)) >= 0:
            start = i + 1
            before, after = t[:i].rstrip(_PUNCT), t[i + len(n):]
            if after and _KANA_OR_LATIN.match(after):
                continue
            if before and _KANA_OR_LATIN.match(before[-1]) and not before.endswith(CALL_PREFIXES):
                continue
            return True
    bare = t.lstrip(_PUNCT)
    for prefix in ("",) + CALL_PREFIXES:  # 「オーケーれい」も
        if not bare.startswith(prefix):
            continue
        body = bare[len(prefix):].lstrip(_PUNCT)
        for name in ALONE_NAMES:
            if body.startswith(name):
                rest = body[len(name):].lstrip(_PUNCT) if prefix else body[len(name):]
                if not rest or rest[0] in _PUNCT or rest.startswith(WAKE_AFTER):
                    return True
        if prefix in OK_PREFIXES and NEAR_NAMES.fullmatch(body.rstrip(_PUNCT)):
            return True
    return False


def _plain(text: str) -> str:
    return "".join(ch for ch in unicodedata.normalize("NFKC", text).lower() if ch not in _PUNCT)


def is_phrase(text: str, hint: str) -> bool:
    """聞いた文字が、ヒントの呼び名（「。」区切り）のどれかそのものか。「レイを挙げて」のように続きがあれば違う"""
    t = _plain(text)
    return bool(t) and any(t == _plain(p) for p in hint.split("。") if _plain(p))


CALL_ONLY_MAX = 7  # これより長い文は、呼び名だけとはみなさない（「オーケーレイ、天気は」は頼みごと）


def only_call(text: str, names: list[str], hint: str = "") -> bool:
    """聞き取った文が呼び名だけか（言い直した「オーケーレイ」「オフケレイ」「レイ、起きて」）。頼みごとが続いていれば False"""
    t = _plain(text)
    if not t or len(t) > CALL_ONLY_MAX:
        return False
    if (hint and is_phrase(text, hint)) or heard_name(text, names) and len(t) <= 6:
        return True
    # 早口の言い直しは Whisper が崩して書く：オーケー＋短い音、レイ・起きてを含む短い文
    return t.startswith(OK_PREFIXES) or any(k in t for k in ("れい", "レイ", "起きて", "おきて", "ray"))


class Check:
    """反応したときの聞き直し1回分。clip は反応したところまでの音、need はそのあと何コマ足してから聞き直すか"""

    def __init__(self, clip: bytes, need: int):
        self.clip = clip
        self.need = need
        self.started = False
        self.ok = True  # 聞き直せなかったときは、呼ばれたとみなす
        self.failed = False  # 聞き直しそのものができなかった（ためない）
        self.text = ""
        self.done = threading.Event()


class WakeListener:
    def __init__(self, cfg: dict, on_wake: Callable[[], None], on_audio: Callable[[bytes], None],
                 is_busy: Callable[[], bool], tap=None, transcribe=None,
                 on_cue: Callable[[], None] | None = None, on_cancel: Callable[[], None] | None = None):
        w = cfg["wake"]
        if not w["model"]:
            raise RuntimeError("wake.model にウェイクワードのモデルを指定してください（README 参照）")
        from openwakeword.model import Model  # 使うときだけ読み込む

        if is_builtin(w["model"]):
            from openwakeword.utils import download_models
            download_models([w["model"]])  # 最初の1回だけ取ってくる（数MB）
        # tflite は Mac の Python で入らないことが多いので、.tflite のファイルを指したときだけ使う
        framework = "tflite" if w["model"].endswith(".tflite") else "onnx"
        self.model = Model(wakeword_models=[w["model"]], inference_framework=framework)
        wakelog.use_saved(cfg)  # 前に変えたしきい値（--wake-apply・「空耳を減らして」）
        self.samples = wakelog.Samples(cfg) if w.get("collect", True) else None
        self.verifier = wakemodel.Active(cfg)
        self.cfg = w
        self.full_cfg = cfg
        self.on_wake = on_wake
        # on_cue：反応したらすぐ鳴らす合図。聞き直しは2秒ほどかかり、その間に言い直した呼び名がお願いになっていた（2026-12-21）。
        # on_cancel：聞き直して呼び名ではなかったとき、合図を取り消す
        self.on_cue = on_cue
        self.on_cancel = on_cancel
        self.on_audio = on_audio
        self.is_busy = is_busy
        self.stop_flag = threading.Event()
        self.tap = tap  # audio.TapRecorder：キーを押している間の録音にも、このマイクの音を渡す
        self.transcribe = transcribe
        # 内蔵の英語の呼び名（hey_jarvis など）は、names の「レイ」と合わないので聞き直さない
        self.confirm = bool(w.get("confirm")) and not is_builtin(w["model"])
        if w.get("confirm") and not self.confirm:
            print("内蔵の呼び名なので、Whisper での聞き直しはしません")

    def run(self) -> None:
        import sounddevice as sd

        try:
            with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=FRAME) as stream:
                if self.tap is not None:
                    self.tap.alive = True
                self._loop(stream)
        finally:
            if self.tap is not None:
                self.tap.alive = False

    def _score(self, data: bytes) -> float:
        import numpy as np

        scores = self.model.predict(np.frombuffer(data, dtype=np.int16))
        return max(scores.values(), default=0)

    def _features(self):
        """反応した瞬間に openWakeWord が見ていた特徴（16×96）。取れなければ None"""
        try:
            return self.model.preprocessor.get_features(16)
        except Exception:  # noqa: BLE001
            return None

    def _keep(self, hit: dict | None, kind: str, why: str, text: str = "") -> None:
        """空耳・本物の呼びかけを1件ためる（wakelog）。ためられなくても、ウェイクワードは止めない"""
        samples = getattr(self, "samples", None)
        if samples is None or hit is None:
            return
        try:
            samples.add(kind, why, hit["score"], hit["peak"], text=text, features=hit["features"],
                        audio=hit["clip"], at=hit["at"])
        except Exception as e:  # noqa: BLE001
            print(f"（ウェイクワード：記録をためられませんでした：{e}）")

    def _loop(self, stream) -> None:
        w = self.cfg
        quiet_sec, word_sec = float(w.get("quiet_before", 0)), float(w.get("word_sec", 1.2))
        keep = max(1, round((quiet_sec + word_sec) / FRAME_SEC)) + 1
        levels: deque[float] = deque(maxlen=keep)  # 直前の音の大きさ（前のひと息を見る）
        recent: deque[bytes] = deque(maxlen=keep)  # 直前の音（聞き直しに渡す）
        confirm = getattr(self, "confirm", False)
        after = max(0, round(float(w.get("confirm_after", 0.3)) / FRAME_SEC))
        capturing = None
        check: Check | None = None
        hit: dict | None = None  # 反応したときの様子（点数・特徴・音。wakelog にためる）
        peak_left = 0
        buf: list[bytes] = []
        while not self.stop_flag.is_set():
            data, _ = stream.read(FRAME)
            data = bytes(data)
            if self.tap is not None and self.tap.recording:
                self.tap.feed(data)  # キーを押している間は、ウェイクワードを聞かずに録音へ
                if capturing is not None or buf or check is not None:
                    capturing, buf, check, hit = None, [], None, None  # 呼ばれたあとの聞き取りの途中でキーが押された：キーのほうを使う
                    self.model.reset()
                continue
            level = rms(array.array("h", data))
            levels.append(level)
            recent.append(data)
            if capturing is not None:
                buf.append(data)
                if hit is not None and peak_left > 0:
                    peak_left -= 1
                    hit["peak"] = max(hit["peak"], self._score(data))
                if check is not None:
                    if not check.started and len(buf) >= check.need:
                        self._start_check(check, b"".join(buf[:check.need]))
                    if check.done.is_set():
                        if not check.ok:
                            self._keep(hit, "neg", "whisper", check.text)
                            capturing, buf, check, hit = None, [], None, None  # 呼び名ではなかった：黙って戻る
                            self.model.reset()
                            self._cancel()
                            continue
                        if hit is not None and not check.failed:
                            hit["why"] = "whisper"
                        self.on_wake()
                        check = None
                if capturing.feed(level):
                    audio = b"".join(buf)
                    ok = True
                    if check is not None:  # 聞き取りが先に終わった：聞き直しの答えを待つ
                        if not check.started:
                            self._start_check(check, audio)
                        check.done.wait(CHECK_WAIT)
                        ok = check.ok
                        if ok:
                            if hit is not None and not check.failed:
                                hit["why"] = "whisper"
                            self.on_wake()
                        else:
                            self._keep(hit, "neg", "whisper", check.text)
                            hit = None
                            self._cancel()
                    if ok and hit is not None and hit["why"]:
                        self._keep(hit, "pos", hit["why"])
                    capturing, buf, check, hit = None, [], None, None
                    self.model.reset()
                    if ok:
                        self.on_audio(audio)
                continue
            if self.is_busy():
                continue
            score = self._score(data)
            if score >= w["threshold"]:
                clip = b"".join(recent)
                found = {"at": time.time(), "score": score, "peak": score, "features": self._features(),
                         "clip": clip, "why": "" if confirm else "nocheck"}
                if not quiet_before(levels, quiet_sec, word_sec):
                    print("（ウェイクワード：前にひと息が無いので、呼ばれたとはみなしません）")
                    if confirm and getattr(self, "samples", None) is not None:
                        self._check_later(found)  # 本当に呼んでいたかを、裏で Whisper に聞いてからためる
                    self.model.reset()
                    continue
                verifier = getattr(self, "verifier", None)
                if verifier is not None and verifier.says_no(found["features"]):
                    print("（ウェイクワード：見分け役が空耳と判断したので、呼ばれたとはみなしません）")
                    self._keep(found, "neg", "verifier")  # 学びには使わない（自分の判断で自分を学ばない）
                    self.model.reset()
                    continue
                capturing = SilenceDetector(FRAME_SEC, silence_sec=w["silence_sec"], max_sec=w["max_sec"])
                hit, peak_left = found, PEAK_FRAMES
                buf = []
                if getattr(self, "on_cue", None) is not None:
                    self.on_cue()  # 合図はすぐ。聞き直しで違ったら _cancel で取り消す
                if confirm:
                    check = Check(b"".join(recent), after)  # 呼んだ音は聞き直してから知らせる。その間も録り続ける
                else:
                    self.on_wake()

    def _cancel(self) -> None:
        if getattr(self, "on_cancel", None) is not None and getattr(self, "on_cue", None) is not None:
            self.on_cancel()

    def _check_later(self, found: dict) -> None:
        """ひと息が無くて止めた音：呼び名だったら「止めた本物の呼びかけ」、違えば空耳としてためる"""
        def work():
            check = Check(found["clip"], 0)
            self._run_check(check, found["clip"])
            if not check.failed:
                self._keep(found, "pos" if check.ok else "neg", "no_pause", check.text)
        threading.Thread(target=work, daemon=True).start()

    def _start_check(self, check: Check, tail: bytes) -> None:
        check.started = True
        threading.Thread(target=self._run_check, args=(check, check.clip + tail), daemon=True).start()

    def _run_check(self, check: Check, frames: bytes) -> None:
        try:
            full = getattr(self, "full_cfg", {}) or {}
            # ヒントの言葉（stt.prompt）は渡さない。ヒントに引っぱられて、雑音を「レイ」と書くことがあるため
            cfg = {**full, "stt": {**full.get("stt", {}), "prompt": "", "drop_unsure": False}}  # 呼び名の確かめは短いので、自信の低さで捨てない
            transcribe = getattr(self, "transcribe", None)
            if transcribe is None:
                from .stt import transcribe
            with tempfile.TemporaryDirectory() as d:
                wav = save_wav(Path(d) / "wake.wav", frames)
                check.text = transcribe(wav, cfg)
                check.ok = heard_name(check.text, self.cfg.get("names") or ["レイ", "Ray"])
                hint = self.cfg.get("confirm_hint", "")
                if not check.ok and hint and check.text.strip():
                    # 早口の「オケレイ」は、ヒント無しだと「お気に入り」「で起きて」になる（2026-12-17）。
                    # 何か話していたときだけ、呼び名をヒントにもう一度聞く。雑音はヒントがあると呼び名に化けるので、1回目が空なら聞かない
                    again = transcribe(wav, {**cfg, "stt": {**cfg["stt"], "prompt": hint}})
                    if is_phrase(again, hint):
                        check.text, check.ok = f"{check.text} → {again}", True
            if not check.ok:
                print(f"（ウェイクワード：聞き直すと「{check.text}」だったので、呼ばれたとはみなしません）")
        except Exception as e:  # noqa: BLE001  聞き直せなくても、呼ばれたことにする（呼んでも反応しないよりよい）
            check.failed = True
            print(f"ウェイクワードの聞き直しができませんでした：{e}")
        finally:
            check.done.set()

    def stop(self) -> None:
        self.stop_flag.set()
