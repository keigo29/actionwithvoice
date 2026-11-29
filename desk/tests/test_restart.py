import unittest

from ray.app import RESTART_RE


class RestartWordTest(unittest.TestCase):
    def test_only_a_restart_request_matches(self):
        for t in ("再起動", "再起動して。", "レイ、再起動してください", "起動し直して"):
            self.assertTrue(RESTART_RE.match(t), t)
        for t in ("マックを再起動して", "再起動の方法を教えて", "再起動しないで"):
            self.assertFalse(RESTART_RE.match(t), t)


if __name__ == "__main__":
    unittest.main()
