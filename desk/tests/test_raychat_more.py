"""RayChat に足したもの：少しずつ出す・次に聞くこと・作り直す・探す・知らせ・タブ（カレンダー・やること・お金・筋トレ）"""
import json
import tempfile
import unittest
from pathlib import Path

from ray import local, push, server
from ray.app import Assistant
from ray.chats import Chats
from ray.ui import StateHub, serve
from ray.views import Views
from tests.test_chat import get
from tests.test_ray import FakeBrain, FakeSpeaker, cfg

H = {"X-Ray": "1", "Content-Type": "application/json"}


class SuggestTest(unittest.TestCase):
    def test_split(self):
        self.assertEqual(local.split_suggestions("答えです。\n\n候補：明日は？｜「来週は？」"), ("答えです。", ["明日は？", "来週は？"]))
        self.assertEqual(local.split_suggestions("候補の話です。"), ("候補の話です。", []))

    def test_answer_keeps_suggestions_out_of_text_and_voice(self):
        hub, sp = StateHub(), FakeSpeaker()
        a = Assistant(cfg(), FakeBrain(["晴れです。\n候補：明日は？｜週末は？"]), sp, hub, log=lambda *x, **k: None)
        with a.chatting(quiet=False):
            a.handle_text("天気は？")
        self.assertEqual(a.last_reply["text"], "晴れです。")
        self.assertEqual(a.last_reply["suggest"], ["明日は？", "週末は？"])
        self.assertFalse(any("候補" in s for s in sp.said))  # 読み上げない
        self.assertEqual(hub.state["partial"], "")           # 答え終わったら、少しずつの分は消す

    def test_partial_reaches_the_screen_while_answering(self):
        hub = StateHub()
        seen = []
        orig = hub.set
        hub.set = lambda **k: (seen.append(k.get("partial")) if "partial" in k else None, orig(**k))[1]

        class Two(FakeBrain):
            def ask(self, text, on_text, session_id=None, confirmed=False):
                on_text("一つ目です。")
                on_text("- 二つ目")
                from ray import brain
                return brain.Result(answer="一つ目です。\n- 二つ目", session_id="s")

        a = Assistant(cfg(), Two([]), FakeSpeaker(), hub, log=lambda *x, **k: None)
        with a.chatting(quiet=True):
            a.handle_text("教えて")
        self.assertIn("一つ目です。\n- 二つ目", seen)

    def test_chat_note_names_today(self):
        import datetime as dt
        n = local.chat_note(dt.datetime(2026, 12, 5))
        self.assertIn("2026/12/05/デイリー.md", n)
        self.assertIn("Rayの覚え書き.md", n)


class ChatsMoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.chats = Chats(Path(self.dir.name) / "chats")

    def tearDown(self):
        self.dir.cleanup()

    def test_search(self):
        a, b = self.chats.create()["id"], self.chats.create()["id"]
        self.chats.add(a, "you", "旅行の持ち物")
        self.chats.add(b, "you", "勉強のしかた")
        self.chats.add(b, "ray", "過去問を時間を計って解きます。")
        self.assertEqual([c["id"] for c in self.chats.search("旅行")], [a])
        hit = self.chats.search("過去問")[0]
        self.assertEqual(hit["id"], b)
        self.assertIn("過去問", hit["snippet"])
        self.assertEqual(self.chats.search("  "), [])

    def test_redo_goes_back_to_before_the_last_ask(self):
        hub = StateHub()
        b = FakeBrain(["一つ目。", "二つ目。", "作り直し。"])
        a = Assistant(cfg(), b, FakeSpeaker(), hub, log=lambda *x, **k: None)
        ray = server.RemoteRay(a)
        ray.chats = self.chats
        x = self.chats.create()["id"]
        ray._run("はじめ", quiet=True, chat=True, thread=x)
        ray._run("つぎ", quiet=True, chat=True, thread=x)
        before = self.chats.get(x)
        self.assertNotIn("before", before["messages"][0])  # 画面には出さない
        ray._run("つぎ（直した）", quiet=True, chat=True, thread=x, redo=True)
        msgs = self.chats.get(x)["messages"]
        self.assertEqual([m["text"] for m in msgs], ["はじめ", "一つ目。", "つぎ（直した）", "作り直し。"])
        self.assertEqual(b.calls[2]["session_id"], "sess")  # 1つ目の答えのあとの続きに戻して頼む
        self.assertIsNone(self.chats.rewind("0" * 16))

    def test_answer_is_pushed_with_the_chat_title(self):
        sent = []

        class P:
            def subs(self):
                return [{"endpoint": "https://x"}]

            def notify_later(self, *a, **k):
                sent.append((a, k))

        a = Assistant(cfg(), FakeBrain(["**晴れ**です。"]), FakeSpeaker(), StateHub(), log=lambda *x, **k: None)
        ray = server.RemoteRay(a)
        ray.chats, ray.push = self.chats, P()
        x = self.chats.create()["id"]
        ray._run("天気", quiet=True, chat=True, thread=x)
        (title, body, url), k = sent[0]
        self.assertEqual((title, body, url, k["tag"]), ("天気", "晴れです。", f"/chat?c={x}", x))


class PushTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def test_rfc8291_example(self):
        """RFC 8291 の付録 A の見本と同じ暗号になる"""
        from cryptography.hazmat.primitives.asymmetric import ec
        k = ec.derive_private_key(int.from_bytes(push.unb64u("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big"), ec.SECP256R1())
        out = push.encrypt(b"When I grow up, I want to be a watermelon",
                           "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
                           "BTBZMqHH6r4Tts7J_aSIgg", sender=k, salt=push.unb64u("DGv6ra1nlYgDCS1FRnbzlw"))
        self.assertEqual(push.b64u(out), "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27mlmlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPTpK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN")

    def _sub(self, ep="https://push.example/abc"):
        from cryptography.hazmat.primitives.asymmetric import ec
        ua = ec.generate_private_key(ec.SECP256R1())
        return {"endpoint": ep, "keys": {"p256dh": push.b64u(push._point(ua.public_key())), "auth": push.b64u(b"a" * 16)}}

    def test_notify_skips_visible_and_drops_gone(self):
        calls = []
        codes = {"https://push.example/abc": 201, "https://push.example/gone": 410}
        clock = [1000.0]
        p = push.Push(self.dir.name, send=lambda ep, body, h: (calls.append((ep, h)), codes[ep])[1], clock=lambda: clock[0])
        self.assertTrue(p.subscribe(self._sub()))
        self.assertTrue(p.subscribe(self._sub("https://push.example/gone")))
        self.assertFalse(p.subscribe({"endpoint": "http://x", "keys": {}}))
        self.assertEqual(p.notify("題", "本文"), 1)
        ep, h = calls[0]
        self.assertEqual(h["Content-Encoding"], "aes128gcm")
        self.assertTrue(h["Authorization"].startswith("vapid t="))
        self.assertEqual([s["endpoint"] for s in p.subs()], ["https://push.example/abc"])  # 410 は消す
        p.visible("https://push.example/abc", True)
        calls.clear()
        self.assertEqual(p.notify("題", "本文"), 0)  # 画面を見ている
        clock[0] += 60
        self.assertEqual(p.notify("題", "本文"), 1)
        self.assertEqual(oct(Path(self.dir.name, "push.json").stat().st_mode & 0o777), "0o600")

    def test_api(self):
        p = push.Push(self.dir.name, send=lambda *a: 201)
        srv = serve(StateHub(), 0, local={"ask": None, "stop": None, "push": p})
        base = f"http://localhost:{srv.server_address[1]}"
        try:
            d = json.loads(get(base, "/api/push", headers=H)[1])
            self.assertTrue(d["enabled"])
            self.assertEqual(len(push.unb64u(d["key"])), 65)
            sub = self._sub()
            self.assertEqual(get(base, "/api/push/subscribe", json.dumps({"sub": sub}).encode(), H)[0], 200)
            q = "/api/push?endpoint=" + __import__("urllib.parse").parse.quote(sub["endpoint"])
            self.assertTrue(json.loads(get(base, q, headers=H)[1])["subscribed"])
            self.assertEqual(get(base, "/api/push/test", b"{}", H)[0], 200)
            self.assertEqual(get(base, "/api/push/unsubscribe", json.dumps({"endpoint": sub["endpoint"]}).encode(), H)[0], 200)
            self.assertEqual(p.subs(), [])
        finally:
            srv.shutdown()
            srv.server_close()


def make_cmd(root: Path) -> None:
    (root / "2026" / "12" / "05").mkdir(parents=True)
    (root / "2026" / "12" / "05" / "デイリー.md").write_text(
        "# 2026-12-05\n\n## 予定\n- 10:00-11:00 歯医者\n\n## やること\n- [ ] 洗濯 📅 2026-12-05\n- [x] 掃除\n", encoding="utf-8")
    (root / "Projects").mkdir()
    (root / "Projects" / "引越し.md").write_text('---\ncolor: "#ff7a1a"\n---\n## タスク\n- [ ] 物件を見る 📅 2026-12-20 #節目\n',
                                                encoding="utf-8")
    (root / "README.md").write_text("```\n- [ ] 見本\n```\n- [ ] 見本2\n", encoding="utf-8")
    (root / "Inbox.md").write_text("# Inbox\n\n- [ ] 牛乳\n", encoding="utf-8")
    (root / "Data" / "kintore").mkdir(parents=True)
    (root / "Data" / "kakei.json").write_text(json.dumps({
        "accounts": [{"id": "a", "name": "銀行", "initial": 1000, "order": 1}],
        "txs": [{"type": "expense", "amount": 300, "date": "2026-12-03", "category": "food", "accountId": "a", "memo": "昼"},
                {"type": "income", "amount": 5000, "date": "2026-11-25", "category": "other-in", "accountId": "a"}]}), encoding="utf-8")
    (root / "Data" / "kintore" / "sets.csv").write_text(
        "date,start,session_id,effort,exercise,muscle_group,bodyweight,set_no,kind,weight_kg,reps,rir,assisted,e1rm_kg,volume_kg,note\n"
        "2026-12-04,20:54,s1,,ベンチプレス,胸,0,1,normal,67.5,5,,0,78,337.5,\n"
        "2026-12-04,20:54,s1,,懸垂,背中,0,1,normal,0,8,,0,0,0,\n", encoding="utf-8")
    (root / "Notes").mkdir()
    (root / "Notes" / "筋トレメニュー.md").write_text("# 筋トレメニュー\n\n## 上半身\n- ベンチプレス 2セット ／ 5回 67.5kg ／ 胸を重く\n",
                                                 encoding="utf-8")


class ViewsTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        make_cmd(self.root)
        self.saved = []
        import ray.visuals as v
        self._today = v.today
        v.today = lambda: __import__("datetime").date(2026, 12, 5)
        self.views = Views({"cmd_dir": str(self.root)}, pull=lambda r: None, save=lambda c, p, m: self.saved.append(m))

    def tearDown(self):
        import ray.visuals as v
        v.today = self._today
        self.dir.cleanup()

    def test_tabs(self):
        c = self.views.get("calendar", {"month": "2026-12"})
        self.assertEqual((c["prev"], c["next"]), ("2026-11", "2027-01"))
        self.assertIn(("2026-12-05", "10:00", "歯医者"), [(e["date"], e["start"], e["title"]) for e in c["events"]])
        t = self.views.get("todos", {})
        self.assertEqual(sorted(i["title"] for i in t["items"]), ["洗濯", "牛乳", "物件を見る"])  # README の見本は出さない
        self.assertEqual(t["colors"], {"引越し": "#ff7a1a"})
        m = self.views.get("money", {"month": "2026-12"})
        self.assertEqual((m["expense"], m["total"]), (300, 5700))
        self.assertEqual(m["txs"][0]["category"], "食費")
        self.assertEqual([x["month"] for x in m["months"]][-1], "2026-12")
        w = self.views.get("workout", {})
        self.assertEqual(w["sessions"][0]["exercises"][0]["best"], "67.5kg×5")
        self.assertEqual(w["menus"][0]["items"][0]["target"], "5回 67.5kg")
        self.assertIsNone(self.views.get("nope", {}))

    def test_toggle_and_add(self):
        t = next(i for i in self.views.get("todos", {})["items"] if i["title"] == "洗濯")
        ok, _ = self.views.toggle(t["source"], t["line"], t["raw"], True)
        self.assertTrue(ok)
        self.assertIn("- [x] 洗濯 📅 2026-12-05", (self.root / t["source"]).read_text(encoding="utf-8"))
        self.assertFalse(self.views.toggle(t["source"], t["line"], t["raw"], True)[0])  # 変わった行には書かない
        self.assertFalse(self.views.toggle("../x.md", 1, "- [ ] a", True)[0])
        self.assertFalse(self.views.toggle("Data/kakei.json", 1, "- [ ] a", True)[0])
        self.assertTrue(self.views.add("電池を買う", "2026-12-10")[0])
        self.assertTrue((self.root / "Inbox.md").read_text(encoding="utf-8").endswith("- [ ] 電池を買う 📅 2026-12-10\n"))
        self.assertFalse(self.views.add("  ")[0])
        self.assertFalse(self.views.add("a", "12/10")[0])
        self.assertEqual(len(self.saved), 2)

    def test_api(self):
        srv = serve(StateHub(), 0, local={"ask": None, "stop": None, "views": self.views})
        base = f"http://localhost:{srv.server_address[1]}"
        try:
            self.assertEqual(json.loads(get(base, "/api/view/money?month=2026-12", headers=H)[1])["expense"], 300)
            self.assertEqual(get(base, "/api/view/nope", headers=H)[0], 404)
            self.assertEqual(get(base, "/api/view/todos")[0], 403)
            self.assertEqual(get(base, "/api/view/todo/add", json.dumps({"text": "電池"}).encode(), H)[0], 200)
            self.assertEqual(get(base, "/api/view/todo", json.dumps({"source": "Inbox.md", "line": 99, "raw": "x"}).encode(), H)[0], 409)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_phone_needs_login(self):
        srv = serve(StateHub(), 0, remote={"token": "t" * 20, "ask": None, "stop": None, "views": self.views})
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            self.assertEqual(get(base, "/api/view/todos", headers={"X-Ray": "1"})[0], 401)
            self.assertIn(get(base, "/api/view/todo/add", b"{}", H)[0], (401, 403))
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
