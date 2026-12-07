"""RayChat の日記：位置の受け取り・行った場所・Google の名前と写真・デイリーの読み取り"""
import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path

from ray import diary
from ray.diary import Diary, Places, stays
from ray.templates import JST
from ray.ui import StateHub, serve
from ray.views import Views
from tests.test_chat import get

DAY = "2026-12-06"


def ts(hhmm: str, day: str = DAY) -> float:
    return dt.datetime.fromisoformat(f"{day}T{hhmm}:00+09:00").timestamp()


def feature(hhmm, lat, lng, acc=10, day=DAY):
    return {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lng, lat]},
            "properties": {"timestamp": f"{day}T{hhmm}:00+0900", "horizontal_accuracy": acc}}


HOME = (35.45, 139.63)
CAFE = (35.4660, 139.6220)   # 家から2kmほど


def walk():
    """家 8:00〜9:00 → 移動 → カフェ 9:30〜11:00 → 家 11:40〜"""
    out = [feature(f"08:{m:02d}", *HOME) for m in range(0, 60, 10)] + [feature("09:00", *HOME)]
    out += [feature("09:10", 35.455, 139.628), feature("09:20", 35.460, 139.625)]
    out += [feature(f"{h:02d}:{m:02d}", CAFE[0] + 0.0001 * (m % 3), CAFE[1]) for h in (9, 10) for m in range(0, 60, 10) if (h, m) >= (9, 30)]
    out += [feature("11:00", *CAFE), feature("11:20", 35.458, 139.627), feature("11:40", *HOME), feature("12:30", *HOME)]
    out.append(feature("12:31", 0.0, 0.0, acc=5000))  # 粗すぎる位置は使わない
    return out


class FakeGoogle:
    def __init__(self):
        self.calls = []

    def __call__(self, method, url, headers, body=None, timeout=10):
        self.calls.append((method, url))
        assert headers.get("X-Goog-Api-Key") == "KEY"
        if url.endswith("places:searchNearby"):
            return 200, {"places": [{"id": "ChIJcafe0000001", "displayName": {"text": "喫茶ひかり"}, "shortFormattedAddress": "横浜市西区",
                                     "primaryTypeDisplayName": {"text": "カフェ"}, "googleMapsUri": "https://maps.google.com/?cid=1"}]}
        if url.endswith("/places/ChIJcafe0000001"):
            return 200, {"photos": [{"name": "places/ChIJcafe0000001/photos/P1", "authorAttributions": [{"displayName": "山田"}]}]}
        if "/photos/P1/media" in url:
            return 200, {"photoUri": "https://lh3.googleusercontent.com/p/abc=s800"}
        return 404, {}


def make_cmd(root: Path):
    d = root / "2026" / "12" / "06"
    d.mkdir(parents=True)
    (d / "デイリー.md").write_text(
        "---\ntags: [日誌]\nexercise: 1\nサウナ: 0\n---\n## 思いついたこと\n- 日記のタブを作る\n- \n## 予定\n- 13:00-14:00 歯医者\n\n"
        "## メモ\n- 気分 4/5 よく寝た\n- 体重 70.2kg\n- 観察：散歩した → 気分がいい\n- 観察：\n- 牛乳が安かった\n\n## 悩み\n- 寝る時間\n"
        "> [!abstract] 振り返り\n> 歩けてよかった\n\n- [x] 洗濯\n- [ ] 掃除\n", encoding="utf-8")
    (d / "MTG メモ.md").write_text("---\ntags: [仕事]\n---\n# MTG\n来週の進め方を決めた\n", encoding="utf-8")
    (root / "Notes").mkdir()
    (root / "Notes" / "毎日確認.md").write_text(
        "| 項目 | アイコン | 色 | 曜日 | プロパティ | 休みの日 | 始めた日 |\n|---|---|---|---|---|---|---|\n"
        "| 運動 | dumbbell | #00c230 | 月水日 | exercise | 休む | 2026-11-13 |\n| サウナ | wind | #717680 | 毎日 | サウナ | 休む | 2026-11-22 |\n",
        encoding="utf-8")
    (root / "Data" / "kintore").mkdir(parents=True)
    (root / "Data" / "kintore" / "sets.csv").write_text(
        "date,start,session_id,effort,exercise,muscle_group,bodyweight,set_no,kind,weight_kg,reps,rir,assisted,e1rm_kg,volume_kg,note\n"
        f"{DAY},19:30,s1,,ベンチプレス,胸,0,1,normal,60,5,,0,70,300,\n{DAY},19:30,s1,,懸垂,背中,0,1,normal,0,8,,0,0,0,\n", encoding="utf-8")
    (root / "Data" / "kakei.json").write_text(json.dumps({"txs": [
        {"type": "expense", "amount": 650, "date": DAY, "category": "食費", "memo": "コーヒー"},
        {"type": "expense", "amount": 999, "date": "2026-12-05", "category": "食費"}]}), encoding="utf-8")


class StaysTest(unittest.TestCase):
    def pts(self):
        out = []
        for f in walk():
            lng, lat = f["geometry"]["coordinates"]
            out.append({"t": diary.parse_time(f["properties"]["timestamp"]), "lat": lat, "lng": lng, "acc": f["properties"]["horizontal_accuracy"]})
        return out

    def test_finds_places_where_i_stayed(self):
        got = stays(self.pts())
        self.assertEqual([(diary.hm(s["start"]), diary.hm(s["end"])) for s in got], [("08:00", "09:00"), ("09:30", "11:00"), ("11:40", "12:30")])
        self.assertLess(diary.meters((got[1]["lat"], got[1]["lng"]), CAFE), 30)

    def test_short_trip_out_and_back_is_one_stay(self):
        pts = [{"t": ts("08:00"), "lat": HOME[0], "lng": HOME[1]}, {"t": ts("08:20"), "lat": HOME[0], "lng": HOME[1]},
               {"t": ts("08:25"), "lat": 35.452, "lng": 139.63}, {"t": ts("08:35"), "lat": HOME[0], "lng": HOME[1]},
               {"t": ts("09:30"), "lat": HOME[0], "lng": HOME[1]}]
        got = stays(pts)
        self.assertEqual(len(got), 1)
        self.assertEqual((diary.hm(got[0]["start"]), diary.hm(got[0]["end"])), ("08:00", "09:30"))

    def test_time_formats(self):
        self.assertEqual(diary.parse_time("2026-12-06T00:00:00Z"), diary.parse_time("2026-12-06T09:00:00+0900"))
        self.assertEqual(diary.parse_time("2026-12-06T09:00:00+09:00"), ts("09:00"))
        self.assertIsNone(diary.parse_time("きのう"))
        self.assertEqual(diary.span(88 * 60), "1時間28分")
        self.assertEqual(diary.span(45 * 60), "45分")
        self.assertEqual(diary.span(120 * 60), "2時間")


class DiaryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        base = Path(self.dir.name)
        self.root, self.home = base / "Cmd", base / "ray"
        self.root.mkdir()
        make_cmd(self.root)
        self.saved = []
        self.google = FakeGoogle()
        self.now = dt.datetime(2026, 12, 6, 13, 0, tzinfo=JST)
        cfg = {"cmd_dir": str(self.root), "diary": {"places": {"家": f"{HOME[0]}, {HOME[1]}"}}}
        self.d = Diary(cfg, folder=self.home, places=Places("KEY", http=self.google), save=lambda c, p, m: self.saved.append(m),
                       pull=lambda r: None, now=lambda: self.now)
        self.d.later = lambda f: None  # 確かめるときは、裏で動かさない
        self.views = Views(cfg, pull=lambda r: None, save=lambda c, p, m: None, diary=self.d)

    def tearDown(self):
        self.dir.cleanup()

    def test_ingest_keeps_points_private_and_by_day(self):
        n = self.d.ingest({"locations": walk() + [feature("23:59", *HOME, day="2026-12-05"), {"bad": 1}]})
        self.assertEqual(n, 24)
        self.assertEqual(len(self.d.points(DAY)), 23)
        self.assertEqual(len(self.d.points("2026-12-05")), 1)
        self.assertEqual(os.stat(self.home / "location").st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(self.home / "location" / f"{DAY}.jsonl").st_mode & 0o777, 0o600)
        self.assertEqual(self.d.ingest({"locations": "x"}), 0)

    def test_today_names_places_and_keeps_home_away_from_google(self):
        self.d.ingest({"locations": walk()})
        got = self.d.day({"date": DAY})
        self.assertEqual([v["name"] for v in got["visits"]], ["家", "喫茶ひかり", "家"])
        self.assertNotIn("lat", got["visits"][0])  # 家の緯度経度は出さない
        nearby = [c for c in self.google.calls if c[1].endswith("searchNearby")]
        self.assertEqual(len(nearby), 1)  # Google に聞いたのはカフェだけ
        self.assertEqual(got["visits"][1]["type"], "カフェ")
        self.assertTrue(got["visits"][1]["photo"])
        self.assertEqual(got["visits"][1]["minutes"], 90)
        self.assertFalse((self.root / "Data" / "places" / f"{DAY}.json").exists())  # 今日の分はまだ残さない
        self.assertEqual(got["next"], "")
        self.assertIn("1か所に出かけました。いちばん長くいたのは喫茶ひかり（1時間30分）。", got["summary"])
        self.assertIn("気分は 4/5「よく寝た」。", got["summary"])
        kinds = [(t["time"], t["kind"]) for t in got["timeline"]]
        self.assertEqual(kinds, [("08:00", "visit"), ("09:30", "visit"), ("11:40", "visit"), ("13:00", "event"), ("19:30", "workout")])

    def test_finished_day_goes_to_cmd_once(self):
        self.d.ingest({"locations": walk()})
        self.now = dt.datetime(2026, 12, 7, 8, 0, tzinfo=JST)
        self.d.finish_days()
        rec = json.loads((self.root / "Data" / "places" / f"{DAY}.json").read_text(encoding="utf-8"))
        self.assertEqual([v["name"] for v in rec["visits"]], ["家", "喫茶ひかり", "家"])
        self.assertNotIn("lat", rec["visits"][0])
        self.assertAlmostEqual(rec["visits"][1]["lat"], 35.466, places=3)
        self.assertEqual(self.saved, [f"日記：{DAY} の行った場所（3か所）"])
        n = len(self.google.calls)
        got = self.d.day({"date": DAY})
        self.assertEqual(len(self.google.calls), n)  # 残した日は、Google に聞き直さない
        self.assertEqual(got["visits"][1]["name"], "喫茶ひかり")
        self.assertEqual(got["next"], "2026-12-07")
        self.assertEqual(self.d.day({"date": "2030-01-01"})["date"], "2026-12-07")  # 先の日は出さない

    def test_old_points_are_removed_after_saving(self):
        self.d.ingest({"locations": walk()})
        self.now = dt.datetime(2027, 1, 10, 8, 0, tzinfo=JST)
        self.d.finish_days()
        self.assertFalse((self.home / "location" / f"{DAY}.jsonl").exists())
        self.assertTrue((self.root / "Data" / "places" / f"{DAY}.json").exists())

    def test_names_filled_later_when_key_added(self):
        self.d.places = Places("")
        self.d.ingest({"locations": walk()})
        self.now = dt.datetime(2026, 12, 7, 8, 0, tzinfo=JST)
        self.d.finish_days()
        self.assertEqual(self.d.record(DAY)[1]["name"], "")
        self.d.places = Places("KEY", http=self.google)
        self.assertEqual(self.d.day({"date": DAY})["visits"][1]["name"], "喫茶ひかり")
        self.assertEqual(self.d.record(DAY)[1]["name"], "喫茶ひかり")

    def test_daily_reads_like_a_diary(self):
        got = self.d.day({"date": DAY})
        dl = got["daily"]
        self.assertEqual(dl["ideas"], ["日記のタブを作る"])
        self.assertEqual(dl["memo"], ["牛乳が安かった"])
        self.assertEqual(dl["observe"], ["散歩した → 気分がいい"])
        self.assertEqual(dl["worries"], ["寝る時間"])
        self.assertEqual(dl["review"], ["歩けてよかった"])
        self.assertEqual(dl["done"], ["洗濯"])
        self.assertEqual(dl["left"], 1)
        self.assertEqual(dl["moods"], [{"score": 4, "note": "よく寝た"}])
        self.assertEqual(dl["weight"], 70.2)
        self.assertEqual(dl["checks"], ["運動"])
        self.assertEqual(dl["events"], [{"start": "13:00", "end": "14:00", "title": "歯医者"}])
        self.assertEqual(dl["notes"], [{"title": "MTG メモ", "path": "2026/12/06/MTG メモ.md", "lead": "来週の進め方を決めた"}])
        self.assertEqual(got["workout"], {"sets": 2, "volume": 300, "start": "19:30", "exercises": ["ベンチプレス", "懸垂"]})
        self.assertEqual(got["money"]["expense"], 650)
        self.assertEqual(got["visits"], [])
        self.assertFalse(got["location"]["ready"])
        self.assertEqual(self.d.day({"date": "2026-11-01"})["summary"], "まだ、この日の記録はありません。")

    def test_photo_is_a_link_not_kept(self):
        got = self.views.get("diary-photo", {"place": "ChIJcafe0000001"})
        self.assertEqual(got, {"url": "https://lh3.googleusercontent.com/p/abc=s800", "by": ["山田"]})
        n = len(self.google.calls)
        self.views.get("diary-photo", {"place": "ChIJcafe0000001"})
        self.assertEqual(len(self.google.calls), n)  # しばらくは URL を覚えておく（写真は持たない）
        self.assertEqual(self.views.get("diary-photo", {"place": "../x"}), {"url": "", "by": []})
        self.assertFalse(any(p.suffix in (".jpg", ".png") for p in Path(self.dir.name).rglob("*")))

    def test_location_endpoint(self):
        srv = serve(StateHub(), 0, remote={"token": "t" * 20, "ask": None, "stop": None, "views": self.views})
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            tok = self.views.get("diary-setup", {})["token"]
            self.assertGreaterEqual(len(tok), 16)
            self.assertEqual(os.stat(self.home / "diary-token").st_mode & 0o777, 0o600)
            body = json.dumps({"locations": walk()[:3]}).encode()
            code, _ = get(base, "/api/location?token=wrong", body, {"Content-Type": "application/json"})
            self.assertEqual(code, 401)
            code, out = get(base, f"/api/location?token={tok}", body, {"Content-Type": "application/json"})
            self.assertEqual((code, json.loads(out)), (200, {"result": "ok", "saved": 3}))
            code, out = get(base, "/api/location", body, {"Authorization": f"Bearer {tok}"})
            self.assertEqual(code, 200)
            self.assertEqual(len(self.d.points(DAY)), 6)
            code, _ = get(base, "/api/view/diary-setup")  # 合言葉は、ログインした画面だけに出す
            self.assertEqual(code, 401)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
