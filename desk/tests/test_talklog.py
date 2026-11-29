import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from ray.talklog import TalkLog, parse
from ray.ui import StateHub, serve


class ParseTest(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(parse("🎙 今日の予定は？"), {"kind": "you", "text": "今日の予定は？"})
        self.assertEqual(parse("🔊 はい。"), {"kind": "ray", "text": "はい。"})
        self.assertEqual(parse("（Geminiで答えました）")["kind"], "info")
        self.assertEqual(parse("Cmd の push に失敗しました")["kind"], "warn")

    def test_noise_is_dropped(self):
        for t in ("", "（キー：押した）", "［状態］speaking はい。", "ウェイクワードで呼べます", "再起動します", "おしまい",
                  "Download complete: 0.00B",
                  "Fetching 4 files: 100%", '  File "/x/設定/a.py", line 1', "This process is not trusted!"):
            self.assertIsNone(parse(t), t)


class TalkLogTest(unittest.TestCase):
    def test_print_pieces_and_since(self):
        log = TalkLog(keep=2)
        log.write("🎙 こん")
        threading.Thread(target=lambda: log.write("🔊 別の糸\n")).start()
        while log.last < 1:
            pass
        log.write("にちは")
        log.write("\n")
        self.assertEqual([i["text"] for i in log.since()["items"]], ["別の糸", "こんにちは"])
        self.assertEqual(log.since(1)["items"][0]["text"], "こんにちは")
        log.write("🔊 はい\n")
        self.assertEqual([i["id"] for i in log.since()["items"]], [2, 3])  # 古いものから捨てる

    def test_load_today_only(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "ray.log"
            p.write_text("00:00:01 🎙 いつの分か不明\n===== 2026-11-28 09:00:00 起動（pid 1） =====\n09:00:01 🎙 きのう\n"
                         "===== 2026-11-29 09:00:00 起動（pid 2） =====\n09:00:01 🎙 きょう\n09:00:02 ［状態］idle\n")
            log = TalkLog()
            log.load(p, today="2026-11-29")
            self.assertEqual([(i["at"], i["text"]) for i in log.since()["items"]], [("09:00:01", "きょう")])
            TalkLog().load(Path(d) / "ない.log")


class ApiTest(unittest.TestCase):
    def get(self, srv, headers):
        try:
            r = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/log?after=x", headers=headers)
            with urllib.request.urlopen(r, timeout=3) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    def start(self, **kw):
        srv = serve(StateHub(), 0, **kw)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv

    def test_only_from_local_screen(self):
        log = TalkLog()
        log.write("🔊 はい\n")
        srv = self.start(local={"ask": print, "stop": print, "log": log.since})
        self.assertEqual(self.get(srv, {})[0], 403)
        self.assertEqual(self.get(srv, {"X-Ray": "1", "Host": "evil.example"})[0], 403)
        code, d = self.get(srv, {"X-Ray": "1"})
        self.assertEqual((code, d["last"], d["items"][0]["text"]), (200, 1, "はい"))
        self.assertTrue(d["boot"])
        self.assertEqual(self.get(self.start(), {"X-Ray": "1"})[0], 404)


if __name__ == "__main__":
    unittest.main()
