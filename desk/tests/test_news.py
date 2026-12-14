"""ニュースタブ：RSS・Atom の読み方、用語の一致、設定の書き方、危ない出どころの拒否"""

import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from ray import news

RSS = """<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
<item><title>生成AIの新しい話</title><link>https://example.com/a</link><pubDate>Mon, 08 Dec 2026 01:00:00 +0900</pubDate>
<description>&lt;p&gt;むずかしい話&lt;/p&gt;</description></item>
<item><title>危ないリンク</title><link>javascript:alert(1)</link></item></channel></rss>""".encode()
ATOM = """<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Atom の記事</title>
<link rel="alternate" href="https://example.com/b"/><updated>2026-12-07T00:00:00Z</updated><summary>要約です</summary></entry></feed>""".encode()


class ParseTest(unittest.TestCase):
    def test_rss(self):
        got = news.parse(RSS)
        self.assertEqual(len(got), 1)  # javascript: のリンクは捨てる
        self.assertEqual(got[0]["summary"], "むずかしい話")
        self.assertEqual(got[0]["date"], "2026-12-07T16:00:00Z")

    def test_atom(self):
        got = news.parse(ATOM)
        self.assertEqual(got[0]["link"], "https://example.com/b")
        self.assertEqual(got[0]["date"], "2026-12-07T00:00:00Z")

    def test_entity_rejected(self):
        with self.assertRaises(ValueError):
            news.parse(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss/>')

    def test_broken(self):
        with self.assertRaises(ET.ParseError):
            news.parse(b"<rss><item>")

    def test_hits(self):
        i = {"title": "生成AIの話", "summary": "OpenAI が発表"}
        self.assertEqual(news.hits(i, ["生成ai", "openai", "株"]), ["生成ai", "openai"])


class UrlTest(unittest.TestCase):
    def test_blocked(self):
        for u in ("file:///etc/passwd", "ftp://example.com/x", "http://localhost/x", "http://127.0.0.1/x",
                  "http://192.168.0.1/x", "javascript:1"):
            self.assertFalse(news.check_url(u)[0], u)


class SettingsTest(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(len(news.read_settings(root)["sources"]), 2)  # ノートがなければ初期の出どころ
            s, _ = news.clean_settings({"sources": [{"name": "A", "url": "https://93.184.216.34/feed"},
                                                    {"name": "A2", "url": "https://93.184.216.34/feed"}],
                                        "terms": ["生成AI", "生成ai", "- だめ", ""]})
            self.assertEqual(len(s["sources"]), 1)
            self.assertEqual(s["terms"], ["生成AI"])
            news.write_settings(root, s)
            self.assertEqual(news.read_settings(root), s)

    def test_bad_source_refused(self):
        s, why = news.clean_settings({"sources": [{"name": "x", "url": "http://localhost/x"}]})
        self.assertIsNone(s)
        self.assertTrue(why)


class NewsTest(unittest.TestCase):
    def test_one_source_fails_others_show(self):
        def fetcher(url):
            if "bad" in url:
                raise OSError("つながらない")
            return RSS
        n = news.News(fetcher=fetcher)
        out = n.get({"sources": [{"name": "良い", "url": "https://good.example/x"},
                                 {"name": "悪い", "url": "https://bad.example/x"}], "terms": ["生成AI"]})
        self.assertEqual(len(out["items"]), 1)
        self.assertEqual(out["items"][0]["hit"], ["生成AI"])
        self.assertIn("https://bad.example/x", out["errors"])

    def test_cached(self):
        calls = []
        n = news.News(fetcher=lambda u: calls.append(u) or RSS)
        s = {"sources": [{"name": "a", "url": "https://a.example/x"}], "terms": []}
        n.get(s)
        n.get(s)
        self.assertEqual(len(calls), 1)


class VoiceTest(unittest.TestCase):
    NHK = "https://www3.nhk.or.jp/rss/news/cat0.xml"

    def _root(self, terms):
        d = tempfile.mkdtemp()
        root = Path(d)
        news.write_settings(root, {"sources": [{"name": "NHK 主要ニュース", "url": self.NHK},
                                               {"name": "開発の記事", "url": "https://dev.example/feed"}], "terms": terms})
        return root

    def _shared(self):
        feeds = {self.NHK: RSS.replace("生成AIの新しい話".encode(), "大事な一般ニュース".encode()),
                 "https://dev.example/feed": ATOM}
        return news.News(fetcher=lambda u: feeds[u])

    def test_plain_news_ask(self):
        for t in ("ニュース教えて", "今日のニュースは？", "ニュースを聞かせて", "速報ある？"):
            self.assertTrue(news.is_plain_news_ask(t), t)
        for t in ("トヨタのニュースを教えて", "最新のiPhoneの値段", "天気を教えて"):
            self.assertFalse(news.is_plain_news_ask(t), t)

    def test_general_first_then_term_notice(self):
        lines = news.voice_digest(self._root(["Atom"]), shared=self._shared())
        text = "".join(lines)
        self.assertLess(text.index("大事な一般ニュース"), text.index("お知らせです"))
        self.assertIn("選んでいる用語", text)

    def test_screen_highlights_spoken_row(self):
        import json
        parts = news.voice_scenes(self._root(["Atom"]), shared=self._shared())
        for line, sentence in parts:
            self.assertTrue(line.startswith("@画面 table "), line)
            d = json.loads(line.split(" ", 2)[2])
            for i in d["highlight"]:
                self.assertIn(d["rows"][i][1], sentence.replace("Atomの", "Atom の"))

    def test_other_source_when_no_term_hit(self):
        text = "".join(news.voice_digest(self._root([]), shared=self._shared()))
        self.assertIn("開発の記事の新着", text)

    def test_nothing_when_all_fail(self):
        def boom(u):
            raise OSError("だめ")
        self.assertEqual(news.voice_digest(self._root([]), shared=news.News(fetcher=boom)), [])

    def test_export(self):
        root = self._root(["Atom"])
        d = self._shared().get(news.read_settings(root))
        p = news.export_json(root, d)
        import json
        body = json.loads(p.read_text(encoding="utf-8"))
        self.assertEqual(p.relative_to(root).as_posix(), "Data/news.json")
        self.assertTrue(body["sources"][0]["general"])
        self.assertEqual(len(body["items"]), 2)


if __name__ == "__main__":
    unittest.main()
