import threading
import unittest

from ray import phonewake
from ray.wake import FRAME
from tests.test_ray import cfg


class StreamTest(unittest.TestCase):
    def test_reads_in_order_by_frame(self):
        s = phonewake.PhoneStream()
        s.feed(b"\1\0" * FRAME + b"\2\0" * (FRAME // 2))
        s.feed(b"\2\0" * (FRAME // 2))
        self.assertEqual(s.read(FRAME), (b"\1\0" * FRAME, False))
        self.assertEqual(s.read(FRAME), (b"\2\0" * FRAME, False))

    def test_gap_adds_silence_then_waits(self):
        now = [0.0]
        s = phonewake.PhoneStream(clock=lambda: now[0])
        s.feed(b"\1\0" * FRAME)
        s.read(FRAME)
        now[0] = 1.0  # 届かなくなった（画面を閉じた）
        for _ in range(phonewake.PAD_FRAMES):
            self.assertEqual(s.read(FRAME)[0], bytes(FRAME * 2))
        got = []
        t = threading.Thread(target=lambda: got.append(s.read(FRAME)))
        t.start()
        t.join(0.5)
        self.assertTrue(t.is_alive())  # 足し終えたら、次の音を待つ
        s.feed(b"\3\0" * FRAME)
        t.join(2)
        self.assertEqual(got, [(b"\3\0" * FRAME, False)])

    def test_keeps_only_recent(self):
        s = phonewake.PhoneStream()
        s.feed(b"\1\0" * (phonewake.KEEP_BYTES // 2))
        s.feed(b"\2\0" * FRAME)
        self.assertEqual(len(s.buf), phonewake.KEEP_BYTES)
        self.assertEqual(bytes(s.buf[-2:]), b"\2\0")


class FakeListener:
    made = []

    def __init__(self, c, on_wake, on_audio, is_busy, on_cue=None, on_cancel=None):
        self.cfg, self.on_wake, self.on_audio, self.on_cue = c, on_wake, on_audio, on_cue
        self.stopped = threading.Event()
        FakeListener.made.append(self)

    def _loop(self, stream):
        data, _ = stream.read(FRAME)
        self.on_cue()
        self.on_wake()
        self.on_audio(data)

    def stop(self):
        self.stopped.set()


class FakeAssistant:
    def __init__(self):
        self.busy = threading.Event()
        self.calls = []

    def interrupt(self, sound=True):
        self.calls.append(("interrupt", sound))

    def wake_cue(self):
        self.calls.append("cue")

    def wake_cancel(self):
        self.calls.append("cancel")


class PhoneWakeTest(unittest.TestCase):
    def test_phone_sound_goes_to_listener_and_request_to_phone_path(self):
        a, heard = FakeAssistant(), []
        c = cfg()
        c["wake"].update(enabled=True, model="/x/ray.onnx", collect=True)
        w = phonewake.PhoneWake(c, a, heard.append, listener_cls=FakeListener)
        w.feed(b"\5\0" * FRAME)
        w.thread.join(2)
        self.assertEqual(heard, [b"\5\0" * FRAME])
        self.assertEqual(a.calls, ["cue", ("interrupt", False)])  # 合図はもう鳴らしたので、止めるときは鳴らさない
        self.assertFalse(FakeListener.made[-1].cfg["wake"]["collect"])  # iPhone の音は空耳の記録にためない
        self.assertTrue(c["wake"]["collect"])
        w.stop()
        self.assertTrue(FakeListener.made[-1].stopped.is_set())

    def test_start_only_when_wake_is_usable(self):
        c = cfg()
        c["wake"].update(enabled=False, model="/x/ray.onnx")
        self.assertIsNone(phonewake.start(c, FakeAssistant(), lambda b: None))
        c["wake"]["enabled"] = True
        c["server"]["phone_wake"] = False
        self.assertIsNone(phonewake.start(c, FakeAssistant(), lambda b: None))


if __name__ == "__main__":
    unittest.main()
