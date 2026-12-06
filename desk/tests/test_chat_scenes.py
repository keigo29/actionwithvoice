import json
import unittest

from ray import app, local, scenes, talklog


class ChatScenesTest(unittest.TestCase):
    # チャットでも、プレゼンテーションのように図・表・カードを出す（2026-12-06）

    def test_rules_allow_screen_in_chat(self):
        self.assertIn("@画面", local.CHAT_RULES)
        self.assertNotIn("指示は書かない", local.CHAT_RULES)
        note = local.chat_note()
        self.assertIn("@画面 種類 {JSON}", note)  # format で括弧が消えない
        self.assertNotIn("指示は書かない", note)

    def test_screen_lite_in_chat_has_no_sentence_limit(self):
        cfg = {"ui": {"enabled": True}}
        self.assertIn(local.LITE_SPEECH, local.screen_lite(cfg))
        local.STYLE.chat = True
        try:
            lite = local.screen_lite(cfg)
            self.assertIn("@画面", lite)
            self.assertNotIn("1〜3文", lite)
            self.assertEqual(local.screen_lite(cfg, data="持ち主のデータ"), "")
        finally:
            local.STYLE.chat = False

    def test_chat_scenes_keeps_only_what_chat_can_show(self):
        deck = scenes.parse("@画面 table {\"title\":\"比べ\",\"columns\":[\"a\"],\"rows\":[[\"1\"]]}\nこうです。")
        deck[0].visual = {"kind": "table", "data": dict(deck[0].params)}
        web = scenes.Scene(kind="web", visual={"kind": "web", "data": {"url": "https://example.com", "shot": "/shot/x.png", "shot_pending": True}})
        bad = scenes.Scene(kind="todos", visual={"kind": "todos", "data": {"error": "作れませんでした"}})
        confirm = scenes.Scene(kind="confirm", visual={"kind": "confirm", "data": {"text": "よいですか"}})
        out = app.chat_scenes([deck[0], web, bad, confirm, scenes.Scene(speech="絵の無い場面")])
        self.assertEqual([x["kind"] for x in out], ["table", "web"])
        self.assertEqual(out[0]["data"]["title"], "比べ")
        self.assertEqual(out[1]["data"], {"url": "https://example.com"})  # 写真の場所は渡さない
        many = [scenes.Scene(kind="steps", visual={"kind": "steps", "data": {"steps": ["a"]}}) for _ in range(9)]
        self.assertEqual(len(app.chat_scenes(many)), app.CHAT_SCENE_MAX)

    def test_answer_line_carries_scenes(self):
        sc = [{"kind": "steps", "data": {"title": "手順", "steps": ["a", "b"]}}]
        item = talklog.parse("💬 " + json.dumps({"text": "こうします。", "by": "claude", "scenes": sc}, ensure_ascii=False))
        self.assertEqual(item["scenes"], sc)
        self.assertNotIn("scenes", talklog.parse("💬 " + json.dumps({"text": "はい。"})))

    def test_free_tier_answer_keeps_line_breaks(self):
        # Groq の答えの箇条書き・表が、1行につぶれていた（2026-12-06）
        out = local._Sentences(lambda t: None)
        for piece in ["### 手順\n- 豆を", "計る\n- お湯を注ぐ。そのあと", "待つ。\n\n| a | b |\n|---|---|\n| 1 | 2 |"]:
            out.feed(piece)
        out.finish()
        self.assertEqual(out.answer, "### 手順\n- 豆を計る\n- お湯を注ぐ。 そのあと待つ。\n\n| a | b |\n|---|---|\n| 1 | 2 |")

    def test_chat_lite_says_do_not_repeat(self):
        local.STYLE.chat = True
        try:
            self.assertIn("くり返さない", local.screen_lite({"ui": {"enabled": True}}))
        finally:
            local.STYLE.chat = False


if __name__ == "__main__":
    unittest.main()
