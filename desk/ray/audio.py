"""マイクの録音（押している間）と、黙ったら止める判定"""

from __future__ import annotations

import collections
import math
import threading
import time
import wave
from pathlib import Path

RATE = 16000  # Whisper も openWakeWord も 16kHz・モノラル
MIN_SEC = 0.4
STOP_WAIT = 2.0  # マイクを止めるのを待つ上限（秒）  # これより短い録音は押し間違いとして捨てる


def rms(samples) -> float:
    """int16 の並び → 音の大きさ（0〜32768）"""
    n = len(samples)
    if n == 0:
        return 0.0
    return math.sqrt(sum(float(x) * float(x) for x in samples) / n)


FLOOR_AFTER = 0.5  # これだけ聞いたら、周りの音の大きさで境目を上げる（秒）
FLOOR_RATIO = 3.0  # 周りの音の何倍から「話している」とみなすか


class SilenceDetector:
    """話し始めたあと、silence_sec 黙ったら終わり。max_sec で打ち切り。話さないまま wait_sec で諦める"""

    def __init__(self, frame_sec: float, threshold: float = 500, silence_sec: float = 1.2,
                 max_sec: float = 15, wait_sec: float = 5):
        self.frame_sec = frame_sec
        self.threshold = threshold
        self.silence_sec = silence_sec
        self.max_sec = max_sec
        self.wait_sec = wait_sec
        self.elapsed = 0.0
        self.quiet = 0.0
        self.spoke = False
        # 周りの音の大きさ：直近2秒でいちばん小さいコマ（話の切れ目か、部屋の雑音）。
        # 雑音が threshold を超える部屋では、黙っても「話している」が続き、max_sec（15秒）まで録っていた。
        # その長い雑音を Whisper が7〜13秒かけて文字にしていた（2026-12-21）。雑音の FLOOR_RATIO 倍までは、黙っているとみなす
        self.levels: collections.deque = collections.deque(maxlen=max(1, round(2.0 / frame_sec)))

    def level_bar(self) -> float:
        """今の「話している」の境目。最初の FLOOR_AFTER 秒は threshold のまま（すぐ話し始めても切らない）"""
        if self.elapsed < FLOOR_AFTER or not self.levels:
            return self.threshold
        return max(self.threshold, min(self.levels) * FLOOR_RATIO)

    def feed(self, level: float) -> bool:
        """1コマ分の音の大きさを入れる。終わりなら True"""
        self.elapsed += self.frame_sec
        if level >= 1:  # 立ち上がりの無音（0）は、部屋の音に数えない
            self.levels.append(level)
        if level >= self.level_bar():
            self.spoke = True
            self.quiet = 0.0
        else:
            self.quiet += self.frame_sec
        if self.elapsed >= self.max_sec:
            return True
        if not self.spoke:
            return self.elapsed >= self.wait_sec
        return self.quiet >= self.silence_sec


def save_wav(path: str | Path, frames: bytes) -> Path:
    path = Path(path)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(frames)
    return path


def duration(frames: bytes) -> float:
    return len(frames) / 2 / RATE


def listen_once(wait_sec: float = 10, silence_sec: float = 1.2, max_sec: float = 15, should_stop=lambda: False,
                threshold: float = 500, on_part=None, part_sec: float = 0.7) -> bytes:
    """ボタンなしで聞く。wait_sec のあいだ話し始めなければ、空を返す。話したら、黙るまで録って返す
    on_part：話している途中の、ここまでの音を part_sec ごとに渡す（操作モードが、話し終わる前から動くため）"""
    import array

    import sounddevice as sd

    frame = 1280
    det = SilenceDetector(frame / RATE, threshold=threshold, silence_sec=silence_sec, max_sec=max_sec, wait_sec=wait_sec)
    buf: list[bytes] = []
    since = 0
    with sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", blocksize=frame) as stream:
        while not should_stop():
            data, _ = stream.read(frame)
            data = bytes(data)
            buf.append(data)
            if det.feed(rms(array.array("h", data))):
                break
            since += 1
            if on_part and det.spoke and since * frame / RATE >= part_sec:
                since = 0
                on_part(b"".join(buf))
        else:
            return b""
    return b"".join(buf) if det.spoke else b""


class Recorder:
    """start() から stop() までの音をためる（プッシュトゥトーク用）"""

    def __init__(self):
        import sounddevice as sd  # Mac でだけ使う

        self.sd = sd
        self.chunks: list[bytes] = []
        self.stream = None
        self.lock = threading.Lock()

    def ready(self, timeout: float = 0.6) -> bool:
        """マイクから音が届き始めるまで待つ"""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if self.chunks:
                return True
            time.sleep(0.01)
        return False

    def _cb(self, indata, frames, time_info, status):
        with self.lock:
            self.chunks.append(bytes(indata))

    def start(self) -> None:
        with self.lock:
            self.chunks = []
        self.stream = self.sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16", callback=self._cb)
        self.stream.start()

    def stop(self) -> bytes:
        stream, self.stream = self.stream, None
        if stream:
            # Mac のマイクは、止める処理が戻らないことがある（ほかにもマイクを開いているとき。10:46 に33秒止まった）
            # 録れた音はもう手元にあるので、STOP_WAIT 秒で待つのをやめて、止めるのは裏に任せる
            done = threading.Event()

            def close():
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
                done.set()

            threading.Thread(target=close, daemon=True).start()
            if not done.wait(STOP_WAIT):
                print(f"マイクを止めるのが{STOP_WAIT:.0f}秒で終わらないので、先に聞き取りへ回しました")
        with self.lock:
            return b"".join(self.chunks)


class TapRecorder:
    """ウェイクワードが開いているマイクの音を、押している間だけためる（マイクを2つ開かない）

    ウェイクワードとキーの録音で別々にマイクを開くと、止める処理が戻らなくなることがあった。
    ウェイクワードの糸が動いていない（alive でない）ときは、ふつうの Recorder で録る。
    """

    def __init__(self, fallback=None):
        self.fallback = fallback      # ウェイクワードが動いていないときに使う Recorder
        self.alive = False            # ウェイクワードの糸がマイクを読んでいるか
        self.recording = False
        self.using_tap = False
        self.chunks: list[bytes] = []
        self.lock = threading.Lock()

    def feed(self, data: bytes) -> None:
        """ウェイクワードの糸から、読んだ音を渡される"""
        with self.lock:
            if self.recording:
                self.chunks.append(data)

    def start(self) -> None:
        if self.alive or self.fallback is None:
            with self.lock:
                self.chunks, self.recording, self.using_tap = [], True, True
            return
        self.using_tap = False
        self.fallback.start()

    def ready(self, timeout: float = 0.6) -> bool:
        return True if self.using_tap or not self.fallback else getattr(self.fallback, "ready", lambda t: True)(timeout)

    def stop(self) -> bytes:
        if not self.using_tap:
            return self.fallback.stop() if self.fallback else b""
        with self.lock:
            self.recording = False
            return b"".join(self.chunks)
