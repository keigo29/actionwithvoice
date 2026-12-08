"""おやすみモード：言葉で入ると画面を暗くし、何か話しかけると戻る（頭脳は呼ばない）"""

import unittest

from ray import app as app_mod
from tests.test_gesture import make


class NightTest(unittest.TestCase):
    def test_phrases(self):
        for q in ["おやすみモード", "おやすみモードにして", "おやすみモードにしてください。", "レイ、おやすみモード"]:
            self.assertTrue(app_mod.NIGHT_ON_RE.match(q), q)
        for q in ["おやすみなさい", "おやすみモードって何？"]:
            self.assertFalse(app_mod.NIGHT_ON_RE.match(q), q)
        for q in ["おやすみモードを終わり", "おやすみモード解除", "画面をつけて", "こやすいモードオフ", "おやすみモード、オフ"]:
            self.assertTrue(app_mod.NIGHT_OFF_RE.match(q), q)

    def test_on_then_off(self):
        a, hub, sp, b = make()
        a.handle_text("おやすみモードにして")
        self.assertTrue(hub.state["night"])
        self.assertEqual(sp.said[-1], "おやすみなさい")
        a.handle_text("おやすみモードを終わり")
        self.assertFalse(hub.state["night"])
        self.assertEqual(b.calls, [])

    def test_any_talk_wakes_screen(self):
        a, hub, sp, b = make()
        a.handle_text("おやすみモード")
        a.handle_text("明日の天気は？")
        self.assertFalse(hub.state["night"])

    def test_off_when_not_night_does_not_reach_brain(self):
        # 入っていないのに「モードオフ」：頭脳に回すと、ないモードの話を合わせてしまう（2026-12-08）
        a, hub, sp, b = make()
        a.handle_text("おやすみモードオフ")
        self.assertEqual(sp.said[-1], "おやすみモードには、入っていません")
        self.assertEqual(b.calls, [])
