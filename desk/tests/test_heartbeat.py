"""見守り：Ray から Cloudflare へ「生きている」と知らせる（2026-12-12）"""
import json
import unittest

from ray import heartbeat


class Resp:
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class HeartbeatTest(unittest.TestCase):
    def test_off_without_url(self):
        self.assertIsNone(heartbeat.start({"watch": {"url": "", "token": ""}}, "desk"))
        self.assertFalse(heartbeat.ping({}, "desk", urlopen=lambda *a, **k: self.fail("送った")))

    def test_sends_only_who(self):
        sent = []

        def urlopen(req, timeout=None):
            sent.append(req)
            return Resp()

        cfg = {"watch": {"url": "https://ray.example.workers.dev/", "token": "t"}}
        self.assertTrue(heartbeat.ping(cfg, "server", urlopen=urlopen))
        self.assertEqual(sent[0].full_url, "https://ray.example.workers.dev/ray/alive")
        self.assertEqual(json.loads(sent[0].data), {"who": "server"})
        self.assertEqual(sent[0].get_header("Authorization"), "Bearer t")

    def test_network_error_does_not_stop_ray(self):
        def urlopen(req, timeout=None):
            raise OSError("ネットが切れた")

        self.assertFalse(heartbeat.ping({"watch": {"url": "https://x", "token": "t"}}, "desk", urlopen=urlopen))


if __name__ == "__main__":
    unittest.main()
