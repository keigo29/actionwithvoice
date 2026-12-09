"""カメラモードの身だしなみチェック（looks.py）：写真を Mac の中に置く・Gemini に渡す参考・画面からの受け口"""

import base64
import tempfile
import time
import unittest
from datetime import date, datetime
from pathlib import Path

from ray import live, looks
from ray.ui import StateHub
from tests.test_live import FakeApi, live_cfg
from tests.test_ray import FakeSpeaker

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 100
B64 = base64.b64encode(JPEG).decode()
CLOSET = """---
tags: [プライベート]
---
# クローゼット

## 自分の写真

| 用途 | 写真 | 状態 |
|---|---|---|
| 試着用（全身） | Data/closet/me.jpg.b64 | 未登録 |

## アウター

| id | 名前 | 色 | 季節 | 写真 | 編集 | メモ |
|---|---|---|---|---|---|---|
| outer-002 | フェイクレザージャケット | ブラック | 通年 | Data/closet/outer-002-cut.png.b64 | 済 | ツケ払い |

## トップス

| id | 名前 | 色 | 季節 | 写真 | 編集 | メモ |
|---|---|---|---|---|---|---|
| （未登録） | | | | | | |
"""


class LocalPhotosTest(unittest.TestCase):
    def test_keeps_newest_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            ph = looks.LocalPhotos(tmp, keep=2)
            for h in range(3):
                self.assertTrue(ph.add(B64, {"n": h}, datetime(2026, 12, 9, 8, h, tzinfo=looks.JST)))
            self.assertEqual(ph.names(), ["2026-12-09-080200.jpg", "2026-12-09-080100.jpg"])
            self.assertFalse((Path(tmp) / "2026-12-09-080000.json").exists())  # 消した写真の記録も消す
            last = ph.latest()
            self.assertEqual((last["meta"], base64.b64decode(last["photo"])), ({"n": 2}, JPEG))

    def test_rejects_non_jpeg_and_big(self):
        with tempfile.TemporaryDirectory() as tmp:
            ph = looks.LocalPhotos(tmp)
            self.assertEqual(ph.add(base64.b64encode(b"PNG...").decode()), "")
            self.assertEqual(ph.add(base64.b64encode(JPEG + b"x" * looks.PHOTO_MAX).decode()), "")
            self.assertEqual(ph.add("%%%"), "")
            self.assertIsNone(ph.latest())

    def test_same_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            ph, t = looks.LocalPhotos(tmp), datetime(2026, 12, 9, 8, 0, tzinfo=looks.JST)
            self.assertEqual([ph.add(B64, None, t), ph.add(B64, None, t)], ["2026-12-09-080000.jpg", "2026-12-09-080000-2.jpg"])


class ContextTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        (Path(self.tmp.name) / "Notes").mkdir()
        (Path(self.tmp.name) / "Notes" / "クローゼット.md").write_text(CLOSET, encoding="utf-8")
        self.cfg = live_cfg(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_closet_names_colors_only(self):
        self.assertEqual(looks.closet_items(Path(self.tmp.name)), ["アウター：フェイクレザージャケット（ブラック・通年）"])

    def test_context_has_weather_schedule_closet(self):
        def weather(cfg, q):
            return {"place": "東京", "max": 12, "min": 4, "hours": [
                {"time": "09:00", "sky": "晴れ", "pop": 10}, {"time": "18:00", "sky": "くもり", "pop": 40}, {"time": "12:00", "sky": "晴れ", "pop": 0}]}

        def collect(root):
            return [{"date": "2026-12-09", "start": "14:30", "end": "15:30", "title": "ミーティング", "kind": "event"},
                    {"date": "2026-12-09", "start": "09:00", "end": "", "title": "朝会", "kind": "event"},
                    {"date": "2026-12-10", "start": "10:00", "end": "", "title": "あした", "kind": "event"},
                    {"date": "2026-12-09", "start": "", "end": "", "title": "締切", "kind": "milestone"}]
        c = looks.context(self.cfg, datetime(2026, 12, 9, 8, 0, tzinfo=looks.JST), weather, collect)
        self.assertEqual(c["weather"], "東京は晴れ、最高12度・最低4度、雨の確率は最大40%")
        self.assertEqual(c["schedule"], ["09:00 朝会", "14:30-15:30 ミーティング"])
        self.assertEqual(c["closet"], ["アウター：フェイクレザージャケット（ブラック・通年）"])

    def test_no_context_when_off(self):
        self.cfg["live"]["look_context"] = False
        c = looks.context(self.cfg, weather=lambda *a: self.fail("天気を読まない"), collect=lambda *a: self.fail("予定を読まない"))
        self.assertEqual(set(c), {"note"})

    def test_weather_failure_is_quiet(self):
        def boom(cfg, q):
            raise OSError("つながらない")
        self.assertEqual(looks.weather_text(self.cfg, date(2026, 12, 9), boom), "")
        self.assertEqual(looks.weather_text(self.cfg, date(2026, 12, 9), lambda c, q: {"error": "x"}), "")

    def test_checklist(self):
        self.assertEqual(looks.checklist("hair"), looks.CHECKLIST["hair"])
        self.assertEqual(looks.checklist("??"), looks.CHECKLIST["hair"] + looks.CHECKLIST["outfit"])

    def test_note_line(self):
        self.assertEqual(looks.note_line("ok", "そのままで大丈夫", [{"part": "前髪", "ok": True}]), "身だしなみ OK：そのままで大丈夫")
        self.assertEqual(looks.note_line("fix", "後ろが浮いている", [{"part": "後頭部", "ok": False, "note": "水でぬらして押さえる"}]),
                         "身だしなみ 直す所あり：後ろが浮いている（直す所：後頭部：水でぬらして押さえる）")


class SetupTest(unittest.TestCase):
    def test_tools_and_prompt(self):
        with tempfile.TemporaryDirectory() as tmp:
            c = live_cfg(tmp)
            names = [d["name"] for d in live.tools_for(c)[0]["functionDeclarations"]]
            self.assertEqual(names[-1], "end_session")
            for n in ("look_check", "look_angles", "look_result", "look_compare", "recheck_later"):
                self.assertIn(n, names)
            self.assertIn("look_check", live.setup_message(c)["setup"]["systemInstruction"]["parts"][0]["text"])
            c["live"]["looks"] = False
            names = [d["name"] for d in live.tools_for(c)[0]["functionDeclarations"]]
            self.assertNotIn("look_check", names)
            self.assertNotIn("look_check", live.setup_message(c)["setup"]["systemInstruction"]["parts"][0]["text"])


class DeskLookTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = []

    def tearDown(self):
        self.tmp.cleanup()

    def desk(self, **over):
        over = {"look_dir": str(self.root / "looks"), "photo_dir": str(self.root / "photos"), "look_context": False, **over}
        return live.LiveDesk(live_cfg(str(self.root / "cmd"), **over), StateHub(), FakeSpeaker(),
                             log=lambda *a, **k: None, urlopen=FakeApi(), save=lambda p, m: self.saved.append(p), env={})

    def wait_saved(self, n=1):
        for _ in range(50):
            if len(self.saved) >= n:
                return
            time.sleep(.02)

    def test_look_gives_checklist(self):
        r = self.desk().handle("look", {"kind": "hair"})
        self.assertEqual(r["result"]["checklist"], looks.CHECKLIST["hair"])

    def test_ok_photo_stays_on_mac_and_note_gets_text(self):
        d = self.desk()
        r = d.handle("look_save", {"verdict": "ok", "summary": "そのままで大丈夫", "items": [], "photo": B64})
        self.assertTrue(r["saved"])
        self.assertEqual(len(list((self.root / "looks").glob("*.jpg"))), 1)
        notes = list((self.root / "cmd").glob("*/*/*/カメラで相談.md"))
        self.assertEqual(len(notes), 1)
        text = notes[0].read_text(encoding="utf-8")
        self.assertIn("身だしなみ OK：そのままで大丈夫", text)
        self.assertNotIn(".jpg", text)
        self.assertFalse(list((self.root / "cmd").rglob("*.jpg")))  # Cmd には写真を入れない
        self.wait_saved()
        last = d.handle("look_last", {})
        self.assertTrue(last["found"])
        self.assertEqual(base64.b64decode(last["photo"]), JPEG)
        self.assertEqual(last["summary"], "そのままで大丈夫")

    def test_fix_keeps_no_photo(self):
        d = self.desk()
        r = d.handle("look_save", {"verdict": "fix", "summary": "後ろが浮いている", "photo": B64})
        self.assertFalse(r["saved"])
        self.assertFalse((self.root / "looks").exists())
        self.assertEqual(d.handle("look_last", {})["found"], False)

    def test_memo_photo_local_by_default(self):
        d = self.desk()
        r = d.handle("memo", {"text": "はんだの温度は350度", "photo": B64})
        self.assertTrue(r["photo"])
        self.assertEqual(len(list((self.root / "photos").glob("*.jpg"))), 1)
        self.assertFalse(list((self.root / "cmd").rglob("*.jpg")))
        note = next((self.root / "cmd").glob("*/*/*/カメラで相談.md")).read_text(encoding="utf-8")
        self.assertIn("写真はこの Mac に保存", note)

    def test_memo_photo_in_cmd_when_asked(self):
        d = self.desk(photo_store="cmd")
        d.handle("memo", {"text": "はんだ", "photo": B64})
        self.assertEqual(len(list((self.root / "cmd").rglob("*.jpg"))), 1)
        self.assertFalse((self.root / "photos").exists())


if __name__ == "__main__":
    unittest.main()
