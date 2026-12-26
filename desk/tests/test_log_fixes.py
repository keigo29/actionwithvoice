"""2026-12-07 夜の会話ログで見つけた、不自然な返事の直し"""

import unittest
from pathlib import Path
import tempfile
from unittest import mock

from ray import guard, local, routine, templates


class LogFixTest(unittest.TestCase):
    def test_claude_cue_with_words_between(self):
        self.assertTrue(local.CLAUDE_CUE_RE.search("クロードのソースコードに接続してこの表記を消して"))
        self.assertTrue(local.CLAUDE_CUE_RE.search("クロードに接続して"))
        self.assertFalse(local.CLAUDE_CUE_RE.search("今日の予定を教えて"))

    def test_ray_self_goes_to_claude(self):
        for q in ["レイのタイマーの仕組みを教えて", "アラームのこのアラームというカタカナいらないな", "この表記を消して"]:
            self.assertTrue(local.RAY_SELF_RE.search(q), q)
        for q in ["カレーの作り方", "明日の天気は？", "タイマーの使い方"]:
            self.assertFalse(local.RAY_SELF_RE.search(q), q)

    def test_prompt_rules(self):
        p = local.GEMINI_PROMPT
        self.assertIn("以後そうします", p)
        self.assertIn("聞き返して", p)
        self.assertIn("どうぞ、お話しください", p)
        # 2026-12-21：「スンドゥブを作ったよ」「疲れたな」にまで「どうぞ、お話しください」と返していた。合図だけのときに限る
        self.assertIn("決して使わないこと", p)
        self.assertIn("軽い質問を1つ", p)
        self.assertIn("安全や注意の一言を足さない", p)

    def test_no_chinese(self):
        self.assertEqual(guard.no_chinese("十分钟遅れました"), "十分遅れました")
        self.assertEqual(guard.no_chinese("2小时かかった"), "2時間かかった")
        self.assertEqual(guard.no_chinese("会議で写真を撮った"), "会議で写真を撮った")

    def test_count(self):
        self.assertEqual(templates.count(3), "3つ")
        self.assertEqual(templates.count(12), "12件")

    def test_todos_all_overdue(self):
        items = [{"title": "画面設計", "overdue": True}] * 12
        with mock.patch("ray.visuals.todos", return_value={"items": items}):
            s = routine.todos_part(Path("."))
        self.assertIn("期限を過ぎたやることが12件あります。いちばん近いのは、画面設計です。", s)
        self.assertNotIn("12つ", s)

    def test_weather_says_rain_hours(self):
        hours = [{"time": f"{h:02d}:00", "temp": 15, "pop": 100 if 17 <= h <= 19 else 0, "sky": "晴れ"} for h in range(24)]
        w = {"place": "横浜", "max": 19, "min": 11, "hours": hours}
        with mock.patch("ray.visuals.weather", return_value=w):
            s = routine.weather_part({}, __import__("datetime").date(2026, 12, 8))
        self.assertIn("横浜は晴れ、最高19度、最低11度です。17時から19時ごろに、雨の確率が100パーセントになります。", s)
        hours = [{"time": f"{h:02d}:00", "temp": 15, "pop": 90, "sky": "雨"} for h in range(24)]
        with mock.patch("ray.visuals.weather", return_value={**w, "hours": hours}):
            s = routine.weather_part({}, __import__("datetime").date(2026, 12, 8))
        self.assertIn("雨の確率は90パーセントです。", s)


class CodexPromptTest(unittest.TestCase):
    def test_test_command_runs_from_repo_root(self):
        from ray import codex
        self.assertIn("-s desk/tests -t desk", codex.CODEX_PROMPT)
        self.assertIn("-s desk/tests -t desk", codex.CODEX_SELF_NOTE)


if __name__ == "__main__":
    unittest.main()
