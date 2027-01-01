"""振り分けの分類モデル（段階2）：ルールで決まらない質問だけ、モデルの当てで「外に出さない」側に寄せる・検索を先に試す"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ray import intent
from tests.test_freetier import FakeGeminiHttp, FakeHttp, cfg, training
from tests.test_owner_gate import hybrid

MONEY_Q = "スタバ代そろそろやばい？"   # ルールでは決まらない（お金の言葉が入っていない）
SEARCH_Q = "ロピアの日曜セールってある？"  # ルールでは決まらない（調べての言葉が入っていない）
PLAIN_Q = "光の速さは？"


def tiny_model() -> intent.IntentModel:
    return intent.IntentModel(["money", "search", "general"], [0.0, 0.0, 0.0],
                              {"スタバ": [40.0, 0.0, 0.0], "ロピ": [0.0, 40.0, 0.0], "光": [0.0, 0.0, 40.0]})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        path = Path(self.tmp.name) / "model.json"
        tiny_model().save(path)
        self.c = training(cfg(), "groq")  # groq は「学習しうる段」の役
        self.c["intent"] = {"enabled": True, "use": True, "model": str(path), "min_p": 0.85, "search": True}


class PickupTest(Base):
    def test_only_when_rule_is_silent(self):
        self.assertEqual(intent.pickup(self.c, MONEY_Q)["do"], "mine")
        self.assertEqual(intent.pickup(self.c, SEARCH_Q)["do"], "search")
        self.assertEqual(intent.pickup(self.c, PLAIN_Q), {})  # general：振り分けは変えない
        self.assertEqual(intent.pickup(self.c, "明日の天気は？"), {})  # ルールで決まる

    def test_off_low_p_and_broken_model(self):
        for over in ({"use": False}, {"enabled": False}, {"min_p": 0.9999}):
            c = {**self.c, "intent": {**self.c["intent"], **over}}
            self.assertEqual(intent.pickup(c, MONEY_Q), {}, over)
        c = {**self.c, "intent": {**self.c["intent"], "search": False}}
        self.assertEqual(intent.pickup(c, SEARCH_Q), {})
        self.assertEqual(intent.pickup(c, MONEY_Q)["do"], "mine")  # 外に出さない側への寄せは残す
        Path(self.c["intent"]["model"]).write_text("{壊れた", encoding="utf-8")
        intent._CACHE.clear()
        self.assertEqual(intent.pickup(self.c, MONEY_Q), {})

    def test_cmd_labels_are_private_but_not_mine(self):
        with mock.patch.object(intent.IntentModel, "predict", return_value=("cmd_read", 0.95)):
            self.assertEqual(intent.pickup(self.c, MONEY_Q)["do"], "private")
        with mock.patch.object(intent.IntentModel, "predict", return_value=("chat", 0.99)):
            self.assertEqual(intent.pickup(self.c, MONEY_Q), {})


class RouteTest(Base):
    def test_money_guess_skips_free_tiers_gemini_and_search(self):
        http, gem = FakeHttp({"groq": [["来ません。"]]}), FakeGeminiHttp([["来ません。"]])
        h, claude = hybrid(gem, http, c=self.c)
        h.search = type("S", (), {"ask": lambda *a, **k: self.fail("検索に渡した")})()
        res = h.ask(MONEY_Q, lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(http.calls, [])
        self.assertEqual(h.last_intent["label"], "money")

    def test_money_question_is_not_sent_as_history_later(self):
        http = FakeHttp({"groq": [["パリです。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http, c=self.c)
        first = h.ask(MONEY_Q, lambda t: None)
        h.ask(PLAIN_Q, lambda t: None, session_id=first.session_id)
        self.assertNotIn("スタバ", str(http.calls[0][1]["messages"]))  # Claude の答えごと外に渡さない

    def test_search_guess_tries_search_before_free_tiers(self):
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http, c=self.c)
        seen = []

        def fake_search(text, history, on_text):
            seen.append(text)
            return h._done(text, "日曜はセールです。", "search"), {"route": "fake"}
        h._search = fake_search
        res = h.ask(SEARCH_Q, lambda t: None)
        self.assertEqual((res.by, seen), ("search", [SEARCH_Q]))
        self.assertEqual(http.calls, [])

    def test_plain_question_unchanged(self):
        http = FakeHttp({"groq": [["秒速30万キロです。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http, c=self.c)
        self.assertEqual(h.ask(PLAIN_Q, lambda t: None).by, "groq")
        self.assertEqual(h.last_intent, {})

    def test_off_means_free_tier_as_before(self):
        self.c["intent"]["use"] = False
        http = FakeHttp({"groq": [["気をつけて。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http, c=self.c)
        self.assertEqual(h.ask(MONEY_Q, lambda t: None).by, "groq")


class LogTest(Base):
    def test_pick_goes_into_the_log(self):
        from ray.app import Assistant
        from ray.ui import StateHub
        from tests.test_ray import FakeBrain, FakeSpeaker
        b = FakeBrain(["答えです", "秒速30万キロです"])
        b.last_intent = {"label": "money", "p": 0.97, "do": "mine"}
        logs = []
        a = Assistant(self.c, b, FakeSpeaker(), StateHub(), log=lambda c, q, ans, extra=None: logs.append(extra))
        a.handle_text(MONEY_Q)
        self.assertEqual(logs[0]["intent_pick"]["label"], "money")
        b.last_intent = {}
        a.handle_text(PLAIN_Q)
        self.assertNotIn("intent_pick", logs[1])


class CheckTest(Base):
    def test_report_counts_picks_and_reasks(self):
        logs = [{"question": MONEY_Q, "intent": "money", "intent_p": 0.99, "datetime": "2026-12-14T10:00:00",
                 "intent_pick": {"label": "money", "p": 0.99, "do": "mine"}},
                {"question": "違う、調べて", "datetime": "2026-12-14T10:00:30"},
                {"question": SEARCH_Q, "intent": "search", "intent_p": 0.99, "datetime": "2026-12-14T11:00:00",
                 "intent_pick": {"label": "search", "p": 0.99, "do": "search"}}]
        with mock.patch("ray.intent.load_logs", return_value=logs):
            report = intent.check_report(self.c)
        self.assertIn("モデルの当てで振り分けたもの 2件（直後に言い直し 1件）", report)
        self.assertIn("言い直し：money", report)


class OverrideTest(Base):
    """段階3：ルールが外に出す側と決めても、モデルがお金などと強く当てたら外に出さない（逆向きはしない）"""
    SEARCH_RULE_Q = "万葉倶楽部 改装とかやってんの？"  # ルールでは search

    def setUp(self):
        super().setUp()
        self.c["intent"]["override"] = True

    def guess(self, text, label, p):
        with mock.patch.object(intent.IntentModel, "predict", return_value=(label, p)):
            return intent.pickup(self.c, text)

    def test_private_guess_overrides_outside_rules(self):
        got = self.guess(self.SEARCH_RULE_Q, "money", 0.95)
        self.assertEqual((got["do"], got["over"]), ("mine", "search"))
        self.assertEqual(self.guess("こんにちは", "cmd_read", 0.95)["do"], "private")
        self.assertEqual(self.guess("明日の天気は？", "schedule", 0.95)["over"], "weather")

    def test_never_toward_outside_and_needs_higher_p(self):
        self.assertEqual(self.guess(self.SEARCH_RULE_Q, "money", 0.88), {})  # min_p は超えても override_min_p 未満
        self.assertEqual(self.guess("こんにちは", "search", 0.99), {})  # 外に出す向き・別の外の段へは変えない
        self.assertEqual(self.guess(self.SEARCH_RULE_Q, "general", 0.99), {})
        self.assertEqual(self.guess("Pythonのコードのバグを直して", "money", 0.99), {})  # コードの話は上書きしない
        self.c["intent"]["override"] = False
        self.assertEqual(self.guess(self.SEARCH_RULE_Q, "money", 0.99), {})

    def test_route_keeps_it_inside(self):
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http, c=self.c)
        h.search = type("S", (), {"ask": lambda *a, **k: self.fail("検索に渡した")})()
        with mock.patch.object(intent.IntentModel, "predict", return_value=("money", 0.95)):
            res = h.ask(self.SEARCH_RULE_Q, lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(http.calls, [])
        self.assertEqual(h.last_intent["over"], "search")

    def test_report_shows_overrides(self):
        logs = [{"question": self.SEARCH_RULE_Q, "datetime": "2026-12-14T10:00:00",
                 "intent_pick": {"label": "money", "p": 0.95, "do": "mine", "over": "search"}}]
        with mock.patch("ray.intent.load_logs", return_value=logs):
            report = intent.check_report(self.c)
        self.assertIn("うち段階3（ルールより外に出さない側を取った）1件", report)
        self.assertIn("search → money", report)


if __name__ == "__main__":
    unittest.main()
