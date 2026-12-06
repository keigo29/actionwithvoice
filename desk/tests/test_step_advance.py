"""手順の画面：話す文に合わせて、光らせる手順を進める（2026-12-06：1番のまま止まり、2番が聞けなかった）"""

import unittest

from ray.app import chat_scenes
from tests import test_screen


class StepAdvanceTest(unittest.TestCase):
    setUp, tearDown, make = (test_screen.PresentTest.setUp, test_screen.PresentTest.tearDown,
                                test_screen.PresentTest.make)

    def test_following_sentences_advance_steps(self):
        ans = ('@画面 steps {"title":"コーヒーの淹れ方","steps":["豆を挽く","フィルターに入れ湯を注ぐ","サーバーへ移す"],"current":0}\n'
               "まず豆を挽きます。\n次にフィルターに入れて、お湯を注ぎます。\n最後にサーバーへ移します。\nやけどに注意してください。")
        a, b, s, hub, shown = self.make([ans])
        a.handle_text("コーヒーの淹れ方を手順で教えて")
        self.assertEqual(s.said, ["まず豆を挽きます。", "次にフィルターに入れて、お湯を注ぎます。",
                                  "最後にサーバーへ移します。やけどに注意してください。"])
        currents = [sc.visual["data"]["current"] for sc in a.deck]
        self.assertEqual(currents, [0, 1, 2])  # 手順より文が多いときは、最後の手順のまま話す
        self.assertEqual([x[:2] for x in shown], [("steps", 0), ("steps", 1), ("steps", 2)])

        # 声での操作：戻って・次 で手順ごとに聞ける
        a.handle_text("戻って")
        self.assertEqual(s.said[-1], "次にフィルターに入れて、お湯を注ぎます。")
        self.assertEqual(hub.state["scene"]["data"]["current"], 1)

        # チャットには、手順の画面を1つだけ出す
        self.assertEqual(len(chat_scenes(a.deck)), 1)

    def test_other_scenes_keep_one_scene(self):
        ans = '@画面 table {"title":"比べ","columns":["a"],"rows":[["b"]]}\nひとつめ。\nふたつめ。'
        a, b, s, hub, shown = self.make([ans])
        a.handle_text("比べて")
        self.assertEqual(len(a.deck), 1)
        self.assertEqual(a.deck[0].speech, "ひとつめ。ふたつめ。")


if __name__ == "__main__":
    unittest.main()
