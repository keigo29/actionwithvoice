"""検索の受け皿：検索 API（Tavily）→ Gemini 無料枠で要約 → Claude"""

import json
import tempfile
import unittest
import urllib.error
from datetime import datetime
from pathlib import Path

from ray import brain, cmdlog, config, local, search
from ray.app import Assistant
from ray.ui import StateHub
from tests.test_local import FakeClaude, FakeResp, chat_stream, sse

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=local.JST)
KEY = "tvly-secret-key"
RAMEN = [
    {"title": "吉村家 - 横浜家系ラーメンの総本山", "url": "https://example.com/yoshimuraya", "content": "横浜駅西口から徒歩8分。家系ラーメンの元祖、吉村家。"},
    {"title": "杉田家 | 家系ラーメン", "url": "https://example.jp/sugitaya", "content": "新杉田駅すぐ。朝5時から営業する家系の名店、杉田家。"},
]


class FakeNet:
    """urlopen の代わり。Tavily・Gemini・Ollama に答える"""

    def __init__(self, tavily=None, gemini=None, ollama=None):
        self.tavily = list(tavily or [])
        self.gemini = list(gemini or [])
        self.ollama = list(ollama or [])
        self.calls = []

    def __call__(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        body = json.loads(req.data) if not isinstance(req, str) and req.data else None
        self.calls.append((url, body, dict(req.header_items()) if not isinstance(req, str) else {}))
        if "tavily" in url:
            r = self.tavily.pop(0)
            if isinstance(r, int):
                raise urllib.error.HTTPError(url, r, "err", {}, None)
            return FakeResp(json.dumps({"results": r}).encode())
        if "generativelanguage" in url:
            r = self.gemini.pop(0)
            if isinstance(r, int):
                raise urllib.error.HTTPError(url, r, "err", {}, None)
            return sse(*r)
        if url.endswith("/api/ps"):
            return FakeResp(json.dumps({"models": [{"name": "qwen2.5:7b"}]}).encode())
        if url.endswith("/api/generate"):
            return FakeResp(b'{"done":true}')
        r = self.ollama.pop(0)
        if isinstance(r, int):
            raise urllib.error.HTTPError(url, r, "err", {}, None)
        return chat_stream(*r)

    def urls(self, part):
        return [c for c in self.calls if part in c[0]]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config.load("/nonexistent.toml")
        self.cfg["cmd_dir"] = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def hybrid(self, net, tavily_key=KEY, gemini_key="g"):
        c = self.cfg
        claude = FakeClaude()
        lb = local.LocalBrain(c, urlopen=net)
        gem = local.GeminiBrain(c, urlopen=net, now=lambda: NOW, env={"GEMINI_API_KEY": gemini_key} if gemini_key else {})
        sb = search.SearchBrain(c, gem, urlopen=net, env={"TAVILY_API_KEY": tavily_key} if tavily_key else {},
                                now=lambda: NOW)
        return local.HybridBrain(c, claude, lb, gem, search=sb), claude


class FakeBackup:
    """無料枠の多段（FreeTierBrain）の代わり：要約の予備"""

    def __init__(self, answer="Cloudflare のまとめです。", ready=("cloudflare",)):
        self.answer, self.ready, self.calls, self.last_by = answer, ready, [], None

    def available(self):
        return [{"name": n} for n in self.ready]

    def summarize(self, system, history, text, on_text, only=None, cut=None):
        self.calls.append((system, only))
        self.last_by = only[0]
        on_text(self.answer)
        return self.answer


class BackupTest(Base):
    def brain(self, net, backup, gemini_key="g"):
        gem = local.GeminiBrain(self.cfg, urlopen=net, now=lambda: NOW, env={"GEMINI_API_KEY": gemini_key} if gemini_key else {})
        return search.SearchBrain(self.cfg, gem, urlopen=net, env={"TAVILY_API_KEY": KEY}, now=lambda: NOW, backup=backup)

    def test_cloudflare_summarizes_when_gemini_fails(self):
        net, b = FakeNet(tavily=[RAMEN, []], gemini=[429]), FakeBackup()
        found = self.brain(net, b).ask("近くの家系ラーメン", [], lambda t: None)
        self.assertEqual((found.answer, found.by), ("Cloudflare のまとめです。", "cloudflare"))
        self.assertIn("吉村家", b.calls[0][0])  # 検索結果を渡している
        self.assertEqual(b.calls[0][1], ["cloudflare"])

    def test_cloudflare_when_gemini_has_no_key(self):
        net, b = FakeNet(tavily=[RAMEN, []]), FakeBackup()
        found = self.brain(net, b, gemini_key="").ask("近くの家系ラーメン", [], lambda t: None)
        self.assertEqual(found.by, "cloudflare")

    def test_no_backup_goes_to_claude(self):
        net = FakeNet()
        found = self.brain(net, FakeBackup(ready=()), gemini_key="").ask("近くの家系ラーメン", [], lambda t: None)
        self.assertTrue(found.to_claude)
        self.assertEqual(net.urls("tavily"), [])  # まとめ役がいなければ、検索の枠も使わない


class RouteTest(Base):
    def test_tavily_then_gemini_summary_with_real_names(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["近くの家系なら、横浜駅の吉村家と、新杉田駅の杉田家があります。"]])
        h, claude = self.hybrid(net)
        said = []
        res = h.ask("近くの家系ラーメン教えて", said.append)
        self.assertIn("吉村家", res.answer)
        self.assertEqual(claude.calls, [])
        url, body, headers = net.urls("tavily")[0]
        self.assertEqual(body["query"], "横浜 家系ラーメン")  # 「近く」は場所の名前に
        self.assertEqual(body["search_depth"], "basic")      # 1クレジット
        self.assertEqual(headers["Authorization"], f"Bearer {KEY}")
        # Gemini には検索結果を渡して要約させる。Google 検索は使わない（枠を温存）
        g = net.urls("generativelanguage")[0][1]
        self.assertNotIn("tools", g)
        self.assertIn("吉村家", g["systemInstruction"]["parts"][0]["text"])
        self.assertIn("3文まで", g["systemInstruction"]["parts"][0]["text"])
        self.assertTrue(said[-1].startswith("@画面 sources"))  # 調べたページを画面に
        log = res.search
        self.assertEqual(log["route"], "tavily+gemini")
        self.assertEqual(log["results"][0]["url"], "https://example.com/yoshimuraya")
        self.assertEqual(res.by, "gemini")

    def test_gemini_stopped_goes_to_claude_without_spending_search(self):
        self.cfg["gemini"]["enabled"] = False
        net = FakeNet()
        h, claude = self.hybrid(net)
        res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(net.urls("tavily"), [])   # 要約できないので、検索 API の枠も使わない
        self.assertEqual([u for u, _, _ in net.calls if u.endswith("/api/chat")], [])  # ローカルでは要約しない
        self.assertEqual((res.search["route"], res.search["error"]), ("claude", "gemini_unavailable"))

    def test_gemini_quota_goes_to_claude(self):
        net = FakeNet(tavily=[RAMEN], gemini=[429])
        h, claude = self.hybrid(net)
        res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(len(net.urls("generativelanguage")), 1)  # Gemini の検索はもう試さない
        self.assertEqual((res.search["route"], res.search["error"]), ("claude", "summary_failed"))
        # 次からは、枠が戻るまで Tavily も呼ばない
        n = len(net.urls("tavily"))  # はじめの検索と、公式を探す検索
        h.ask("近くのカフェを調べて", lambda t: None)
        self.assertEqual(len(net.urls("tavily")), n)

    def test_summary_error_goes_to_claude(self):
        net = FakeNet(tavily=[RAMEN], gemini=[500])
        h, claude = self.hybrid(net)
        res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual([u for u, _, _ in net.calls if u.endswith("/api/chat")], [])
        self.assertEqual(res.search["route"], "claude")

    def test_handoff_goes_straight_to_claude(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["@クロード"]])
        h, claude = self.hybrid(net)
        res = h.ask("インターネットでその店を検索して、予約できるか教えて", lambda t: None)
        self.assertEqual(len(claude.calls), 1)
        self.assertEqual(len(net.urls("generativelanguage")), 1)  # Gemini の検索も使わない
        self.assertEqual((res.search["route"], res.search["error"]), ("claude", "handoff"))

    def test_no_key_uses_old_gemini_search(self):
        net = FakeNet(gemini=[["吉村家が有名です。"]])
        h, _ = self.hybrid(net, tavily_key="")
        res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        self.assertEqual(net.urls("tavily"), [])
        self.assertEqual(net.urls("generativelanguage")[0][1]["tools"], [{"google_search": {}}])
        self.assertEqual(res.search["route"], "gemini_search")
        self.assertEqual(res.search["error"], "search_unavailable")

    def test_quota_exhausted_stops_for_the_month(self):
        net = FakeNet(tavily=[432], gemini=[["一つ目。"], ["二つ目。"]])
        h, _ = self.hybrid(net)
        h.ask("近くの家系ラーメン教えて", lambda t: None)
        h.ask("近くのカフェを調べて", lambda t: None)
        self.assertEqual(len(net.urls("tavily")), 1)  # 2回目は Tavily に行かない

    def test_no_results_falls_back(self):
        net = FakeNet(tavily=[[]], gemini=[["見つかりました。"]])
        h, _ = self.hybrid(net)
        res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        self.assertEqual(res.search["error"], "no_results")
        self.assertEqual(res.search["route"], "gemini_search")

    def test_deep_search_uses_search_api_first(self):  # Gemini の検索つきは無料枠で断られるようになった（2026-12-21）
        net = FakeNet(tavily=[RAMEN, []], gemini=[["比べるとこうです。"]])
        h, _ = self.hybrid(net)
        h.cfg["search"]["research"] = False  # 比べる調べものを Claude に回すのを切ったとき（2026-12-22 から既定は Claude）
        res = h.ask("吉村家と杉田家を比べて調べて", lambda t: None)
        self.assertTrue(net.urls("tavily"))
        self.assertNotIn("tools", net.urls("generativelanguage")[0][1])  # 要約だけ（検索つきは使わない）
        self.assertTrue(res.search["deep"])
        self.assertEqual(res.search["route"], "tavily+gemini")

    def test_bad_tavily_key_stops_asking(self):
        net = FakeNet(tavily=[401], gemini=[["グーグルで調べました。"], ["こんにちは。"]])
        h, _ = self.hybrid(net)
        h.ask("近くの家系ラーメン教えて", lambda t: None)
        self.assertTrue(h.search.bad_key)
        self.assertFalse(h.search.available())  # 作り直してもらうまで、Tavily には聞かない
        self.assertEqual(len(net.urls("tavily")), 1)

    def test_private_questions_are_never_searched(self):
        net = FakeNet()
        h, claude = self.hybrid(net)
        for t in h.free.c["tiers"]:
            t["no_training"] = False  # 学習に使わない段の流れは test_freetier・test_owner_gate で見る
        h.ask("明日の予定の店を調べて", lambda t: None)
        h.ask("家計の残高を調べて", lambda t: None)
        self.assertEqual(net.urls("tavily"), [])
        self.assertEqual(len(claude.calls), 2)

    def test_country_retry_and_news_topic(self):
        net = FakeNet(tavily=[400, RAMEN], gemini=[["今日のニュースです。"]])
        self.cfg["news"]["voice"] = False  # 声のニュース（RSS）を切って、検索 API の経路を確かめる
        h, _ = self.hybrid(net)
        h.ask("今日のニュースを教えて", lambda t: None)
        first, second = net.urls("tavily")[:2]
        self.assertEqual(first[1]["country"], "japan")
        self.assertNotIn("country", second[1])
        self.assertEqual(second[1]["topic"], "news")


OFFICIAL = [{"title": "営業時間・アクセス | 横浜美術館 公式サイト", "url": "https://yokohama.art.museum/visit/",
             "content": "開館時間をご案内します。", "raw_content": "ナビ\nメニュー\n開館時間 10:00〜18:00（入館は17:30まで）\n休館日 木曜日\n観覧料 一般 500円"}]
BLOG = [{"title": "横浜美術館に行ってきた！", "url": "https://ameblo.jp/someone/entry-1.html", "content": "9時から開いていました。",
         "raw_content": "開館時間は9時からでした（たぶん）", "published_date": "2023-04-01"}]


class VerifyTest(Base):
    """検索は、公式のページで確かめてから答える（2026-12-07）"""

    def test_official_page_is_judged_by_domain_and_title(self):
        self.assertTrue(search.is_official("https://www.city.yokohama.lg.jp/x", "お知らせ"))
        self.assertTrue(search.is_official("https://yokohama.art.museum/", "横浜美術館 公式サイト"))
        self.assertFalse(search.is_official("https://tabelog.com/x", "〇〇 公式"))  # 口コミのサイトは公式としない
        self.assertFalse(search.is_official("https://example.com/", "ブログ"))

    def test_finds_official_page_and_tells_summary_to_trust_it(self):
        net = FakeNet(tavily=[BLOG, OFFICIAL], gemini=[["公式サイトによると、横浜美術館は10時から18時です。"]])
        h, _ = self.hybrid(net)
        said = []
        res = h.ask("横浜美術館の開館時間を調べて", said.append)
        first, second = net.urls("tavily")
        self.assertEqual(first[1]["include_raw_content"], "text")   # ページの本文も取る
        self.assertEqual(second[1]["query"], first[1]["query"] + " 公式")  # 公式が無いので、もう1回だけ
        system = net.urls("generativelanguage")[0][1]["systemInstruction"]["parts"][0]["text"]
        self.assertLess(system.index("【公式】"), system.index("【公式ではない】"))  # 公式を先に渡す
        self.assertIn("開館時間 10:00〜18:00", system)                 # 本文から、質問に合う行
        self.assertNotIn("メニュー", system)
        self.assertIn("日付 2023-04-01", system)
        self.assertIn("【公式】のページの本文に書いてあるときだけ言い切る", system)
        self.assertEqual(res.search["official_search"], 1)
        self.assertTrue(res.search["results"][0]["official"])
        panel = json.loads(said[-1].split(" ", 2)[2])
        self.assertTrue(panel["items"][0]["official"])

    def test_does_not_claim_official_without_an_official_page(self):
        net = FakeNet(tavily=[BLOG, BLOG], gemini=[["公式サイトによると、9時から開いています。", "詳しくは公式サイトで確認してください。"]])
        h, _ = self.hybrid(net)
        said = []
        res = h.ask("横浜美術館の開館時間を調べて", said.append)
        spoken = "".join(x for x in said if not x.startswith("@画面 sources"))
        for text in (spoken, res.answer):
            self.assertIn("調べたページによると、9時から", text)
            self.assertNotIn("公式サイトによると", text)
            self.assertIn("詳しくは公式サイトで確認してください。", text)
        self.assertNotIn("公式サイトによると", h.history[-1][1])
        system = net.urls("generativelanguage")[0][1]["systemInstruction"]["parts"][0]["text"]
        self.assertIn("【公式】のページは無い", system)

    def test_keeps_official_claim_when_there_is_an_official_page(self):
        net = FakeNet(tavily=[OFFICIAL + BLOG], gemini=[["公式サイトによると、10時からです。"]])
        h, _ = self.hybrid(net)
        said = []
        self.assertIn("公式サイトによると", h.ask("横浜美術館の開館時間を調べて", said.append).answer)
        self.assertIn("公式サイトによると", said[0])
        system = net.urls("generativelanguage")[0][1]["systemInstruction"]["parts"][0]["text"]
        self.assertNotIn("【公式】のページは無い", system)

    def test_unclaim(self):
        for a, b in [
            ("公式サイトによると、日本経済新聞がまとめた予想は", "調べたページによると、日本経済新聞がまとめた予想は"),
            ("横浜美術館の公式サイトによると10時です。", "調べたページによると10時です。"),
            ("料金は、市の公式ホームページによれば500円です。", "料金は、調べたページによれば500円です。"),
            ("公式発表によると、来月です。", "調べたページによると、来月です。"),
            ("公式サイトを確認したところ、休みです。", "調べたページを確認したところ、休みです。"),
            ("公式サイトには、10時からと書いてあります。", "調べたページには、10時からと書いてあります。"),
            ("公式サイトでは500円です。", "調べたページでは500円です。"),
        ]:
            self.assertEqual(search.unclaim(a), b)
        for same in ["公式のページでは確かめられませんでした。", "詳しくは公式サイトで確認してください。", "公式サイトには書いてありませんでした。", "公式サイトは見つかりませんでした。",
                     "日経新聞の記事によると、上がりました。", "公式戦は来週です。", "公式ではない記事によると、9時です。", '@画面 table {"title": "公式サイトの料金", "rows": [["a", "b"]]}']:
            self.assertEqual(search.unclaim(same), same)

    def test_no_second_search_when_official_already_found(self):
        net = FakeNet(tavily=[OFFICIAL + BLOG], gemini=[["10時からです。"]])
        h, _ = self.hybrid(net)
        h.ask("横浜美術館の開館時間を調べて", lambda t: None)
        self.assertEqual(len(net.urls("tavily")), 1)

    def test_verify_can_be_turned_off(self):
        self.cfg["search"]["verify"] = False
        net = FakeNet(tavily=[BLOG], gemini=[["9時からです。"]])
        h, _ = self.hybrid(net)
        h.ask("横浜美術館の開館時間を調べて", lambda t: None)
        self.assertEqual(len(net.urls("tavily")), 1)
        self.assertNotIn("include_raw_content", net.urls("tavily")[0][1])

    def test_second_search_failure_still_answers(self):
        net = FakeNet(tavily=[BLOG, 500], gemini=[["9時からとあるブログに書いてありますが、公式のページでは確かめられませんでした。"]])
        h, claude = self.hybrid(net)
        res = h.ask("横浜美術館の開館時間を調べて", lambda t: None)
        self.assertIn("確かめられません", res.answer)
        self.assertEqual(claude.calls, [])

    def test_claude_and_gemini_search_are_told_to_check_official_pages(self):
        from ray import brain
        self.assertIn("WebFetch で開いて確かめてから答える", brain.VOICE_PROMPT)
        self.assertIn("公式のページでは確かめられませんでした", local.GEMINI_SEARCH_PROMPT)
        # Groq などの無料枠と Gemini（検索なし）は、変わりうる事実を覚えている知識で言い切らず、検索へ回す
        self.assertIn("覚えている知識だけで言い切らず「@検索」", local.GEMINI_PROMPT)


class QueryTest(unittest.TestCase):
    def test_near_and_follow_up(self):
        self.assertEqual(search.build_query("近くの家系ラーメン教えて", "上星川駅"), "上星川駅 家系ラーメン")
        self.assertEqual(search.build_query("上星川駅近くのラーメンを調べて", "横浜"), "上星川駅近くのラーメン")
        self.assertEqual(search.build_query("営業時間を調べて教えてほしい", "", "上星川駅 ラーメン"),
                         "上星川駅 ラーメン 営業時間")

    def test_near_from_config(self):
        cfg = config.load("/nonexistent.toml")
        sb = search.SearchBrain(cfg, None, env={})
        self.assertEqual(sb.near(), "横浜")  # 空なら [weather] place
        cfg["search"]["near"] = "上星川駅"
        self.assertEqual(sb.near(), "上星川駅")

    def test_key_from_config_or_env(self):
        cfg = config.load("/nonexistent.toml")
        self.assertFalse(search.SearchBrain(cfg, None, env={}).available())
        self.assertTrue(search.SearchBrain(cfg, None, env={"TAVILY_API_KEY": "k"}).available())
        cfg["search"]["api_key"] = "k2"
        self.assertEqual(search.SearchBrain(cfg, None, env={}).key, "k2")


class PresentTest(Base):
    """調べた答えも、何枚かの場面にする（2026-12-31）"""

    def system(self, text, chat=False):
        seen = []

        class Gem:
            def available(self): return True
            def summarize(self, system, history, asked, on_text): seen.append(system); return "答えです。"
        b = search.SearchBrain(self.cfg, Gem(), urlopen=FakeNet(tavily=[RAMEN, []]), env={"TAVILY_API_KEY": KEY}, now=lambda: NOW)
        local.STYLE.chat = chat
        try:
            b.ask(text, [], lambda t: None)
        finally:
            local.STYLE.chat = False
        return seen[0]

    def test_default_has_the_screen_rules(self):
        s = self.system("家系ラーメンを調べて")
        self.assertIn(brain.SEARCH_PRESENT, s)
        self.assertNotIn("全部で3文まで。", s)

    def test_brief_and_chat_do_not(self):
        s = self.system("家系ラーメンを手短に教えて")
        self.assertIn(brain.BRIEF_RULES, s)
        self.assertNotIn(brain.SEARCH_PRESENT, s)
        self.assertNotIn(brain.SEARCH_PRESENT, self.system("家系ラーメンを調べて", chat=True))

    def test_scenes_come_before_the_sources(self):
        net = FakeNet(tavily=[RAMEN, []], gemini=[['@画面 text {"title":"結論","body":"吉村家"}\n横浜駅の吉村家です。\n']])
        gem = local.GeminiBrain(self.cfg, urlopen=net, now=lambda: NOW, env={"GEMINI_API_KEY": "g"})
        got = []
        found = search.SearchBrain(self.cfg, gem, urlopen=net, env={"TAVILY_API_KEY": KEY}, now=lambda: NOW).ask("家系ラーメンを調べて", [], got.append)
        self.assertEqual(found.answer.strip(), "横浜駅の吉村家です。")
        self.assertTrue(got[0].startswith("@画面 text") and got[-1].startswith("@画面 sources"), got)


class LogTest(Base):
    def test_route_and_results_logged_without_key(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        logs = []

        class Speaker:
            def say(self, t, on_start=None): on_start and on_start()
            def stop(self): pass
            def wait(self, timeout=None): return True

        self.cfg["search"]["background"] = False  # その場で調べる流れの記録を見る（裏で調べるのは test_speedups）
        a = Assistant(self.cfg, h, Speaker(), StateHub(), log=lambda c, q, ans, extra=None: logs.append(extra))
        a.handle_text("近くの家系ラーメン教えて")
        p = cmdlog.write_qa(self.cfg["cmd_dir"], "q", "a", extra=logs[0])
        text = p.read_text(encoding="utf-8")
        data = json.loads(text)["search"]
        self.assertEqual(data["route"], "tavily+gemini")
        self.assertEqual(data["query"], "横浜 家系ラーメン")
        self.assertEqual([r["title"] for r in data["results"]], [r["title"] for r in RAMEN])
        self.assertNotIn(KEY, text)
        self.assertTrue(Path(p).parent.name == "ray")


if __name__ == "__main__":
    unittest.main()
