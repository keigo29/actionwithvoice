"""フォームチェック（ray/form.py）：作った骨組みの動きで、数え方と目安を確かめる"""

import json
import math
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from ray import form
from ray.form import JST, POINTS

# 体の座標：X 本人の左がプラス・Y 下がプラス・Z 前がプラス（メートル）


def _frame(body: dict, view: str, t: float) -> dict:
    """3次元の点を、画面の点（正面か横から）と world の点にする"""
    i, w = [], []
    for n in POINTS:
        x, y, z = body[n]
        w.append([round(x, 4), round(y, 4), round(z, 4)])
        ix = 0.5 + (x if view == "front" else z) * 0.4
        iy = 0.8 + y * 0.4
        i.append([round(ix, 4), round(iy, 4), 1.0])
    return {"t": t, "i": i, "w": w}


def squat_body(knee_deg: float, lean: float = 30, valgus: float = 0.0, shift: float = 0.0, heel: float = 0.0) -> dict:
    a = math.radians((180 - knee_deg) / 2)
    b = math.radians(lean)
    body = {}
    for s, X in (("l", 0.15), ("r", -0.15)):
        an = (X, 0.0, 0.0)
        kn = (X - (X / 0.15) * valgus + shift, -0.45 * math.cos(a), 0.45 * math.sin(a))
        hp = (X * 0.8 + shift, -0.9 * math.cos(a), 0.0)
        body[f"{s}_an"], body[f"{s}_kn"], body[f"{s}_hip"] = an, kn, hp
        body[f"{s}_heel"] = (X, -heel, -0.05)
        body[f"{s}_toe"] = (X, 0.0, 0.15)
    hy = -0.9 * math.cos(a)
    for s, X in (("l", 0.2), ("r", -0.2)):
        sh = (X + shift, hy - 0.5 * math.cos(b), 0.5 * math.sin(b))
        body[f"{s}_sh"] = sh
        body[f"{s}_el"] = (sh[0], sh[1] + 0.3, sh[2])
        body[f"{s}_wr"] = (sh[0], sh[1] + 0.58, sh[2])
    body["nose"] = (shift, hy - 0.5 * math.cos(b) - 0.25, 0.5 * math.sin(b) + 0.05)
    return body


def make(fn, n_reps=5, view="side", period=2.0, fps=10, rest=1.0):
    """fn(p) → 体。p は 0（上）〜1（いちばん下）。始めと終わりに rest 秒止まる"""
    frames, t = [], 0.0
    for _ in range(int(rest * fps)):
        frames.append(_frame(fn(0.0), view, t)); t += 1000 / fps
    for _ in range(n_reps):
        for k in range(int(period * fps)):
            p = (1 - math.cos(2 * math.pi * k / (period * fps))) / 2
            frames.append(_frame(fn(p), view, t)); t += 1000 / fps
    for _ in range(int(rest * fps)):
        frames.append(_frame(fn(0.0), view, t)); t += 1000 / fps
    return frames


def items(r):
    return {i["part"]: i for i in r["items"]}


class SquatTest(unittest.TestCase):
    def test_counts_and_good_depth(self):
        fr = make(lambda p: squat_body(175 - 95 * p), 5)
        r = form.analyze("スクワット", fr)
        self.assertTrue(r["ok"])
        self.assertEqual(r["exercise"], "squat")
        self.assertEqual(r["reps"], 5)
        self.assertEqual(r["view"], "side")
        self.assertTrue(items(r)["しゃがむ深さ"]["ok"])
        self.assertEqual(r["verdict"], "ok", r["items"])
        self.assertEqual(len(r["rep_times"]), 5)
        self.assertIsNotNone(r["worst"])

    def test_shallow(self):
        fr = make(lambda p: squat_body(175 - 55 * p), 4)
        r = form.analyze("squat", fr)
        self.assertEqual(r["reps"], 4)
        it = items(r)["しゃがむ深さ"]
        self.assertFalse(it["ok"])
        self.assertIn("浅い", it["note"])
        self.assertEqual(r["verdict"], "fix")

    def test_lean_from_side(self):
        fr = make(lambda p: squat_body(175 - 95 * p, lean=20 + 55 * p), 3)
        self.assertFalse(items(form.analyze("squat", fr))["上体の傾き"]["ok"])

    def test_heel_lift(self):
        fr = make(lambda p: squat_body(175 - 95 * p, heel=0.08 * p), 3)
        self.assertFalse(items(form.analyze("squat", fr))["かかと"]["ok"])

    def test_knees_in_from_front(self):
        fr = make(lambda p: squat_body(175 - 95 * p, valgus=0.1 * p), 4, view="front")
        r = form.analyze("squat", fr)
        self.assertEqual(r["view"], "front")
        it = items(r)["ひざの向き"]
        self.assertFalse(it["ok"])
        self.assertIn("左・右ひざ", it["note"])
        self.assertIsNone(items(r)["上体の傾き"]["ok"])  # 正面からは見えない

    def test_shift_from_front(self):
        fr = make(lambda p: squat_body(175 - 95 * p, shift=0.08 * p), 4, view="front")
        it = items(form.analyze("squat", fr))["左右のかたより"]
        self.assertFalse(it["ok"])
        self.assertIn("左", it["note"])

    def test_fast_descent(self):
        fr = make(lambda p: squat_body(175 - 95 * p), 4, period=0.8)
        it = items(form.analyze("squat", fr))["下ろす速さ"]
        self.assertFalse(it["ok"])

    def test_no_movement(self):
        fr = make(lambda p: squat_body(175), 3)
        r = form.analyze("squat", fr)
        self.assertEqual(r["reps"], 0)
        self.assertEqual(r["verdict"], "unknown")

    def test_too_few_points(self):
        self.assertFalse(form.analyze("squat", [])["ok"])
        self.assertFalse(form.analyze("squat", [{"t": 1, "i": [], "w": []}] * 30)["ok"])

    def test_guess(self):
        fr = make(lambda p: squat_body(175 - 95 * p), 3)
        self.assertEqual(form.analyze("", fr)["exercise"], "squat")


def pushup_body(elbow_deg: float, sag: float = 0.0) -> dict:
    a, b = 0.3, 0.28
    phi = math.radians(elbow_deg)
    s = math.sqrt(a * a + b * b - 2 * a * b * math.cos(phi))
    # 手首 (Z=0, Y=0)、肩 (Z=0, Y=-s)。ひじは後ろへ
    ang = math.acos(max(-1, min(1, (b * b + s * s - a * a) / (2 * b * s))))
    el = (0.0, -b * math.cos(ang), -b * math.sin(ang))
    body = {}
    for side, X in (("l", 0.2), ("r", -0.2)):
        body[f"{side}_wr"] = (X, 0.0, 0.0)
        body[f"{side}_el"] = (X, el[1], el[2])
        body[f"{side}_sh"] = (X, -s, 0.0)
    for side, X in (("l", 0.12), ("r", -0.12)):
        an = (X, -0.08, -1.4)
        hip = (X, (-s - 0.08) / 2 + sag, -0.7)
        body[f"{side}_an"] = an
        body[f"{side}_hip"] = hip
        body[f"{side}_kn"] = (X, (hip[1] + an[1]) / 2, -1.05)
        body[f"{side}_heel"] = (X, -0.1, -1.45)
        body[f"{side}_toe"] = (X, 0.0, -1.35)
    body["nose"] = (0.0, -s - 0.05, 0.2)
    return body


class PushupTest(unittest.TestCase):
    def test_good(self):
        r = form.analyze("腕立て伏せ", make(lambda p: pushup_body(170 - 90 * p), 4))
        self.assertEqual(r["view"], "lying")
        self.assertEqual(r["reps"], 4)
        self.assertEqual(r["verdict"], "ok", r["items"])

    def test_sag(self):
        r = form.analyze("pushup", make(lambda p: pushup_body(170 - 90 * p, sag=0.12), 4))
        it = items(r)["体のまっすぐ"]
        self.assertFalse(it["ok"])
        self.assertIn("腰が落ち", it["note"])

    def test_guess_lying(self):
        self.assertEqual(form.analyze("", make(lambda p: pushup_body(170 - 90 * p), 3))["exercise"], "pushup")


def raise_body(deg_l: float, deg_r: float | None = None, sway: float = 0.0, shrug: float = 0.0) -> dict:
    body = squat_body(178, lean=sway)
    for side, X, d in (("l", 1, deg_l), ("r", -1, deg_r if deg_r is not None else deg_l)):
        sx, sy, sz = body[f"{side}_sh"]
        sy -= shrug
        g = math.radians(d)
        body[f"{side}_sh"] = (sx, sy, sz)
        body[f"{side}_el"] = (sx + X * 0.3 * math.sin(g), sy + 0.3 * math.cos(g), sz)
        body[f"{side}_wr"] = (sx + X * 0.58 * math.sin(g), sy + 0.58 * math.cos(g), sz)
    return body


class LateralTest(unittest.TestCase):
    def test_good(self):
        r = form.analyze("サイドレイズ", make(lambda p: raise_body(5 + 85 * p), 4, view="front"))
        self.assertEqual(r["reps"], 4)
        self.assertEqual(r["verdict"], "ok", r["items"])

    def test_low_and_uneven(self):
        r = form.analyze("lateral", make(lambda p: raise_body(5 + 85 * p, 5 + 50 * p), 4, view="front"))
        it = items(r)
        self.assertFalse(it["左右の高さ"]["ok"])
        self.assertIn("右腕が低い", it["左右の高さ"]["note"])

    def test_swing(self):
        r = form.analyze("lateral", make(lambda p: raise_body(5 + 85 * p, sway=15 * p), 4, view="front"))
        self.assertFalse(items(r)["反動"]["ok"])

    def test_shrug(self):
        r = form.analyze("lateral", make(lambda p: raise_body(5 + 85 * p, shrug=0.06 * p), 4, view="front"))
        self.assertFalse(items(r)["肩のすくみ"]["ok"])


class MatchTest(unittest.TestCase):
    def test_words(self):
        self.assertEqual(form.match_exercise("ブルガリアンスクワット"), "bulgarian")
        self.assertEqual(form.match_exercise("スクワット"), "squat")
        self.assertEqual(form.match_exercise("ルーマニアンデッドリフト"), "rdl")
        self.assertEqual(form.match_exercise("ダンベルカール"), "curl")
        self.assertEqual(form.match_exercise("ベンチプレス"), "")
        self.assertEqual(form.match_exercise(""), "")


class KeepTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = {"cmd_dir": str(self.root / "Cmd")}
        self.hist = form.History(self.root / "hist.jsonl")
        self.saved = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_check(self, fr, now):
        return form.check(self.cfg, {"exercise": "スクワット", "frames": fr, "source": "video"}, self.hist,
                          save=lambda p, m: self.saved.append((p, m)), now=now)

    def test_note_history_compare(self):
        now = datetime(2026, 12, 14, 20, 5, tzinfo=JST)
        r1 = self.run_check(make(lambda p: squat_body(175 - 55 * p), 3), now)
        self.assertEqual(r1["verdict"], "fix")
        self.assertEqual(r1["compare"], [])
        p = self.root / "Cmd/2026/12/14/フォームチェック.md"
        text = p.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("---\ntags: [プライベート, 筋トレ]\n---\n# 2026-12-14 フォームチェック"))
        self.assertIn("## 20:05 スクワット（動画・横から・3回）", text)
        self.assertIn("- しゃがむ深さ：直す", text)
        self.assertEqual(self.saved[0][0], p)
        r2 = self.run_check(make(lambda p: squat_body(175 - 95 * p), 3), now.replace(minute=10))
        self.assertIn("しゃがむ深さは前回より良くなりました", r2["compare"])
        self.assertEqual(r2["prev_at"], "2026-12-14 20:05")
        self.assertIn("前回と比べて：しゃがむ深さは前回より良くなりました", p.read_text(encoding="utf-8"))
        self.assertIn("前回より良くなりました", r2["say"])
        self.assertIn("フォームチェックの結果：スクワット", r2["gemini"])
        rows = [json.loads(x) for x in (self.root / "hist.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertNotIn("frames", rows[0])

    def test_unknown_is_not_kept(self):
        r = self.run_check(make(lambda p: squat_body(175), 3), datetime(2026, 12, 14, 20, 5, tzinfo=JST))
        self.assertEqual(r["verdict"], "unknown")
        self.assertFalse((self.root / "Cmd/2026/12/14/フォームチェック.md").exists())
        self.assertEqual(self.hist.rows(), [])


class LiveToolsTest(unittest.TestCase):
    def test_tools_and_prompt(self):
        from ray import live
        cfg = {"live": {}}
        names = [d["name"] for d in live.tools_for(cfg)[0]["functionDeclarations"]]
        self.assertIn("form_check", names)
        self.assertEqual(names[-1], "end_session")
        self.assertIn("form_check", live.prompt_for(cfg))
        cfg = {"live": {"form": False}}
        self.assertNotIn("form_check", [d["name"] for d in live.tools_for(cfg)[0]["functionDeclarations"]])
        self.assertTrue(live.START_RE.match("フォーム見て"))
        self.assertTrue(live.START_RE.match("フォームチェック"))
        self.assertTrue(live.wants_form("フォーム見て"))
        self.assertFalse(live.wants_form("カメラで見て"))


class DeskFormTest(unittest.TestCase):
    """LiveDesk の /api/live/form：机の画面の動画なら、Ray の声で結果を言う"""

    def test_handle_form(self):
        from ray import live
        from ray.config import DEFAULTS
        import copy
        with tempfile.TemporaryDirectory() as d:
            cfg = copy.deepcopy(DEFAULTS)
            cfg["cmd_dir"] = d
            cfg["live"].update(form_history=str(Path(d) / "h.jsonl"), look_dir=str(Path(d) / "l"), photo_dir=str(Path(d) / "p"),
                               usage_file=str(Path(d) / "u.json"))
            said = []

            class Speaker:
                def say(self, t):
                    said.append(t)

            class Hub:
                def set(self, **k):
                    pass
            desk = live.LiveDesk(cfg, Hub(), Speaker(), save=lambda p, m: None)
            fr = make(lambda p: squat_body(175 - 55 * p), 3)
            r = desk.handle("form", {"exercise": "スクワット", "frames": fr, "source": "video", "speak": True})
            self.assertTrue(r["ok"])
            self.assertEqual(said, [r["say"]])
            self.assertIn("しゃがむ深さ", r["say"])
            r = desk.handle("form", {"exercise": "スクワット", "frames": fr, "source": "camera"})
            self.assertEqual(len(said), 1)  # カメラモードは Gemini が話す
            cfg["live"]["form"] = False
            self.assertFalse(desk.handle("form", {"frames": fr})["ok"])


if __name__ == "__main__":
    unittest.main()
