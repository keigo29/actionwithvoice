import unittest
from urllib.parse import parse_qs, urlsplit

from ray import brain, mail, pcops, quickweb


class MailTest(unittest.TestCase):
    def test_wants(self):
        for q in ["gmailでメールの下書きを作って宛先はgoogle", "田中さんに遅れるってメール書いて", "メールを送って"]:
            self.assertTrue(mail.wants(q), q)
        for q in ["メールの書き方を教えて", "今日の予定は？", "届いたメールを見せて"]:
            self.assertFalse(mail.wants(q), q)

    def test_replies(self):
        for q in ["はい", "2番", "広告の請求について", "info@example.com にして", "宛先を教えて"]:
            self.assertTrue(mail.replies(q), q)
        for q in ["今日の天気は？", "やめて", "YouTubeを開いて"]:
            self.assertFalse(mail.replies(q), q)

    def test_take(self):
        a, d = mail.take('下書きを開きます。\n```mail\n{"to": "a@example.com", "subject": "件名", "body": "1行目\\n2行目"}\n```')
        self.assertEqual((a, d["to"]), ("下書きを開きます。", "a@example.com"))
        q = parse_qs(urlsplit(mail.compose_url(d)).query)
        self.assertEqual((q["to"], q["su"], q["body"]), (["a@example.com"], ["件名"], ["1行目\n2行目"]))
        self.assertIsNone(mail.take('```mail\n{"to": "google"}\n```')[1])  # アドレスでないものは開かない
        self.assertIsNone(mail.take('```mail\n{"to": "a@example.com,b@example.com"}\n```')[1])

    def test_codex_gets_search_but_no_browser(self):
        head, flags = pcops.codex_args({"browser": {}}, {"mail"})
        self.assertIn("すぐに聞き返さず", head)
        self.assertEqual(flags, ["-c", 'web_search="live"'])

    def make(self, answers):
        from tests import test_codex as tc

        class Cx(tc.FakeCodex):
            def ask(self, text, on_text, history=None, where="self", data="", files=None, ops=None, images=None):
                self.calls.append({"text": text, "ops": ops})
                a = answers.pop(0)
                on_text(a)
                return brain.Result(answer=a, spoken=[a], by="codex", usage={})
        h, claude, cx, _ = tc.make(cx=Cx(), cmd=True)
        opened, old = [], quickweb.open_url
        quickweb.open_url = lambda cfg, url: opened.append(url) or True
        self.addCleanup(setattr, quickweb, "open_url", old)
        return h, cx, opened

    def test_asks_first_then_opens_draft(self):
        h, cx, opened = self.make(["窓口が見つかりました。この宛先でよいですか？",
                                   '下書きを開きます。\n```mail\n{"to": "info@example.com", "subject": "", "body": ""}\n```'])
        said = []
        h.ask("メールの下書きを作って宛先は〇〇社", said.append)
        self.assertEqual(opened, [])  # 確かめる前は開かない
        res = h.ask("はい", said.append, session_id=h.conv)
        self.assertEqual([c["ops"] for c in cx.calls], [{"mail"}, {"mail"}])
        self.assertEqual(len(opened), 1)
        self.assertIn("info%40example.com", opened[0])
        self.assertEqual(res.answer, "下書きを開きます。")
        self.assertFalse(any("```" in s for s in said))


if __name__ == "__main__":
    unittest.main()
