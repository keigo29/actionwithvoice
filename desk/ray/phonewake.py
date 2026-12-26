"""iPhone の Ray の画面（PWA）でも、呼び名で呼べるようにする（2026-12-21）

画面を開いている間だけ、iPhone がマイクの音（16kHz・モノラル・16ビット）を少しずつ送ってくる（POST /api/wake）。
ここでは、机の Ray と同じ WakeListener（openWakeWord ＋ Whisper の聞き直し）にその音を流す。
呼ばれたら、続けて話した頼みを、iPhone の「押して話す」と同じ道（RemoteRay.audio）で答える。

- 音は Mac の中だけで使う（外には送らない）。空耳の記録（wakelog）にはためない（机のマイクと音の質がちがうため）
- 画面を閉じる・裏に回すと音が途切れる。途切れたら静かな音を少し足して、聞き取りの途中なら終わらせる
"""

from __future__ import annotations

import threading
import time

from .wake import FRAME

GAP_SEC = 0.6     # これだけ音が届かなければ、途切れたとみなす
PAD_FRAMES = 30   # 途切れたとき足す静かな音のコマ数（約2.4秒。聞き取りの途中なら、黙ったとみなされて終わる）
KEEP_BYTES = 16000 * 2 * 4  # ためておく上限（4秒）。遅れて届いた分が多すぎたら、古いほうを捨てる


class PhoneStream:
    """WakeListener._loop が読むマイクの代わり。iPhone から届いた音を、届いた順に 80ms ずつ渡す"""

    def __init__(self, clock=time.monotonic):
        self.buf = bytearray()
        self.cond = threading.Condition()
        self.clock = clock
        self.last = 0.0
        self.pad = 0
        self.closed = False

    def feed(self, data: bytes) -> None:
        with self.cond:
            self.buf += data
            if len(self.buf) > KEEP_BYTES:
                del self.buf[:len(self.buf) - KEEP_BYTES]
            self.last = self.clock()
            self.pad = PAD_FRAMES
            self.cond.notify_all()

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def read(self, frames: int) -> tuple[bytes, bool]:
        need = frames * 2
        with self.cond:
            while len(self.buf) < need:
                if self.closed:
                    return bytes(need), False
                if self.pad > 0 and self.clock() - self.last >= GAP_SEC:
                    self.pad -= 1
                    return bytes(need), False  # 途切れた：静かな音
                self.cond.wait(0.2)
            data = bytes(self.buf[:need])
            del self.buf[:need]
            return data, False


class PhoneWake:
    """iPhone の音で呼び名を聞く係。feed に届いた音を渡す"""

    def __init__(self, cfg: dict, assistant, on_audio, listener_cls=None):
        if listener_cls is None:
            from .wake import WakeListener as listener_cls
        # 空耳の記録は机のマイクの分だけ（iPhone の音はためない）
        wcfg = {**cfg, "wake": {**cfg["wake"], "collect": False}}
        self.stream = PhoneStream()
        self.listener = listener_cls(wcfg, on_wake=lambda: assistant.interrupt(sound=False), on_audio=on_audio,
                                     is_busy=assistant.busy.is_set,
                                     on_cue=assistant.wake_cue, on_cancel=assistant.wake_cancel)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self) -> None:
        try:
            self.listener._loop(self.stream)
        except Exception as e:  # noqa: BLE001
            print(f"iPhone の呼び名の聞き取りが止まりました：{e}")

    def feed(self, data: bytes) -> None:
        self.stream.feed(data)

    def stop(self) -> None:
        self.listener.stop()
        self.stream.close()


def start(cfg: dict, assistant, on_audio) -> PhoneWake | None:
    """設定で使えるときだけ始める。始められなければ None（押して話すは、いままでどおり使える）"""
    w = cfg["wake"]
    if not (w.get("enabled") and w.get("model") and cfg["server"].get("phone_wake", True)):
        return None
    try:
        wake = PhoneWake(cfg, assistant, on_audio)
    except Exception as e:  # noqa: BLE001
        print(f"iPhone の画面では呼び名を使えません：{e}")
        return None
    print("iPhone の Ray の画面を開いている間は、呼び名で呼べます")
    return wake
