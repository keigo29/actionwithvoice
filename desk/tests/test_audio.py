"""マイク：止める処理が戻らないときの打ち切りと、ウェイクワードのマイクを録音にも使う（TapRecorder）"""

import threading
import unittest
from unittest import mock

from ray import audio, wake


class HangingStream:
    """止める処理が戻らないマイク（Mac でほかにもマイクを開いているときに起きた）"""

    def __init__(self):
        self.release = threading.Event()

    def stop(self):
        self.release.wait(5)

    def close(self):
        pass


class RecorderStopTest(unittest.TestCase):
    def test_stop_gives_up_waiting_and_returns_audio(self):
        r = audio.Recorder.__new__(audio.Recorder)
        r.lock = threading.Lock()
        r.chunks = [b"ab", b"cd"]
        r.stream = stream = HangingStream()
        with mock.patch.object(audio, "STOP_WAIT", 0.05):
            self.assertEqual(r.stop(), b"abcd")
        self.assertIsNone(r.stream)
        stream.release.set()  # 裏で止めている糸を終わらせる


class FakeRecorder:
    def __init__(self):
        self.started = 0

    def start(self):
        self.started += 1

    def stop(self):
        return b"fallback"


class TapRecorderTest(unittest.TestCase):
    def test_uses_wake_mic_while_alive(self):
        fb = FakeRecorder()
        t = audio.TapRecorder(fallback=fb)
        t.alive = True
        t.feed(b"before")  # 押す前の音は入れない
        t.start()
        t.feed(b"12")
        t.feed(b"34")
        self.assertEqual(t.stop(), b"1234")
        t.feed(b"after")
        self.assertFalse(t.recording)
        self.assertEqual(fb.started, 0)

    def test_falls_back_when_wake_is_not_running(self):
        fb = FakeRecorder()
        t = audio.TapRecorder(fallback=fb)
        t.start()
        self.assertFalse(t.recording)
        self.assertEqual((fb.started, t.stop()), (1, b"fallback"))


class FakeStream:
    def __init__(self, frames, on_read=None):
        self.frames = list(frames)
        self.on_read = on_read

    def read(self, n):
        if self.on_read:
            self.on_read(len(self.frames))
        return self.frames.pop(0), False


class WakeTapTest(unittest.TestCase):
    def test_key_recording_takes_frames_and_skips_wake_word(self):
        w = wake.WakeListener.__new__(wake.WakeListener)
        w.stop_flag = threading.Event()
        w.cfg = {"threshold": 0.5, "silence_sec": 1.2, "max_sec": 15}
        w.is_busy = lambda: False
        w.model = mock.Mock()
        w.on_wake = w.on_audio = mock.Mock()
        w.tap = audio.TapRecorder()
        w.tap.alive = True
        w.tap.start()
        frames = [b"\x01\x00" * 4, b"\x02\x00" * 4]

        def on_read(left):
            if left == 0:
                raise StopIteration

        with self.assertRaises(StopIteration):
            w._loop(FakeStream(frames, on_read))
        self.assertEqual(w.tap.stop(), b"\x01\x00" * 4 + b"\x02\x00" * 4)
        w.model.predict.assert_not_called()


if __name__ == "__main__":
    unittest.main()
