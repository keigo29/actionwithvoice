"""机の Ray と iPhone 用の Ray（--server）を、同じ Mac で同時に動かす"""

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from ray import brain, cmdlog, config, local

ROOT = Path(__file__).resolve().parent.parent


class TwoRaysTest(unittest.TestCase):
    def test_git_waits_for_the_other_ray(self):
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d) / "git.lock"
            code = ("import sys, time; from pathlib import Path; from ray.cmdlog import GitLock\n"
                    "with GitLock(Path(sys.argv[1])):\n    print('got', flush=True); time.sleep(1)")
            p = subprocess.Popen([sys.executable, "-c", code, str(lock)], cwd=ROOT, stdout=subprocess.PIPE, text=True)
            self.assertEqual(p.stdout.readline().strip(), "got")
            start = time.monotonic()
            with cmdlog.GitLock(lock):
                self.assertGreater(time.monotonic() - start, 0.5)
            p.wait()
            p.stdout.close()

    def test_lock_is_released_after_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            lock = cmdlog.GitLock(Path(d) / "git.lock")
            with self.assertRaises(ValueError):
                with lock:
                    raise ValueError
            with lock:
                pass

    def test_gemini_counts_both(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = config.load(Path(d) / "none.toml")
            cfg["gemini"].update(enabled=True, api_key="k")

            def down(*a, **k):
                raise OSError("つながらない")
            a, b = (local.GeminiBrain(cfg, urlopen=down, env={}, store=Path(d) / "n.json") for _ in range(2))
            a.ask([], "1", lambda t: None)
            b.ask([], "2", lambda t: None)
            a.summarize("s", [], "3", lambda t: None)
            self.assertEqual(a.count, 3)

    def test_keys_stay_hidden_without_self_improve(self):
        cfg = config.load("/nonexistent.toml")
        cfg["self_improve"]["enabled"] = False
        self.assertTrue(any(x.startswith("Read(/") and x.endswith("/desk/config.toml)") for x in brain.build_command(cfg)))


if __name__ == "__main__":
    unittest.main()
