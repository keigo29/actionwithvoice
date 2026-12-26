"""VoiceOS・Skydive と比べる表（parity.toml）：どの項目にも、本当にあるテストがついているか"""

import tomllib
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
TABLE = tomllib.loads((HERE / "parity.toml").read_text(encoding="utf-8"))


class ParityTest(unittest.TestCase):
    def test_every_item_has_real_tests(self):
        ids = [i["id"] for i in TABLE["item"]]
        self.assertEqual(len(ids), len(set(ids)))
        for i in TABLE["item"]:
            self.assertIn(i["before"], "○△×")
            self.assertTrue(i["tests"], i["id"])
            for t in i["tests"]:
                with self.subTest(i["id"], test=t):
                    if "#" in t:
                        f, name = t.split("#", 1)
                        self.assertIn(name, (HERE.parent / f).read_text(encoding="utf-8"))
                    else:
                        loader = unittest.TestLoader()
                        self.assertGreater(loader.loadTestsFromName(t).countTestCases(), 0)
                        self.assertEqual(loader.errors, [])

    def test_left_out_items_say_why(self):
        for o in TABLE["out"]:
            self.assertTrue(o["what"] and o["why"])


if __name__ == "__main__":
    unittest.main()
