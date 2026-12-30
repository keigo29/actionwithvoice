import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

from ray import __main__ as m
from ray.chores import plan
from ray.ui import StateHub, serve


class RestartWordTest(unittest.TestCase):
    def test_only_a_restart_request_matches(self):
        for t in ("再起動", "再起動して。", "レイ、再起動してください", "起動し直して"):
            self.assertTrue(plan(t) and plan(t).restart, t)
        for t in ("マックを再起動して", "再起動の方法を教えて", "再起動しないで"):
            self.assertIsNone(plan(t), t)


class LeaveTest(unittest.TestCase):
    def test_goes_on_even_if_cleanup_hangs_or_fails(self):
        done, after = [], []
        def boom(): raise OSError("x")
        m.leave([boom, lambda: after.append(1)], lambda: done.append(1), timeout=2)
        self.assertEqual((done, after), ([1], [1]))
        hang = threading.Event()
        self.addCleanup(hang.set)
        t0 = time.monotonic()
        m.leave([hang.wait], lambda: done.append(2), timeout=0.2)  # マイクなどで固まっているとき
        self.assertEqual(done, [1, 2])
        self.assertLess(time.monotonic() - t0, 2)

    def test_only_once_and_cleans_up_first(self):
        order = []
        speaker, brain = mock.Mock(), mock.Mock()
        speaker.stop.side_effect = lambda: order.append("stop")
        with mock.patch.object(m, "quit_now", lambda: order.append("quit")), \
                mock.patch.object(m, "restart", lambda: order.append("restart")), \
                mock.patch.object(m.cmdlog.SYNC, "flush") as flush:
            c = m.screen_controls(speaker, brain, spawn=lambda f: f())
            c["quit"]()
            c["restart"]()  # もう動き始めているので、何もしない
        self.assertEqual(order, ["stop", "quit"])
        flush.assert_called_once_with(force=True)
        brain.cancel.assert_called_once()
        brain.close.assert_called_once()

    def test_closing_sound_only_when_ending(self):
        for name, want in (("quit", ["quit"]), ("restart", [])):  # 起動し直すだけなら、終了の音は鳴らさない
            sfx = mock.Mock()
            with mock.patch.object(m, "quit_now"), mock.patch.object(m, "restart"), mock.patch.object(m.cmdlog.SYNC, "flush"):
                m.screen_controls(mock.Mock(), mock.Mock(), spawn=lambda f: f(), sfx=sfx)[name]()
            self.assertEqual([c.args[0] for c in sfx.play.call_args_list], want)


class ScreenButtonTest(unittest.TestCase):
    def start(self, **kw):
        srv = serve(StateHub(), 0, **kw)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    def post(self, url, headers):
        try:
            return urllib.request.urlopen(urllib.request.Request(url, data=b"{}", headers=headers), timeout=3).status
        except urllib.error.HTTPError as e:
            return e.code

    def test_local_screen_only(self):
        got = []
        base = self.start(local={"ask": got.append, "stop": lambda: None,
                                 "restart": lambda: got.append("restart"), "quit": lambda: got.append("quit")})
        for k in ("restart", "quit"):
            self.assertEqual(self.post(f"{base}/api/{k}", {}), 403)  # ほかのサイトから
            self.assertEqual(self.post(f"{base}/api/{k}", {"X-Ray": "1", "Host": "evil.example"}), 403)
            self.assertEqual(self.post(f"{base}/api/{k}", {"X-Ray": "1"}), 202)
        for _ in range(100):  # 画面へ返事を返してから動くので、少し待つ
            if len(got) == 2:
                break
            time.sleep(0.02)
        self.assertEqual(sorted(got), ["quit", "restart"])
        self.assertIn(b"window.RAY_BOOT = ", urllib.request.urlopen(base + "/", timeout=3).read())

    def test_server_ray_does_not_accept(self):
        base = self.start(remote={"token": "x" * 20, "ask": lambda t: None, "stop": lambda: None})
        for k in ("restart", "quit"):
            self.assertEqual(self.post(f"{base}/api/{k}", {"X-Ray": "1"}), 404)


if __name__ == "__main__":
    unittest.main()
