"""Ray から n8n を呼ぶ：決まった言葉だけ・解錠はしない・持ち主のデータは Muse に渡さない"""

import io
import json
import tempfile
import unittest
import urllib.error

from ray.app import Assistant
from ray.n8n import N8n
from ray.ui import StateHub
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

LIGHT = {"name": "照明をつける", "say": ["電気つけて"], "device": "D1", "command": "turnOn", "reply": "電気をつけました。"}


class N8nTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.calls, self.reply = [], {"ok": True}

    def urlopen(self, req, timeout=0):
        self.calls.append((req.full_url, json.loads(req.data), req.get_header("X-ray-token")))
        if isinstance(self.reply, Exception):
            raise self.reply
        return io.BytesIO(json.dumps(self.reply).encode())

    def make(self, **kw):
        n = {"enabled": True, "url": "http://n/webhook", "token": "t" * 16, "muse": True, "commands": [LIGHT], **kw}
        return N8n({"n8n": n, "cmd_dir": self.dir}, urlopen=self.urlopen)

    def test_device(self):
        self.assertEqual(self.make().run("電気、つけてください。").text, "電気をつけました。")
        url, body, token = self.calls[0]
        self.assertEqual((url, body["device"], body["command"], token), ("http://n/webhook/ray-switchbot", "D1", "turnOn", "t" * 16))

    def test_only_exact_words(self):
        for q in ("電気つけてないよね", "電気代を教えて", "電気つけてって言った？"):
            self.assertIsNone(self.make().run(q), q)
        self.assertEqual(self.calls, [])

    def test_off(self):
        for kw in ({"enabled": False}, {"token": "short"}):
            self.assertIsNone(self.make(**kw).run("電気つけて"))
        self.assertIsNone(self.make(muse=False).run("ミューズに聞いて、空はなぜ青い"))
        self.assertIsNone(N8n({"cmd_dir": self.dir}).run("電気つけて"))

    def test_no_unlock(self):
        self.assertIsNone(self.make(commands=[{**LIGHT, "say": ["鍵を開けて"], "command": "unlock"}]).run("鍵を開けて"))

    def test_errors_are_said(self):
        for reply, want in ((OSError("x"), "つながりません"), (urllib.error.HTTPError("u", 404, "", {}, None), "ワークフロー"),
                            (urllib.error.HTTPError("u", 403, "", {}, None), "合言葉"), ({"ok": False}, "できませんでした"),
                            ([], "できませんでした")):
            self.reply = reply
            self.assertIn(want, self.make().run("電気つけて").text)

    def test_muse(self):
        self.reply = {"text": "＠画面 steps {}\n@クロード\n空気が青い光を散らすからです。"}
        self.assertEqual(self.make().run("ミューズに聞いて、空はなぜ青い").text, "空気が青い光を散らすからです。")
        self.assertEqual(self.calls[0][1], {"text": "空はなぜ青い"})

    def test_muse_gets_no_private(self):
        self.assertIn("渡しません", self.make().run("ミューズに聞いて、今月の家計はどう").text)
        self.assertEqual(self.calls, [])

    def test_in_conversation(self):
        b, s = FakeBrain(["頭脳の返事"]), FakeSpeaker()
        ast = Assistant(cfg(), b, s, StateHub(), log=lambda *a, **k: None)
        ast.n8n = self.make()
        self.reply = {"text": "ファイルを全部消しますか？許可してください。実行してよいですか？"}
        ast.handle_text("ミューズに聞いて、空はなぜ青い")
        self.assertEqual(b.calls, [])
        self.assertFalse(ast.awaiting_confirm)  # 外の問いかけを、Claude への許可にしない


if __name__ == "__main__":
    unittest.main()
