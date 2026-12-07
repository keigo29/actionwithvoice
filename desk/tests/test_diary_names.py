import datetime as dt
import json
import unittest

from ray import diary
from tests.test_diary import CAFE, DAY, DiaryTest  # noqa: F401  （同じ用意を使う）

PID = "ChIJ{}xxxxxxxxxxxxxx"


def place(n, types, lat, lng, name):
    return {"id": PID.format(n), "displayName": {"text": name}, "types": types, "primaryType": types[0],
            "location": {"latitude": lat, "longitude": lng}}


class PickPlaceTest(unittest.TestCase):
    # 案2：近い順のままだと、隣の建物や道を選んでいた（2026-12-07）

    def test_prefers_a_visit_place_a_little_farther(self):
        here = (35.0, 139.0)
        got = diary.pick_place([place(1, ["corporate_office"], 35.0001, 139.0, "〇〇ビル"),
                                place(2, ["ramen_restaurant", "restaurant"], 35.0003, 139.0, "ラーメン屋")], *here)
        self.assertEqual(got["displayName"]["text"], "ラーメン屋")  # 11m と 33m：差が 40m 以内

    def test_too_far_visit_place_loses(self):
        got = diary.pick_place([place(1, ["corporate_office"], 35.0001, 139.0, "〇〇ビル"),
                                place(2, ["cafe"], 35.0008, 139.0, "遠いカフェ")], 35.0, 139.0)
        self.assertEqual(got["displayName"]["text"], "〇〇ビル")  # 11m と 89m

    def test_skips_streets_and_addresses(self):
        got = diary.pick_place([place(1, ["route"], 35.0, 139.0, "国道1号"),
                                place(2, ["premise"], 35.0, 139.0, "1-2-3"),
                                place(3, ["corporate_office"], 35.0002, 139.0, "会社")], 35.0, 139.0)
        self.assertEqual(got["displayName"]["text"], "会社")

    def test_no_location_keeps_order_and_bad_ids_are_ignored(self):
        self.assertIsNone(diary.pick_place([{"id": "bad id!"}], 35.0, 139.0))
        a = {"id": PID.format(1), "displayName": {"text": "A"}}
        self.assertEqual(diary.pick_place([a], 35.0, 139.0), a)


class MapsLinkTest(unittest.TestCase):
    def test_only_google_maps_links(self):
        ok = diary.maps_link_ok
        self.assertTrue(ok("https://maps.app.goo.gl/abc"))
        self.assertTrue(ok("https://www.google.co.jp/maps/place/x"))
        self.assertFalse(ok("http://maps.app.goo.gl/abc"))
        self.assertFalse(ok("https://evil.com/maps/place/x"))
        self.assertFalse(ok("https://google.com.evil.com/maps"))
        self.assertFalse(ok("https://www.google.com/search?q=x"))

    def test_parse(self):
        got = diary.parse_maps_link("https://www.google.com/maps/place/%E5%96%AB%E8%8C%B6/@35.1,139.1,17z/data=!3d35.2!4d139.2")
        self.assertEqual(got, {"name": "喫茶", "lat": 35.2, "lng": 139.2})
        self.assertEqual(diary.parse_maps_link("https://www.google.com/maps/search/?api=1&query=a&query_place_id=ChIJabcdefghijk"),
                         {"place_id": "ChIJabcdefghijk"})


class LearnedNameTest(DiaryTest):
    # 案3：直した名前を覚えて、次からその場所はその名前にする（2026-12-07）

    def test_rename_today_is_remembered_without_google(self):
        self.d.ingest({"locations": __import__("tests.test_diary", fromlist=["walk"]).walk()})
        self.assertEqual(self.d.day({"date": DAY})["visits"][1]["name"], "喫茶ひかり")
        ok, name = self.d.rename(DAY, 1, "  いつもの  喫茶店 ")
        self.assertTrue(ok)
        self.assertEqual(name, "いつもの 喫茶店")
        n = len(self.google.calls)
        self.d.places.near.clear()
        v = self.d.day({"date": DAY})["visits"][1]
        self.assertEqual((v["name"], v.get("learned")), ("いつもの 喫茶店", True))
        self.assertNotIn("named", v)
        self.assertTrue(v["place_id"] and v["photo"])  # 名前を直しても、写真は消さない
        self.assertEqual(len(self.google.calls), n)  # 覚えた名前は Google に聞かない
        self.assertEqual(self.d.learned_name(CAFE[0] + 0.0003, CAFE[1]), "いつもの 喫茶店")  # 33m 先も同じ所
        self.assertIsNone(self.d.learned_name(CAFE[0] + 0.002, CAFE[1]))  # 220m 先は別の所

    def test_rename_past_day_fixes_the_record(self):
        self.d.ingest({"locations": __import__("tests.test_diary", fromlist=["walk"]).walk()})
        self.now = dt.datetime(2026, 12, 7, 8, 0, tzinfo=diary.JST)
        self.d.finish_days()
        ok, _ = self.d.rename(DAY, 1, "カフェA")
        self.assertTrue(ok)
        rec = json.loads(self.d.record_path(DAY).read_text(encoding="utf-8"))
        self.assertEqual(rec["visits"][1]["name"], "カフェA")
        self.assertTrue(rec["visits"][1]["place_id"])  # 写真の場所は残す
        self.assertNotIn("type", rec["visits"][1])
        self.assertTrue(self.d.day({"date": DAY})["visits"][1]["photo"])
        self.assertIn(f"日記：{DAY} の行った場所の名前を「カフェA」に直す", self.saved)

    def test_rename_refuses_bad_input_and_home(self):
        self.d.ingest({"locations": __import__("tests.test_diary", fromlist=["walk"]).walk()})
        self.assertFalse(self.d.rename(DAY, 0, "実家")[0])  # 家は config で
        self.assertFalse(self.d.rename(DAY, 9, "x")[0])
        self.assertFalse(self.d.rename("x", 1, "x")[0])
        self.assertFalse(self.d.rename(DAY, True, "x")[0])

    def test_old_learned_name_gets_its_photo_back(self):
        # 写真の場所を覚える前に直した名前（2026-12-07 の最初の形）：一度だけ Google に聞いて足す
        self.d._names_path().parent.mkdir(parents=True, exist_ok=True)
        self.d._names_path().write_text(json.dumps([{"name": "カフェA", "lat": CAFE[0], "lng": CAFE[1]}]), encoding="utf-8")
        got = self.d.learned_place(*CAFE)
        self.assertEqual(got["name"], "カフェA")
        self.assertTrue(got["place_id"])
        n = len(self.google.calls)
        self.d.places.near.clear()
        self.assertTrue(self.d.learned_place(*CAFE)["place_id"])
        self.assertEqual(len(self.google.calls), n)  # 2回目からは聞かない

    def test_link_changes_the_photo_place(self):
        self.d.ingest({"locations": __import__("tests.test_diary", fromlist=["walk"]).walk()})
        seen = []

        def from_link(url):
            seen.append(url)
            return {"place_id": "ChIJnewplace0000000", "name": "本当のカフェ", "address": "横浜市", "maps": "https://maps.google.com/?cid=1"}
        self.d.places.from_link = from_link
        ok, name = self.d.rename(DAY, 1, "", "https://maps.app.goo.gl/abc")
        self.assertEqual((ok, name), (True, "本当のカフェ"))  # 名前が空なら、リンクの場所の名前
        v = self.d.day({"date": DAY})["visits"][1]
        self.assertEqual((v["name"], v["place_id"], v["maps"]), ("本当のカフェ", "ChIJnewplace0000000", "https://maps.google.com/?cid=1"))
        self.assertFalse(self.d.rename(DAY, 1, "x", "https://evil.example/maps")[0])  # Google 以外のリンクは開かない
        self.assertEqual(seen, ["https://maps.app.goo.gl/abc"])
        self.d.places.from_link = lambda url: None
        ok, msg = self.d.rename(DAY, 1, "x", "https://maps.app.goo.gl/zzz")
        self.assertFalse(ok)
        self.assertIn("分かりませんでした", msg)

    def test_empty_name_forgets(self):
        self.d.ingest({"locations": __import__("tests.test_diary", fromlist=["walk"]).walk()})
        self.d.rename(DAY, 1, "カフェA")
        self.d.rename(DAY, 1, "")
        self.assertEqual(self.d.learned(), [])


del DiaryTest  # 元のテストは test_diary で流す

if __name__ == "__main__":
    unittest.main()
