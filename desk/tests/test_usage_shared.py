"""2つの Ray（机・iPhone 用）で、Claude の残りを分け合う"""

import tempfile
import unittest
from pathlib import Path

from ray import usage

OK = {"ok": True, "five_hour": {"left": 80, "resets_at": None}, "seven_day": None}
NG = {"ok": False, "why": "エラー 429"}


class SharedTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.t, self.calls, self.answer = 1_000_000.0, 0, OK

    def tearDown(self):
        self.dir.cleanup()

    def get(self):
        def fetch():
            self.calls += 1
            return self.answer
        return usage.shared_claude_usage(fetch, Path(self.dir.name) / "x" / "u.json", lambda: self.t)

    def test_second_ray_uses_the_first_answer(self):
        self.assertEqual(self.get(), OK)
        self.t += 60
        self.assertEqual(self.get(), OK)
        self.assertEqual(self.calls, 1)
        self.t += 61
        self.get()
        self.assertEqual(self.calls, 2)

    def test_refused_keeps_last_value_and_waits(self):
        self.get()
        self.answer = NG
        self.t += 130
        self.assertEqual({k: v for k, v in self.get().items() if k != "as_of"}, OK)
        self.assertIn("as_of", self.get())
        self.t += 300
        self.get()
        self.assertEqual(self.calls, 2)   # 断られたら、しばらく聞かない
        self.t += 1500
        self.assertEqual(self.get(), NG)  # 古くなりすぎたら出さない
        self.answer = OK
        self.t += 601
        self.assertEqual(self.get(), OK)

    def test_broken_file(self):
        p = Path(self.dir.name) / "x" / "u.json"
        p.parent.mkdir()
        p.write_text("{こわれた")
        self.assertEqual(self.get(), OK)


if __name__ == "__main__":
    unittest.main()
