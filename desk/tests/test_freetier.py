"""無料枠の多段（Gemini → Groq などの無料枠 → Claude）"""

import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from pathlib import Path

from ray import config, freetier, local
from tests.test_local import FakeClaude, FakeGeminiHttp, gemini

NOON = datetime(2026, 12, 4, 12, 0, tzinfo=local.JST)
KEYS = {"GROQ_API_KEY": "g", "MISTRAL_API_KEY": "m", "CLOUDFLARE_AI_TOKEN": "c", "CLOUDFLARE_ACCOUNT_ID": "acc"}


def cfg():
    c = config.load("/nonexistent.toml")
    c["cmd_dir"] = "/tmp"
    return c


def training(c, *names):
    """names の段を「学習に使う段」にする。学習しうる段の代表として groq を使うテストのため（既定では groq は学習しない段）"""
    for t in c["free"]["tiers"]:
        if t["name"] in names:
            t["no_training"] = False
    return c


def oai(*pieces):
    """OpenAI 互換の流れ（SSE）"""
    lines = [b"data: " + json.dumps({"choices": [{"delta": {"content": p}}]}).encode() for p in pieces]
    lines.append(b"data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 50, "completion_tokens": 9}}).encode())
    lines.append(b"data: [DONE]")
    return io.BytesIO(b"\n".join(lines) + b"\n")


class FakeHttp:
    """段の URL ごとの答え。int ならその番号の HTTP エラー、list なら流す文"""

    def __init__(self, answers: dict):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls = []
        self.urls = []

    def __call__(self, req, timeout=None):
        name = next((k for k in self.answers if k in req.full_url), None)
        if name is None:
            raise urllib.error.URLError("この段は用意していない")
        self.calls.append((name, json.loads(req.data), dict(req.header_items())))
        self.urls.append(req.full_url)
        a = self.answers[name].pop(0)
        if isinstance(a, tuple):  # (番号, ヘッダー)
            raise urllib.error.HTTPError(req.full_url, a[0], "err", a[1], None)
        if isinstance(a, int):
            raise urllib.error.HTTPError(req.full_url, a, "err", {}, None)
        return oai(*a)


def free(http, c=None, env=KEYS, store=None, now=lambda: NOON):
    return freetier.FreeTierBrain(c or cfg(), urlopen=http, env=env, store=store, now=now)


class FreeTierTest(unittest.TestCase):
    def test_first_ready_tier_answers(self):
        http = FakeHttp({"groq": [["こんにちは。", "元気です。"]]})
        f = free(http)
        said = []
        self.assertEqual(f.ask([], "やあ", said.append), "こんにちは。 元気です。")
        self.assertEqual(said, ["こんにちは。", "元気です。"])
        self.assertEqual(f.last_by, "groq")
        self.assertEqual(f.last_usage["input"], 50)
        name, body, headers = http.calls[0]
        self.assertEqual(body["model"], "openai/gpt-oss-120b")
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertTrue(body["stream"])
        self.assertEqual(headers["Authorization"], "Bearer g")

    def test_summarize_only_named_tier_with_given_system(self):  # 検索結果の要約の予備（2026-12-21）
        http = FakeHttp({"cloudflare": [["まとめです。"]]})
        f = free(http)
        said = []
        self.assertEqual(f.summarize("検索結果：吉村家", [("前の質問", "前の答え")], "家系は？", said.append,
                                     only=["cloudflare"]), "まとめです。")
        self.assertEqual(f.last_by, "cloudflare")
        name, body, _ = http.calls[0]
        self.assertEqual(name, "cloudflare")
        self.assertEqual(body["messages"][0], {"role": "system", "content": "検索結果：吉村家"})
        self.assertEqual(body["messages"][-1], {"role": "user", "content": "家系は？"})
        self.assertEqual(len(http.calls), 1)  # Groq などほかの段には聞かない

    def test_limit_moves_to_next_and_is_remembered(self):
        with tempfile.TemporaryDirectory() as d:
            store = Path(d) / "free-count.json"
            http = FakeHttp({"groq": [429], "mistral": [["ミストラルです。"], ["また。"]]})
            f = free(http, store=store)
            self.assertEqual(f.ask([], "やあ", lambda t: None), "ミストラルです。")
            self.assertEqual(f.last_by, "mistral")
            self.assertEqual(f.tried, [{"name": "groq", "result": "limit"}, {"name": "mistral", "result": "ok"}])
            # 起動し直しても、その日は上限の段を試さない
            f2 = free(http, store=store)
            f2.ask([], "もう一回", lambda t: None)
            self.assertEqual([n for n, _, _ in http.calls], ["groq", "mistral", "mistral"])
            # 次の日（日本時間9時を過ぎたら）は戻る
            f3 = free(FakeHttp({"groq": [["戻りました。"]]}), store=store,
                      now=lambda: datetime(2026, 12, 5, 9, 30, tzinfo=local.JST))
            self.assertEqual(f3.ask([], "やあ", lambda t: None), "戻りました。")

    def test_per_minute_limit_rests_only_briefly(self):
        # Groq の1分あたりの上限（retry-after つき）では、その日は止めず、その秒数だけ休む
        t = [NOON]
        http = FakeHttp({"groq": [(429, {"retry-after": "20"}), ["戻りました。"]], "mistral": [["ミストラルです。"], ["また。"]]})
        f = free(http, now=lambda: t[0])
        self.assertEqual(f.ask([], "やあ", lambda t: None), "ミストラルです。")
        self.assertEqual(f.ask([], "もう一回", lambda t: None), "また。")  # 休んでいる間は飛ばす
        t[0] = NOON + timedelta(seconds=30)
        self.assertEqual(f.ask([], "やあ", lambda t: None), "戻りました。")
        self.assertFalse(f._st(f.tiers()[0])["exhausted"])

    def test_skips_tiers_without_key_or_model(self):
        # openrouter は既定でモデルが空
        f = free(FakeHttp({}), env={"OPENROUTER_API_KEY": "o"})
        self.assertEqual([t["name"] for t in f.available()], [])
        # cloudflare は URL のアカウント ID も要る
        f = free(FakeHttp({}), env={"CLOUDFLARE_AI_TOKEN": "c"})
        self.assertEqual([t["name"] for t in f.available()], [])
        f = free(FakeHttp({}), env={"CLOUDFLARE_AI_TOKEN": "c", "CLOUDFLARE_ACCOUNT_ID": "acc"})
        self.assertEqual([t["name"] for t in f.available()], ["cloudflare"])

    def test_cloudflare_url_uses_account_id(self):
        http = FakeHttp({"cloudflare": [["クラウドフレアです。"]]})
        f = free(http, env={"CLOUDFLARE_AI_TOKEN": "c", "CLOUDFLARE_ACCOUNT_ID": "acc123"})
        f.ask([], "やあ", lambda t: None)
        self.assertEqual(f.last_by, "cloudflare")
        self.assertIn("/accounts/acc123/ai/v1/chat/completions", http.urls[0])
        self.assertNotIn("reasoning_effort", http.calls[0][1])  # Groq だけの追加は送らない

    def test_dropped_tiers_are_gone(self):
        names = [t["name"] for t in cfg()["free"]["tiers"]]
        self.assertEqual(names, ["groq", "mistral", "cloudflare", "openrouter"])

    def test_daily_limit(self):
        c = cfg()
        c["free"]["tiers"][0]["daily_limit"] = 1
        http = FakeHttp({"groq": [["1回目。"]], "mistral": [["2回目。"]]})
        f = free(http, c=c)
        f.ask([], "a", lambda t: None)
        f.ask([], "b", lambda t: None)
        self.assertEqual(f.last_by, "mistral")

    def test_handoff_and_max_tiers(self):
        http = FakeHttp({"groq": [["@クロード"]], "mistral": [["@クロード"]], "cloudflare": [["クラウドフレアです。"]]})
        f = free(http)
        self.assertIsNone(f.ask([], "a", lambda t: None, max_tiers=2))
        self.assertEqual([n for n, _, _ in http.calls], ["groq", "mistral"])


def hybrid(gem_http, free_http, c=None, env=KEYS):
    c = c or cfg()
    claude = FakeClaude()
    g = gemini(gem_http, now=lambda: NOON)
    g.cfg = c
    f = free(free_http, c=c, env=env)
    return local.HybridBrain(c, claude, gemini=g, free=f), claude


class RouteTest(unittest.TestCase):
    def test_local_llm_is_off_by_default(self):
        self.assertFalse(cfg()["local"]["enabled"])

    def gemini_first(self):
        c = cfg()
        c["free"]["first"] = []  # 前の順（Gemini → 無料枠）
        return c

    def test_gemini_limit_falls_to_free_tier(self):
        h, claude = hybrid(FakeGeminiHttp([429]), FakeHttp({"groq": [["パリです。"]]}), c=self.gemini_first())
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual((res.answer, res.by), ("パリです。", "groq"))
        self.assertEqual(claude.calls, [])
        # 答えた段の名前は、次の話でも外に渡してよいやり取りとして残る
        self.assertEqual(h.history[-1][2], "groq")

    def test_gemini_handoff_goes_straight_to_claude(self):
        http = FakeHttp({"groq": [["ここには来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["@クロード"]]), http, c=training(self.gemini_first(), "groq"))
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(http.calls, [])

    def test_gemini_search_handoff_goes_to_search(self):
        # 「@検索」（今の情報を調べないと答えられない）なら、Codex・Claude の前に検索の経路へ（2026-12-06）
        http = FakeHttp({"groq": [["ここには来ません。"]]})
        gem = FakeGeminiHttp([["@検索"], ["改装は終わって、営業しています。"]])
        h, claude = hybrid(gem, http, c=self.gemini_first())
        res = h.ask("みなとみらいの万葉倶楽部ってまだあるの？", lambda t: None)
        self.assertEqual(res.by, "gemini")
        self.assertEqual(res.answer, "改装は終わって、営業しています。")
        self.assertIn("tools", gem.bodies[-1])  # 2回目は検索つき
        self.assertEqual(claude.calls, [])

    def test_voice_answers_try_at_most_two_tiers(self):
        # だめな段で待ちが積み上がらないよう、声の即答は2段まで（2026-12-05 に3段から変えた）
        http = FakeHttp({"groq": [500], "mistral": [500], "cloudflare": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([503]), http, c=self.gemini_first())
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual([n for n, _, _ in http.calls], ["groq"])

    def test_groq_answers_before_gemini(self):
        gem = FakeGeminiHttp([["来ません。"]])
        h, claude = hybrid(gem, FakeHttp({"groq": [["パリです。"]]}))
        res = h.ask("フランスの首都は？", lambda t: None)
        self.assertEqual((res.answer, res.by), ("パリです。", "groq"))
        self.assertEqual((gem.bodies, claude.calls), ([], []))

    def test_groq_failure_falls_to_gemini_then_claude(self):
        http = FakeHttp({"groq": [500, 500], "mistral": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["パリです。"], 503]), http)
        self.assertEqual(h.ask("フランスの首都は？", lambda t: None).by, "gemini")
        # Groq も Gemini もだめなら、ほかの段（Mistral）は試さずに Claude（2段まで）
        self.assertEqual(h.ask("イタリアの首都は？", lambda t: None).by, "claude")
        self.assertEqual([n for n, _, _ in http.calls], ["groq", "groq"])

    def test_groq_handoff_skips_gemini(self):
        gem = FakeGeminiHttp([["来ません。"]])
        h, claude = hybrid(gem, FakeHttp({"groq": [["@クロード"]]}))
        self.assertEqual(h.ask("フランスの首都は？", lambda t: None).by, "claude")
        self.assertEqual(gem.bodies, [])

    def test_screen_rules_like_gemini(self):
        # Gemini と同じく、説明や手順には画面（手順・表・図）をつけるよう頼む。記録を渡すときは付けない
        http = FakeHttp({"groq": [["はい。"], ["はい。"]]})
        f = free(http)
        f.ask([], "カレーの作り方", lambda t: None)
        f.ask([], "最近の体重", lambda t: None, data="体重 60kg")
        systems = [body["messages"][0]["content"] for _, body, _ in http.calls]
        self.assertIn("@画面", systems[0])
        self.assertNotIn("@画面", systems[1])

    def test_sends_user_agent(self):
        # Groq は Python の既定の User-Agent を弾く（403・error code 1010）
        http = FakeHttp({"groq": [["はい。"]]})
        free(http).ask([], "やあ", lambda t: None)
        headers = {k.lower(): v for k, v in http.calls[0][2].items()}
        self.assertNotIn("python", headers["user-agent"].lower())

    # 2026-12-21 決定：線引きは「無料か」ではなく「学習に使うか」。持ち主の記録は、学習に使わない段（既定は cloudflare）には渡してよい。
    # 学習に使う段（Gemini など。ここでは groq を学習に使う段の役にする）には、これまでどおり渡さない
    def test_health_never_reaches_training_tiers(self):
        gem = FakeGeminiHttp([["来ません。"]])
        http = FakeHttp({"groq": [["来ません。"]], "cloudflare": [["体重は横ばいです。"], ["体重は横ばいです。"]]})
        h, claude = hybrid(gem, http, c=training(cfg(), "groq"))
        res = h.ask("最近の体重どう？", lambda t: None)
        self.assertIn(res.by, ("cloudflare", "claude"))
        self.assertEqual(gem.bodies, [])
        self.assertEqual({c[0] for c in http.calls} - {"cloudflare"}, set())

    def test_private_data_never_reaches_training_tiers(self):
        http = FakeHttp({"groq": [["来ません。"]], "cloudflare": [["記録には見当たりません。"]] * 6})
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http, c=training(cfg(), "groq"))
        for q in ["今日の予定は？", "口座の残高", "仕事の資料"]:
            self.assertIn(h.ask(q, lambda t: None).by, ("cloudflare", "claude"), q)
        self.assertEqual({c[0] for c in http.calls} - {"cloudflare"}, set())

    def test_private_data_stays_in_when_no_tier_is_no_training(self):
        http = FakeHttp({"groq": [["来ません。"]], "cloudflare": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http)
        for t in h.free.c["tiers"]:
            t["no_training"] = False
        for q in ["今日の予定は？", "口座の残高", "最近の体重どう？"]:
            self.assertEqual(h.ask(q, lambda t: None).by, "claude", q)
        self.assertEqual(http.calls, [])


if __name__ == "__main__":
    unittest.main()
