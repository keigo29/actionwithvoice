"""食事の写真 → 栄養の下書き（2026-12-27）。本物の git（手元の置き場）を使い、Codex は偽物"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ray import mealphoto as mp

GOOD = json.dumps({"items": [{"name": "ご飯", "grams": 180, "kcal": 281, "protein": 4.5, "fat": 0.5, "carbs": 66.8,
                              "list": "ご飯", "table": "こめ 精白米 めし"}], "comment": "量は茶碗から見積もり"}, ensure_ascii=False)
PID = "photo-0123456789ab"


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True).stdout


class FakeCodex:
    def __init__(self, out=GOOD, err="", code=0, during=None):
        self.out, self.err, self.returncode, self.during = out, err, code, during
        self.calls, self.prompt = [], ""

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        self.image = Path(cmd[cmd.index("-i") + 1]).read_bytes()
        return self

    def communicate(self, prompt):
        self.prompt = prompt
        if self.during:
            self.during()
            self.during = None
        return self.out, self.err

    def kill(self):
        pass


class MealPhotoTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        d = Path(self.tmp.name)
        self.origin, self.cmd, self.phone = d / "origin.git", d / "cmd", d / "phone"
        sh(d, "init", "-q", "--bare", "-b", "main", str(self.origin))
        for c in (self.phone, self.cmd):
            sh(d, "clone", "-q", str(self.origin), str(c))
            sh(c, "checkout", "-q", "-B", "main")
            sh(c, "config", "user.name", "t")
            sh(c, "config", "user.email", "t@example.com")
        self.put({mp.FOODS: json.dumps({"foods": [{"name": "ご飯", "serving": 200, "unit": "g"}]}), "Notes/a.md": "元\n"})
        sh(self.cmd, "pull", "-q", "origin", "main")
        self.cfg = {"cmd_dir": str(self.cmd), "codex": {"enabled": True, "bin": "codex", "timeout": 5, "rest_min": 60}, "mealphoto": {}}
        self.now = 0.0

    def put(self, files, delete=()):
        sh(self.phone, "pull", "-q", "origin", "main") if sh(self.phone, "ls-remote", "origin") else None
        for rel, body in files.items():
            p = self.phone / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(body if isinstance(body, bytes) else body.encode())
        for rel in delete:
            (self.phone / rel).unlink()
        sh(self.phone, "add", "-A")
        sh(self.phone, "commit", "-q", "-m", "x")
        sh(self.phone, "push", "-q", "origin", "main")

    def photo(self, pid=PID, image=b"\xff\xd8jpeg", **more):
        job = {"version": 1, "id": pid, "date": "2026-01-05", "slot": "昼", "at": "2026-01-05T12:00:00", "note": "大盛り", "status": mp.WAITING, **more}
        self.put({f"{mp.FOLDER}/{pid}.json": json.dumps(job, ensure_ascii=False), f"{mp.FOLDER}/{pid}.jpg": image})

    def job(self, pid=PID):
        return json.loads(sh(self.origin, "show", f"main:{mp.FOLDER}/{pid}.json"))

    def make(self, codex):
        return mp.MealPhotos(self.cfg, popen=codex, clock=lambda: self.now)

    def test_draft_without_touching_work_folder(self):
        self.photo()
        (self.cmd / "Notes/a.md").write_text("ほかの係が書いている途中\n", encoding="utf-8")
        head, codex = sh(self.cmd, "rev-parse", "HEAD"), FakeCodex()
        self.assertEqual(self.make(codex).tick(), 1)
        got = self.job()
        self.assertEqual((got["status"], got["slot"], got["note"], got["items"][0]["grams"]), ("下書き", "昼", "大盛り", 180))
        self.assertEqual(codex.image, b"\xff\xd8jpeg")
        self.assertIn("- ご飯（1食 200g）", codex.prompt)
        self.assertIn("大盛り", codex.prompt)
        self.assertIn("料理名では書かず、原材料の食材に分けて", codex.prompt)
        self.assertIn("read-only", codex.calls[0])
        self.assertNotIn(str(self.cmd), codex.calls[0])
        self.assertEqual(sh(self.cmd, "rev-parse", "HEAD"), head)
        self.assertEqual(sh(self.cmd, "status", "--porcelain").strip(), "M Notes/a.md")
        self.assertEqual(sh(self.origin, "show", "--name-only", "--format=", "main").split(), [f"{mp.FOLDER}/{PID}.json"])
        self.assertEqual(self.make(codex).tick(), 0)  # 下書きは二度見ない
        self.assertEqual(len(codex.calls), 1)

    def test_other_push_while_looking_is_kept(self):
        self.photo()
        codex = FakeCodex(during=lambda: self.put({"Notes/b.md": "あとから\n"}))
        self.assertEqual(self.make(codex).tick(), 1)
        self.assertEqual(sh(self.origin, "show", "main:Notes/b.md"), "あとから\n")
        self.assertEqual(self.job()["status"], mp.DRAFT)

    def test_thrown_away_photo_does_not_come_back(self):
        self.photo()
        gone = [f"{mp.FOLDER}/{PID}.json", f"{mp.FOLDER}/{PID}.jpg"]
        self.assertEqual(self.make(FakeCodex(during=lambda: self.put({}, delete=gone))).tick(), 0)
        self.assertEqual(sh(self.origin, "ls-tree", "--name-only", "main", f"{mp.FOLDER}/"), "")

    def test_limit_waits_and_retries(self):
        self.photo()
        limited = FakeCodex(out="", err="ERROR: usage limit reached", code=1)
        m = self.make(limited)
        m.tick()
        m.tick()
        self.assertEqual((len(limited.calls), self.job()["status"]), (1, mp.WAITING))
        self.now, m.popen = 3601.0, FakeCodex()
        self.assertEqual(m.tick(), 1)

    def test_broken_answer_fails_after_three(self):
        self.photo()
        codex = FakeCodex(out="ご飯だと思います")
        m = self.make(codex)
        m.tick()
        m.tick()
        self.assertEqual(self.job()["status"], mp.WAITING)
        m.tick()
        self.assertEqual((self.job()["status"], self.job()["error"]), (mp.FAILED, "写真をうまく読み取れませんでした"))

    def test_no_food_and_bad_image_fail_at_once(self):
        self.photo()
        self.photo("photo-ffffffffffff", image=b"not a jpeg", at="2026-01-05T12:01:00")
        codex = FakeCodex(out='{"items":[],"comment":"机だけです"}')
        self.make(codex).tick()
        self.assertEqual(self.job()["error"], "食べ物が見つかりませんでした（机だけです）")
        self.assertEqual(self.job("photo-ffffffffffff")["error"], "写真を読めませんでした")
        self.assertEqual(len(codex.calls), 1)

    def test_read_answer_checks_numbers(self):
        self.assertEqual(mp.read_answer("```json\n" + GOOD + "\n```")[0][0]["name"], "ご飯")
        for bad in ('{"items":[{"name":"x","grams":0,"kcal":1}]}', '{"items":[{"name":"x","grams":10,"kcal":-5}]}',
                    '{"items":[{"name":"x","grams":10,"kcal":99999}]}', '{"items":["x"]}', "", "{"):
            self.assertIsNone(mp.read_answer(bad), bad)
        self.assertIsNone(mp.read_answer('{"items":[{"name":"x","grams":10,"kcal":5,"protein":"多い"}]}')[0][0]["protein"])

    def test_off(self):
        self.assertIsNone(mp.start({**self.cfg, "codex": {"enabled": False}}))
        self.assertIsNone(mp.start({**self.cfg, "mealphoto": {"enabled": False}}))


if __name__ == "__main__":
    unittest.main()
