"""タイマーのアラーム：鳴った時刻から、止めるまで（いちばん長くて max_sec 秒）アラームの音をくり返す

- 止め方：画面の「アラームを止める」、声の「止めて」「ストップ」「わかった」など（app.py）、新しいアラーム
- 鳴っている間は、画面の状態に alarm（id・名前）を入れる。画面は「時間です」の表示を残し、輪をゆっくり点滅させる
- 音は sfx の alarm（afplay）。効果音を切っている・鳴らせないときも、画面の表示だけは出す
"""

from __future__ import annotations

import re
import threading
import time
from typing import Callable

# 鳴っている間の「止めて」。短い言い方だけ（「止めてから考えて」のような頼みは取らない）
STOP_RE = re.compile(r"^(?:レイ[、\s]*)?(?:アラーム|タイマー)?(?:を)?(?:止めて|とめて|止めた|ストップ|すとっぷ|止まれ|やめて|消して|わかった|分かった|オッケー|OK|はい)"
                     r"(?:ください)?[。！!]?$", re.I)


class Alarm:
    def __init__(self, get_sfx: Callable[[], object], hub=None, max_sec: float = 60.0, gap: float = 0.5,
                 clock: Callable[[], float] = time.monotonic, volume: float | None = None):
        self.get_sfx = get_sfx
        self.hub = hub
        self.max_sec = max_sec
        self.gap = gap
        self.clock = clock
        self.volume = volume
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self.proc = None
        self.ringing: dict | None = None  # 鳴っているタイマー（id・label）

    @property
    def active(self) -> bool:
        return self.ringing is not None

    def start(self, tid: str, label: str = "") -> None:
        self.stop()
        with self.lock:
            self.stop_ev = threading.Event()
            self.ringing = {"id": tid, "label": label}
            ev = self.stop_ev
        self._show(self.ringing)
        threading.Thread(target=self._loop, args=(ev,), daemon=True).start()

    def stop(self) -> bool:
        """止める。鳴っていたら True"""
        with self.lock:
            was = self.ringing is not None
            self.stop_ev.set()
            proc, self.proc, self.ringing = self.proc, None, None
        if proc is not None:
            try:
                proc.terminate()
            except Exception:  # noqa: BLE001 もう終わっている
                pass
        if was:
            self._show(None)
        return was

    def _loop(self, ev: threading.Event) -> None:
        t0, proc = self.clock(), None
        while not ev.is_set() and self.clock() - t0 < self.max_sec:
            sfx = self.get_sfx()
            starter = getattr(sfx, "start", None)
            proc = starter("alarm", self.volume) if starter else None
            with self.lock:
                if ev.is_set():
                    break
                self.proc = proc
            if proc is not None:
                try:
                    proc.wait(timeout=10)
                except Exception:  # noqa: BLE001
                    pass
            ev.wait(self.gap if proc is not None else 1.0)
        with self.lock:
            if ev is not self.stop_ev or ev.is_set():
                if proc is not None and ev.is_set():
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                return
            self.ringing, self.proc = None, None  # 長く鳴りすぎた：自分で止まる
        self._show(None)

    def _show(self, ringing: dict | None) -> None:
        if self.hub is not None:
            try:
                self.hub.set(alarm=ringing)
            except Exception:  # noqa: BLE001 画面が無くても鳴らす
                pass
