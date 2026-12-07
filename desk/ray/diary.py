"""RayChat の日記（記録タブの「日記」）：行った場所とデイリーを、1日ずつ日記のように出す

- 位置：iPhone の Overland（無料のアプリ）が、裏で位置を送ってくる（POST /api/location）
  - 送られた位置そのもの（線）は Mac の ~/.ray/location/ にだけ置く（自分だけが読める。30日で消す）
  - そこから「同じ所に10分以上いた」を行った場所として拾い、Google の場所の名前をつける
  - 終わった日の行った場所は、Cmd の Data/places/YYYY-MM-DD.json に残す（日記の記録）
- 名前をつけた場所（[diary] places の家など）は、Google に送らず、その名前で出す。Cmd にも緯度経度を書かない
- 写真：Google の場所の写真を、見るたびに取りに行って出すだけ（保存しない）。鍵は keys.env の GOOGLE_MAPS_API_KEY
- 日記の文：AI は使わない。行った場所・デイリー（予定・やったこと・メモ・気分）・筋トレ・お金から、決まった形で書く
"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import datetime as dt
import json
import math
import os
import re
import secrets
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import visuals
from .templates import JST

RADIUS_M = 80          # この中にいたら「同じ所」
STAY_SEC = 10 * 60     # これより長くいたら「行った場所」
MERGE_GAP_SEC = 30 * 60  # 同じ所に戻ってきたのが、この時間より短ければ1つにまとめる
ACC_MAX_M = 200        # これより粗い位置は使わない
NAMED_M = 150          # 名前をつけた場所（家など）とみなす広さ
RAW_DAYS = 30          # 位置そのもの（線）を Mac に置いておく日数
MAX_POINTS = 5000      # 1回で受け取る位置の数
PHOTO_SEC = 3600       # 写真の URL を覚えておく時間（メモリの中だけ。写真そのものは持たない）
PLACES_DIR = "Data/places"
PLACE_ID_RE = re.compile(r"[A-Za-z0-9_-]{10,300}")
EXCLUDE_TYPES = ["atm", "bus_stop", "parking", "electric_vehicle_charging_station"]
API = "https://places.googleapis.com/v1"
# Google の無料の回数（2026-12 調べ：SKU ごとに毎月 Pro 5,000・Enterprise 1,000 回）より少し手前で、その月は止める。
# 場所の名前（Nearby Search Pro）・写真の場所（Place Details）・写真（Place Details Photos：Enterprise）
FREE_LIMITS = {"nearby": 4500, "details": 4500, "photo": 900, "search": 4500, "street": 9000}  # street：ストリートビュー（Essentials 10,000）
STREET_API = "https://maps.googleapis.com/maps/api/streetview"
STREET_ID_RE = re.compile(r"[A-Za-z0-9_-]{16}")
STREET_KEEP = 40  # 取ってきた画像をメモリに置いておく数（読み込み直しで、もう一度お金のかかる頼みをしない）  # search：リンクから場所を探す（Text Search Pro）
# 案2：近い順のままだと、隣の建物や道・交差点を選んでいた（2026-12-07）。「行く場所」の種類を、少し遠くても先に選ぶ
SKIP_TYPES = {"route", "street_address", "intersection", "premise", "subpremise", "plus_code", "postal_code",
              "locality", "sublocality", "sublocality_level_1", "neighborhood", "political", "administrative_area_level_1"}
VISIT_TYPES = {"cafe", "bar", "bakery", "food", "meal_takeaway", "supermarket", "convenience_store", "shopping_mall",
               "department_store", "gym", "fitness_center", "hospital", "doctor", "dentist", "pharmacy", "library", "museum",
               "art_gallery", "park", "movie_theater", "beauty_salon", "hair_care", "hair_salon", "spa", "school",
               "university", "lodging", "hotel", "tourist_attraction", "amusement_park", "zoo", "aquarium", "church",
               "place_of_worship", "bowling_alley", "karaoke", "sports_complex", "stadium", "train_station", "airport"}
VISIT_SUFFIX = ("_restaurant", "_store", "_shop", "_cafe", "_bar", "_park", "_center")
PREFER_EXTRA_M = 40  # いちばん近い所より、これだけ遠くまでなら「行く場所」を先に選ぶ
LEARN_M = 80         # 案3：名前を直した所から、これだけの中なら次からその名前
NAMES_FILE = "place-names.json"  # ~/.ray の中。直した名前と位置（Mac の中だけ）
USAGE_FILE = "places-usage.json"  # ~/.ray の中。机の Ray とサーバーの Ray で一緒に数える


def meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371000 * math.asin(min(1.0, math.sqrt(h)))


def parse_time(s) -> float | None:
    """Overland の時刻（2026-12-07T10:00:00Z・+0900・+09:00）を秒に"""
    if not isinstance(s, str) or not s:
        return None
    s = re.sub(r"Z$", "+00:00", s.strip())
    s = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", s)
    try:
        t = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=JST)
    return t.timestamp()


def hm(t: float) -> str:
    return dt.datetime.fromtimestamp(t, JST).strftime("%H:%M")


def span(sec: float) -> str:
    m = int(round(sec / 60))
    return f"{m // 60}時間{m % 60}分" if m >= 60 and m % 60 else f"{m // 60}時間" if m >= 60 else f"{m}分"


def stays(points: list[dict], radius: float = RADIUS_M, min_sec: float = STAY_SEC) -> list[dict]:
    """位置の並び（時刻の順）から、同じ所に min_sec 以上いた所を拾う"""
    pts = [p for p in points if p.get("acc") is None or p["acc"] <= ACC_MAX_M]
    out: list[dict] = []
    i = 0
    while i < len(pts):
        lat, lng, n = pts[i]["lat"], pts[i]["lng"], 1
        j = i + 1
        while j < len(pts) and meters((lat, lng), (pts[j]["lat"], pts[j]["lng"])) <= radius:
            n += 1
            lat += (pts[j]["lat"] - lat) / n
            lng += (pts[j]["lng"] - lng) / n
            j += 1
        if pts[j - 1]["t"] - pts[i]["t"] >= min_sec:
            out.append({"start": pts[i]["t"], "end": pts[j - 1]["t"], "lat": lat, "lng": lng})
            i = j
        else:
            i += 1
    merged: list[dict] = []
    for s in out:  # ちょっと出て、すぐ戻ってきた：1つにまとめる
        last = merged[-1] if merged else None
        if last and s["start"] - last["end"] <= MERGE_GAP_SEC and meters((last["lat"], last["lng"]), (s["lat"], s["lng"])) <= radius * 1.5:
            last["end"] = s["end"]
        else:
            merged.append(dict(s))
    return merged


def _https(method: str, url: str, headers: dict, body: dict | None = None, timeout: float = 10) -> tuple[int, dict]:
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={**headers, **({"Content-Type": "application/json"} if data else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return r.status, json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode() or "{}")
        except ValueError:
            return e.code, {}
    except (OSError, ValueError):
        return 0, {}


def _raw(url: str, timeout: float = 10) -> tuple[int, bytes, str]:
    """画像のように、JSON でない返事をそのまま読む"""
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=timeout, context=ctx) as r:
            return r.status, r.read(5_000_000), r.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        return e.code, b"", ""
    except (OSError, ValueError):
        return 0, b"", ""


def bearing(a: tuple[float, float], b: tuple[float, float]) -> float:
    """a から b を見る向き（北が0度、時計回り）"""
    la1, la2 = math.radians(a[0]), math.radians(b[0])
    dl = math.radians(b[1] - a[1])
    x = math.sin(dl) * math.cos(la2)
    y = math.cos(la1) * math.sin(la2) - math.sin(la1) * math.cos(la2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


def _types(p: dict) -> set[str]:
    return {str(t) for t in (p.get("types") or []) if t} | ({str(p["primaryType"])} if p.get("primaryType") else set())


def is_visit(p: dict) -> bool:
    """お店・ジム・病院のような「行く場所」か"""
    ts = _types(p)
    return bool(ts & VISIT_TYPES) or any(t.endswith(VISIT_SUFFIX) for t in ts)


def pick_place(places: list, lat: float, lng: float) -> dict | None:
    """Google の候補（近い順）から1つ選ぶ：道や住所だけの所は飛ばし、近くに「行く場所」があればそれを先に"""
    cands = []
    for i, p in enumerate(places):
        if not isinstance(p, dict) or not PLACE_ID_RE.fullmatch(str(p.get("id") or "")):
            continue
        loc = p.get("location") or {}
        try:
            far = meters((lat, lng), (float(loc["latitude"]), float(loc["longitude"])))
        except (KeyError, TypeError, ValueError):
            far = None  # 位置が無ければ、並び順を信じる
        cands.append((i, far, p))
    if not cands:
        return None
    useful = [c for c in cands if not (_types(c[2]) and _types(c[2]) <= SKIP_TYPES)] or cands
    near = min((f for _, f, _ in useful if f is not None), default=None)
    for _, far, p in useful:
        if is_visit(p) and (far is None or near is None or far <= near + PREFER_EXTRA_M):
            return p
    return useful[0][2]


USAGE_LOCK = threading.Lock()
USAGE_NAME = {"nearby": "場所の名前", "details": "写真の場所", "photo": "写真", "search": "リンクの場所", "street": "ストリートビュー"}
# 写真を変える：持ち主が貼った Google マップのリンクから場所を読む（2026-12-07）。Google のアドレスだけを開く
_GTLD = r"google\.(?:com|[a-z]{2}|co\.[a-z]{2}|com\.[a-z]{2})"
MAPS_HOSTS = re.compile(r"^(?:maps\.app\.goo\.gl|goo\.gl|maps\." + _GTLD + r"|(?:www\.)?" + _GTLD + r")$")
MAPS_PLACE_RE = re.compile(r"/maps/place/([^/@?]+)")
MAPS_AT_RE = re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)|@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)")


def maps_link_ok(url: str) -> bool:
    try:
        u = urllib.parse.urlsplit(url.strip())
    except ValueError:
        return False
    return u.scheme == "https" and bool(MAPS_HOSTS.match((u.hostname or "").lower())) and (
        u.hostname.endswith("goo.gl") or u.path.startswith("/maps") or u.hostname.startswith("maps."))


def _follow(url: str, hops: int = 5, timeout: float = 8) -> str:
    """短いリンク（maps.app.goo.gl）の行き先。Google 以外へ飛ぶリンクは、そこで止める（中は読まない）"""
    class Stop(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    try:
        import certifi
        ctx = ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        ctx = ssl.create_default_context()
    op = urllib.request.build_opener(Stop, urllib.request.HTTPSHandler(context=ctx))
    for _ in range(hops):
        if "/maps/place/" in url or "query_place_id=" in url or not urllib.parse.urlsplit(url).hostname.endswith("goo.gl"):
            return url
        try:
            with op.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=timeout) as r:
                return r.geturl()
        except urllib.error.HTTPError as e:
            nxt = e.headers.get("Location") if 300 <= e.code < 400 else None
            if not nxt:
                return url
            nxt = urllib.parse.urljoin(url, nxt)
            if not maps_link_ok(nxt):
                return url
            url = nxt
        except (OSError, ValueError):
            return url
    return url


def parse_maps_link(url: str) -> dict:
    """Google マップのアドレス → {place_id} か {name, lat, lng}"""
    q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
    pid = (q.get("query_place_id") or [""])[0]
    if PLACE_ID_RE.fullmatch(pid):
        return {"place_id": pid}
    out = {}
    m = MAPS_PLACE_RE.search(url)
    if m:
        out["name"] = urllib.parse.unquote_plus(m.group(1))[:80]
    elif q.get("q") or q.get("query"):
        out["name"] = (q.get("q") or q.get("query"))[0][:80]
    hits = list(MAPS_AT_RE.finditer(url))
    m = next((h for h in hits if h.group(1)), None) or (hits[0] if hits else None)  # 場所そのもの（!3d!4d）を、地図のまん中（@）より先に
    if m:
        a, b = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        out["lat"], out["lng"] = float(a), float(b)
    return out


class Places:
    """Google の場所（Places API (New)）。鍵は Mac の中だけで使い、画面には写真の URL だけを渡す"""

    def __init__(self, key: str = "", http=_https, clock=time.time, usage: str | Path | None = None,
                 limits: dict | None = None, raw=_raw):
        self.key = key
        self.http, self.clock, self.raw = http, clock, raw
        self.streets: dict[str, dict] = {}  # 画面に渡した番号 → 撮った所と向き（と、取ってきた画像）
        self.street_at: dict[tuple[float, float], tuple[float, dict | None]] = {}
        self.usage = Path(usage).expanduser() if usage else None
        self.limits = {**FREE_LIMITS, **{k: int(v) for k, v in (limits or {}).items() if k in FREE_LIMITS}}
        self.warned: set[str] = set()
        self.photos: dict[str, tuple[float, dict]] = {}
        self.near: list[tuple[float, float, dict | None]] = []  # 今日の分の名前（メモリの中だけ）

    @property
    def ready(self) -> bool:
        return bool(self.key)

    def _month(self) -> str:
        return dt.datetime.fromtimestamp(self.clock(), JST).strftime("%Y-%m")

    def used(self) -> dict:
        """今月 Google に頼んだ回数（月が変わったら 0 から）"""
        try:
            d = json.loads(self.usage.read_text()) if self.usage and self.usage.exists() else {}
        except (OSError, ValueError):
            d = {}
        return {k: int(v) for k, v in (d.get("counts") or {}).items()} if d.get("month") == self._month() else {}

    @contextlib.contextmanager
    def _file_lock(self):
        """机の Ray とサーバーの Ray が同時に数えても、数がずれないように"""
        if not self.usage:
            yield
            return
        try:
            self.usage.parent.mkdir(parents=True, exist_ok=True)
            f = open(self.usage.with_suffix(".lock"), "a")
        except OSError:
            yield
            return
        with f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def _spend(self, kind: str) -> bool:
        """無料の回数の内なら1回数えて True。超えそうならその月は頼まない（お金がかからないように）"""
        with USAGE_LOCK, self._file_lock():
            counts = self.used()
            if counts.get(kind, 0) >= self.limits[kind]:
                if kind not in self.warned:
                    self.warned.add(kind)
                    print(f"日記：Google の{USAGE_NAME[kind]}は、今月の無料の回数の目安（{self.limits[kind]}回）に達したので、来月まで使いません")
                return False
            counts[kind] = counts.get(kind, 0) + 1
            if self.usage:
                try:
                    self.usage.parent.mkdir(parents=True, exist_ok=True)
                    tmp = self.usage.with_suffix(".tmp")
                    tmp.write_text(json.dumps({"month": self._month(), "counts": counts}))
                    tmp.replace(self.usage)
                except OSError:
                    pass
            return True

    def nearby(self, lat: float, lng: float) -> dict | None:
        if not self.key:
            return None
        for la, lo, got in self.near:
            if meters((la, lo), (lat, lng)) <= 40:
                return got
        if not self._spend("nearby"):
            return None
        code, d = self.http("POST", f"{API}/places:searchNearby", {
            "X-Goog-Api-Key": self.key,
            "X-Goog-FieldMask": "places.id,places.displayName,places.shortFormattedAddress,places.primaryTypeDisplayName,places.googleMapsUri,"
                                "places.location,places.types,places.primaryType",
        }, {"locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 100.0}},
            "maxResultCount": 5, "rankPreference": "DISTANCE", "languageCode": "ja", "excludedPrimaryTypes": EXCLUDE_TYPES})
        if code != 200:
            if code:
                print(f"日記：Google の場所を読めませんでした（{code}）")
            return None
        p = pick_place(d.get("places") or [], lat, lng)
        got = None
        if p:
            got = {"place_id": p["id"], "name": (p.get("displayName") or {}).get("text", ""),
                   "address": p.get("shortFormattedAddress", ""), "type": (p.get("primaryTypeDisplayName") or {}).get("text", ""),
                   "maps": p.get("googleMapsUri", "")}
        self.near = self.near[-200:] + [(lat, lng, got)]
        return got

    # --- Google の写真が無い場所は、ストリートビューの画像で代わりにする（2026-12-07・案A）
    def street(self, lat: float, lng: float, width: int = 640) -> dict | None:
        """その場所の前の道の画像を、Ray のアドレス（/api/street/…）で返す。あるか調べるのは無料（メタデータ）"""
        if not self.key:
            return None
        spot = (round(lat, 5), round(lng, 5))
        hit = self.street_at.get(spot)
        if hit and self.clock() - hit[0] < PHOTO_SEC:
            return hit[1]
        q = urllib.parse.urlencode({"location": f"{lat},{lng}", "radius": 60, "source": "outdoor", "key": self.key})
        code, d = self.http("GET", f"{STREET_API}/metadata?{q}", {})
        got = None
        loc = d.get("location") or {}
        if code == 200 and d.get("status") == "OK" and d.get("pano_id") and "lat" in loc:
            sid = secrets.token_urlsafe(12)[:16]
            self.streets[sid] = {"pano": str(d["pano_id"]), "w": max(200, min(int(width), 640)),
                                 "heading": round(bearing((float(loc["lat"]), float(loc["lng"])), (lat, lng)))}
            while len(self.streets) > 500:
                self.streets.pop(next(iter(self.streets)))
            got = {"url": f"/api/street/{sid}.jpg", "by": ["ストリートビュー"]}
        elif d.get("status") == "REQUEST_DENIED" and "street-denied" not in self.warned:
            self.warned.add("street-denied")
            print("日記：ストリートビューを使えません。Google Cloud で Street View Static API を有効にし、鍵の制限に足してください")
        self.street_at[spot] = (self.clock(), got)
        return got

    def street_image(self, sid: str) -> bytes | None:
        """画面が /api/street/… を読みに来たときに、Google から画像を取る（鍵は画面に出さない。Mac に保存しない）"""
        s = self.streets.get(sid) if STREET_ID_RE.fullmatch(sid or "") else None
        if not s or not self.key:
            return None
        if s.get("jpg"):
            return s["jpg"]
        if not self._spend("street"):
            return None
        q = urllib.parse.urlencode({"size": f"{s['w']}x{round(s['w'] * 0.62)}", "pano": s["pano"], "heading": s["heading"],
                                    "pitch": 5, "fov": 80, "return_error_code": "true", "key": self.key})
        code, body, kind = self.raw(f"{STREET_API}?{q}")
        if code != 200 or not kind.startswith("image/") or not body:
            return None
        s["jpg"] = body
        kept = [k for k, v in self.streets.items() if v.get("jpg")]
        for k in kept[:-STREET_KEEP]:
            self.streets[k].pop("jpg", None)
        return body

    def from_link(self, url: str, follow=_follow) -> dict | None:
        """持ち主が貼った Google マップのリンク → {place_id, name, address, maps}。分からなければ None"""
        if not self.key or not maps_link_ok(url):
            return None
        got = parse_maps_link(follow(url.strip()))
        fields = "places.id,places.displayName,places.shortFormattedAddress,places.googleMapsUri"
        if got.get("place_id"):
            if not self._spend("details"):
                return None
            code, d = self.http("GET", f"{API}/places/{got['place_id']}?languageCode=ja", {
                "X-Goog-Api-Key": self.key, "X-Goog-FieldMask": fields.replace("places.", "")})
            p = d if code == 200 else None
        elif got.get("name"):
            if not self._spend("search"):
                return None
            body = {"textQuery": got["name"], "languageCode": "ja", "maxResultCount": 1}
            if "lat" in got:
                body["locationBias"] = {"circle": {"center": {"latitude": got["lat"], "longitude": got["lng"]}, "radius": 300.0}}
            code, d = self.http("POST", f"{API}/places:searchText", {"X-Goog-Api-Key": self.key, "X-Goog-FieldMask": fields}, body)
            p = ((d.get("places") or [None])[0]) if code == 200 else None
        else:
            return None
        if not isinstance(p, dict) or not PLACE_ID_RE.fullmatch(str(p.get("id") or "")):
            return None
        return {"place_id": p["id"], "name": (p.get("displayName") or {}).get("text", ""),
                "address": p.get("shortFormattedAddress", ""), "maps": p.get("googleMapsUri", "")}

    def photo(self, place_id: str, width: int = 800) -> dict | None:
        """その場所の写真の URL（Google のもの）と、撮った人の名前。写真そのものは取ってこない"""
        if not self.key or not PLACE_ID_RE.fullmatch(place_id or ""):
            return None
        hit = self.photos.get(place_id)
        if hit and self.clock() - hit[0] < PHOTO_SEC:
            return hit[1]
        if self.used().get("photo", 0) >= self.limits["photo"] or not self._spend("details"):
            return None  # 写真の回数が尽きたら、写真の場所も調べない
        code, d = self.http("GET", f"{API}/places/{place_id}", {"X-Goog-Api-Key": self.key, "X-Goog-FieldMask": "photos"})
        ph = (d.get("photos") or [None])[0] if code == 200 else None
        got = None
        if ph and str(ph.get("name", "")).startswith(f"places/{place_id}/photos/") and self._spend("photo"):
            q = urllib.parse.urlencode({"maxWidthPx": max(200, min(int(width), 1600)), "skipHttpRedirect": "true"})
            code, m = self.http("GET", f"{API}/{ph['name']}/media?{q}", {"X-Goog-Api-Key": self.key})
            uri = str(m.get("photoUri") or "") if code == 200 else ""
            if uri.startswith("https://"):
                by = [a.get("displayName", "") for a in ph.get("authorAttributions") or [] if isinstance(a, dict)]
                got = {"url": uri, "by": [b for b in by if b][:2]}
        self.photos[place_id] = (self.clock(), got)
        return got


class Diary:
    def __init__(self, cfg: dict, folder: str | Path = "~/.ray", places: Places | None = None,
                 save=None, pull=None, now=None):
        from . import actions
        self.cfg = cfg
        self.root = Path(cfg["cmd_dir"]).expanduser()
        d = cfg.get("diary") or {}
        self.dir = Path(folder).expanduser()
        self.raw = self.dir / "location"
        self.places = places or Places(os.environ.get("GOOGLE_MAPS_API_KEY", "") or str(d.get("google_key") or ""),
                                       usage=Path(folder).expanduser() / USAGE_FILE, limits=d.get("google_limits"))
        self.named = self._named(d.get("places") or {})
        self.save = save or actions.save
        self.pull = pull or actions.pull_first
        self.now = now or (lambda: dt.datetime.now(JST))
        self.lock = threading.Lock()
        self.busy = threading.Lock()
        self.later = lambda f: threading.Thread(target=f, daemon=True).start()
        self._token = str(d.get("token") or "")

    @staticmethod
    def _named(places: dict) -> list[tuple[str, float, float]]:
        out = []
        for name, where in places.items():
            m = re.fullmatch(r"\s*([-+]?\d+(?:\.\d+)?)\s*,\s*([-+]?\d+(?:\.\d+)?)\s*", str(where))
            if m:
                out.append((str(name)[:40], float(m[1]), float(m[2])))
        return out

    # ------------------------------------------------------------ 合言葉（Overland に書く URL の中）

    def token(self) -> str:
        """[diary] token か、無ければ Ray が作って ~/.ray/diary-token に置いたもの"""
        if len(self._token) >= 16:
            return self._token
        p = self.dir / "diary-token"
        with self.lock:
            try:
                t = p.read_text(encoding="utf-8").strip()
            except OSError:
                t = ""
            if len(t) < 16:
                t = secrets.token_urlsafe(24)
                self._write(p, t.encode())
        self._token = t
        return t

    def _write(self, p: Path, data: bytes) -> None:
        p.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        if p.parent != self.dir:
            os.chmod(p.parent, 0o700)
        tmp = p.with_suffix(f".{secrets.token_hex(4)}.tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)

    # ------------------------------------------------------------ 受け取る（Overland）

    def ingest(self, body: dict) -> int:
        """Overland の {"locations": [GeoJSON の点…]} を、日ごとのファイルに足す。足した数を返す"""
        locs = body.get("locations") if isinstance(body, dict) else None
        if not isinstance(locs, list):
            return 0
        days: dict[str, list[str]] = {}
        for f in locs[:MAX_POINTS]:
            try:
                lng, lat = f["geometry"]["coordinates"][:2]
                lat, lng = float(lat), float(lng)
                props = f.get("properties") or {}
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            t = parse_time(props.get("timestamp"))
            if t is None or not (-90 <= lat <= 90 and -180 <= lng <= 180):
                continue
            acc = props.get("horizontal_accuracy")
            p = {"t": round(t), "lat": round(lat, 6), "lng": round(lng, 6)}
            if isinstance(acc, (int, float)) and acc >= 0:
                p["acc"] = round(acc)
            day = dt.datetime.fromtimestamp(t, JST).date().isoformat()
            days.setdefault(day, []).append(json.dumps(p, separators=(",", ":")))
        with self.lock:
            self.raw.mkdir(parents=True, exist_ok=True)
            os.chmod(self.dir, 0o700)
            os.chmod(self.raw, 0o700)
            for day, lines in days.items():
                p = self.raw / f"{day}.jsonl"
                new = not p.exists()
                with p.open("a", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
                if new:
                    os.chmod(p, 0o600)
        if days:
            self.later(self.finish_days)  # 前の日の分を Cmd に残す（裏で。Overland を待たせない）
        return sum(len(v) for v in days.values())

    def points(self, day: str) -> list[dict]:
        p = self.raw / f"{day}.jsonl"
        out = []
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                try:
                    d = json.loads(line)
                    out.append({"t": float(d["t"]), "lat": float(d["lat"]), "lng": float(d["lng"]), "acc": d.get("acc")})
                except (ValueError, KeyError, TypeError):
                    continue
        except OSError:
            return []
        out.sort(key=lambda d: d["t"])
        return out

    def has_points(self) -> bool:
        return self.raw.is_dir() and any(self.raw.glob("*.jsonl"))

    # ------------------------------------------------------------ 行った場所

    def visits(self, day: str) -> list[dict]:
        """その日の行った場所（時刻の順）。名前は、名前をつけた場所か Google の場所"""
        out = []
        for s in stays(self.points(day)):
            v = {"start": hm(s["start"]), "end": hm(s["end"]), "minutes": int(round((s["end"] - s["start"]) / 60))}
            named = next((n for n, la, lo in self.named if meters((la, lo), (s["lat"], s["lng"])) <= NAMED_M), None)
            learned = None if named else self.learned_place(s["lat"], s["lng"])
            if named:
                v.update({"name": named, "named": True})
            elif learned:  # 前に持ち主が直した名前。写真は、そのとき出ていた場所のものを使う
                v.update(learned)
                v["lat"], v["lng"] = round(s["lat"], 4), round(s["lng"], 4)
            else:
                got = self.places.nearby(s["lat"], s["lng"])
                v.update(got or {"name": "", "address": ""})
                v["lat"], v["lng"] = round(s["lat"], 4), round(s["lng"], 4)
            out.append(v)
        return out

    # --- 案3：持ち主が直した名前を覚えて、次からその場所はその名前にする（2026-12-07）
    def _names_path(self) -> Path:
        return self.dir / NAMES_FILE

    def learned(self) -> list[dict]:
        try:
            d = json.loads(self._names_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [x for x in d if isinstance(x, dict) and x.get("name") and "lat" in x and "lng" in x] if isinstance(d, list) else []

    def learned_place(self, lat: float, lng: float) -> dict | None:
        """直した名前の中で、いちばん近いもの → 日記の場所の中身（名前と、写真に使う Google の場所）"""
        best = None
        for x in self.learned():
            try:
                far = meters((float(x["lat"]), float(x["lng"])), (lat, lng))
            except (TypeError, ValueError):
                continue
            if far <= LEARN_M and (best is None or far < best[0]):
                best = (far, x)
        if not best:
            return None
        x = best[1]
        if not x.get("place_id") and self.places.ready:
            # 写真の場所を覚える前に直した名前：一度だけ Google に聞いて、写真の場所を足して覚え直す
            got = self.places.nearby(float(x["lat"]), float(x["lng"])) or {}
            if got.get("place_id"):
                x = self._remember(float(x["lat"]), float(x["lng"]), str(x["name"]), got, at=x.get("at"))
        out = {"name": str(x["name"]), "learned": True}
        out.update({k: x[k] for k in ("place_id", "address", "maps") if x.get(k)})
        return out

    def learned_name(self, lat: float, lng: float) -> str | None:
        got = self.learned_place(lat, lng)
        return got["name"] if got else None

    def _remember(self, lat: float, lng: float, name: str, place: dict | None, at=None) -> dict:
        """直した名前を覚える（同じ所の古いものは置きかえる）。name が空なら忘れる"""
        entry = {"name": name, "lat": round(lat, 5), "lng": round(lng, 5), "at": at or self.now().strftime("%Y-%m-%d")}
        place = place or {}
        if PLACE_ID_RE.fullmatch(str(place.get("place_id") or "")):
            entry.update({k: str(place[k]) for k in ("place_id", "address", "maps") if place.get(k)})
        with self.lock:
            names = [x for x in self.learned() if meters((float(x["lat"]), float(x["lng"])), (lat, lng)) > LEARN_M]
            if name:
                names.append(entry)
            p = self._names_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(names, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            tmp.replace(p)
        return entry

    def rename(self, day: str, i, name: str, link: str = "") -> tuple[bool, str]:
        """日記の行った場所の名前を直す。その位置を覚えて、次からもその名前にする。空にすると、覚えた名前を消す
        link：Google マップのリンク。写真・住所・地図のリンクを、その場所のものに変える（名前が空なら、その場所の名前）"""
        name = " ".join(str(name or "").split())[:40]
        link = str(link or "").strip()
        place = None
        if link:
            if not maps_link_ok(link):
                return False, "Google マップのリンク（https://maps.app.goo.gl/… など）を貼ってください"
            place = self.places.from_link(link)
            if not place:
                return False, "リンクから場所が分かりませんでした（Google マップで場所を開いて「共有」のリンクを貼ってください）"
            name = name or place["name"][:40]
        try:
            d = dt.date.fromisoformat(str(day))
        except ValueError:
            return False, "日付が読めません"
        if not isinstance(i, int) or isinstance(i, bool) or i < 0:
            return False, "どの場所か分かりません"
        past = d < self.now().date()
        visits = (self.record(d.isoformat()) if past else self.visits(d.isoformat())) or []
        if i >= len(visits):
            return False, "その場所はありません（画面を読み直してください）"
        v = visits[i]
        if "lat" not in v or "lng" not in v:
            return False, "家などの名前は、config.toml の [diary] places で変えてください"
        lat, lng = float(v["lat"]), float(v["lng"])
        # 写真は、リンクがあればその場所のもの。無ければ今出ている場所のものをそのまま使う（名前を直しても写真は消さない）
        self._remember(lat, lng, name, place or v)
        if past and name:  # 残してある日の記録も直す
            for k in ("type", "photo", "named"):  # 種類は Google の場所の種類なので消す
                v.pop(k, None)
            if place:
                v.update({k: place[k] for k in ("place_id", "address", "maps") if place.get(k)})
            v.update({"name": name, "learned": True})
            rp = self.record_path(d.isoformat())
            with self.lock:
                rp.write_text(json.dumps({"date": d.isoformat(), "visits": visits}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            self.save(self.cfg, rp, f"日記：{d.isoformat()} の行った場所の名前を「{name}」に直す")
        return True, name

    def record_path(self, day: str) -> Path:
        return self.root / PLACES_DIR / f"{day}.json"

    def record(self, day: str) -> list[dict] | None:
        try:
            d = json.loads(self.record_path(day).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return [v for v in d.get("visits", []) if isinstance(v, dict)] if isinstance(d, dict) else None

    def finish(self, day: str) -> list[dict]:
        """終わった日の行った場所を、Cmd に残す（もう残してあれば、それを使う）"""
        got = self.record(day)
        if got is not None:
            return self._fill(day, got)
        visits = self.visits(day)
        p = self.record_path(day)
        with self.lock:
            if p.exists():
                return self.record(day) or []
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"date": day, "visits": visits}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        self.save(self.cfg, p, f"日記：{day} の行った場所（{len(visits)}か所）")
        return visits

    def _fill(self, day: str, visits: list[dict]) -> list[dict]:
        """鍵を入れる前に残した日：名前の無い場所に、あとから名前をつける"""
        todo = [v for v in visits if not v.get("name") and not v.get("named") and "lat" in v]
        if not todo or not self.places.ready:
            return visits
        for v in todo:
            v.update(self.learned_place(v["lat"], v["lng"]) or self.places.nearby(v["lat"], v["lng"]) or {})
        if any(v.get("name") for v in todo):
            p = self.record_path(day)
            with self.lock:
                p.write_text(json.dumps({"date": day, "visits": visits}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            self.save(self.cfg, p, f"日記：{day} の行った場所に名前をつける")
        return visits

    def finish_days(self) -> None:
        """今日より前で、まだ Cmd に残していない日を残す。古い位置（線）は消す"""
        if not self.busy.acquire(blocking=False):
            return  # 前の分を残している途中
        try:
            self._finish_days()
        finally:
            self.busy.release()

    def _finish_days(self) -> None:
        today = self.now().date()
        for p in sorted(self.raw.glob("*.jsonl")) if self.raw.is_dir() else []:
            try:
                day = dt.date.fromisoformat(p.stem)
            except ValueError:
                continue
            if day >= today:
                continue
            try:
                self.finish(day.isoformat())
            except Exception as e:  # noqa: BLE001 1日分の失敗で、ほかの日は止めない
                print(f"日記：{day} を残せませんでした：{e}")
                continue
            if (today - day).days > RAW_DAYS and self.record_path(day.isoformat()).exists():
                p.unlink(missing_ok=True)

    # ------------------------------------------------------------ その日のデイリー

    def daily(self, day: str) -> dict:
        d = dt.date.fromisoformat(day)
        folder = self.root / f"{d:%Y/%m/%d}"
        text = visuals.read(folder / "デイリー.md")
        props = visuals.frontmatter(text)
        body = _body(text)
        out: dict = {"ideas": [], "memo": [], "observe": [], "worries": [], "review": [], "events": [], "done": [],
                     "left": 0, "moods": [], "weight": None, "checks": [], "notes": [], "exists": bool(text)}
        sec = ""
        for line in body.splitlines():
            if line.startswith("## "):
                sec = line[3:].strip()
                continue
            if re.match(r"^>\s*\[!abstract\]", line):
                sec = "振り返り"
                continue
            if sec == "振り返り":
                if line.startswith(">"):
                    t = line[1:].strip()
                    if t:
                        out["review"].append(t)
                    continue
                sec = ""
            t = visuals.TODO_RE.match(line)
            if t:
                if t[1] != " ":
                    out["done"].append(visuals.clean_title(t[2]))
                else:
                    out["left"] += 1
                continue
            mood = visuals.MOOD_RE.match(line)
            if mood:
                out["moods"].append({"score": int(mood[1]), "note": mood[2].strip()})
                continue
            w = visuals.WEIGHT_RE.match(line)
            if w:
                out["weight"] = float(w[1])
                continue
            m = re.match(r"^\s*-\s+(.*)$", line)
            item = m[1].strip() if m else ""
            if not item:
                continue
            if sec == "予定":
                e = visuals.EVENT_RE.match(line)
                if e:
                    out["events"].append({"start": e[1].zfill(5), "end": e[2].zfill(5) if e[2] else "", "title": visuals.clean_title(e[3])})
                    continue
            if item.startswith("観察："):
                if item[3:].strip():
                    out["observe"].append(item[3:].strip())
            elif sec == "思いついたこと":
                out["ideas"].append(item)
            elif sec == "メモ":
                out["memo"].append(item)
            elif sec == "悩み":
                out["worries"].append(item)
        # ほかのノートに書いた、その日の予定（## YYYY-MM-DD の下など）
        seen = {(e["start"], e["title"]) for e in out["events"]}
        for e in visuals.collect_events(self.root):
            if e["date"] == day and e["kind"] in ("event", "milestone") and (e["start"], e["title"]) not in seen \
                    and not e["source"].startswith(f"{d:%Y/%m/%d}/デイリー") and not _example(e["source"]):
                out["events"].append({"start": e["start"], "end": e["end"], "title": e["title"]})
        out["events"].sort(key=lambda e: e["start"] or "99:99")
        labels = self._checks()
        for k, v in props.items():
            if str(v).strip() == "1" and k in labels:
                out["checks"].append(labels[k])
        for p in sorted(folder.glob("*.md")) if folder.is_dir() else []:
            if p.name == "デイリー.md":
                continue
            lead = next((ln.strip() for ln in _body(visuals.read(p)).splitlines() if ln.strip() and not ln.startswith("#")), "")
            out["notes"].append({"title": p.stem, "path": p.relative_to(self.root).as_posix(), "lead": lead[:120]})
        return out

    def _checks(self) -> dict[str, str]:
        """毎日確認の表：プロパティ → 項目の名前"""
        out = {}
        for line in visuals.read(self.root / "Notes" / "毎日確認.md").splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) >= 5 and cells[0] not in ("項目", "") and not set(cells[0]) <= set("-:"):
                out[cells[4]] = cells[0]
        return out

    def workout(self, day: str) -> dict | None:
        p = self.root / "Data" / "kintore" / "sets.csv"
        if not p.exists():
            return None
        sets, vol, start, names = 0, 0.0, "", []
        with p.open(encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("date") != day or r.get("kind") not in ("normal", ""):
                    continue
                sets += 1
                try:
                    vol += float(r.get("volume_kg") or 0)
                except ValueError:
                    pass
                if r.get("start") and (not start or r["start"] < start):
                    start = r["start"]
                if r.get("exercise") and r["exercise"] not in names:
                    names.append(r["exercise"])
        return {"sets": sets, "volume": round(vol), "start": start[:5], "exercises": names} if sets else None

    def money(self, day: str) -> dict | None:
        p = self.root / "Data" / "kakei.json"
        try:
            data = json.loads(visuals.read(p))
        except ValueError:
            return None
        items = []
        for t in data.get("txs", []) if isinstance(data, dict) else []:
            if t.get("date") == day and t.get("type") == "expense":
                cat = visuals.KAKEI_LABELS.get(t.get("category"), t.get("category") or "未分類")
                items.append({"category": cat, "amount": int(t.get("amount", 0)), "memo": str(t.get("memo") or "")[:40]})
        return {"expense": sum(i["amount"] for i in items), "items": items} if items else None

    # ------------------------------------------------------------ 1日分

    def day(self, params: dict) -> dict:
        today = self.now().date()
        try:
            d = dt.date.fromisoformat(str(params.get("date") or ""))
        except ValueError:
            d = today
        d = min(d, today)
        day = d.isoformat()
        visits = self.finish(day) if d < today and (self.raw / f"{day}.jsonl").exists() else (
            self.record(day) if d < today else self.visits(day))
        visits = visits or []
        for v in visits:  # Google の写真が無ければ、ストリートビュー（位置のある場所）
            v["photo"] = bool(self.places.ready and (v.get("place_id") or ("lat" in v and not v.get("named"))))
        daily = self.daily(day)
        gym, money = self.workout(day), self.money(day)
        timeline = [{"time": v["start"], "end": v["end"], "kind": "visit", "i": i} for i, v in enumerate(visits)]
        timeline += [{"time": e["start"], "end": e["end"], "kind": "event", "title": e["title"]} for e in daily["events"]]
        if gym:
            timeline.append({"time": gym["start"], "end": "", "kind": "workout", "title": "筋トレ"})
        timeline.sort(key=lambda x: x["time"] or "99:99")
        return {
            "date": day, "today": today.isoformat(), "title": f"{d.month}月{d.day}日（{visuals.WEEK[d.weekday()]}）",
            "prev": (d - dt.timedelta(days=1)).isoformat(), "next": (d + dt.timedelta(days=1)).isoformat() if d < today else "",
            "summary": summary(visits, daily, gym), "visits": visits, "timeline": timeline, "daily": daily,
            "workout": gym, "money": money,
            "location": {"ready": self.has_points(), "photos": self.places.ready},
        }

    def setup(self) -> dict:
        """Overland に書く受け口の合言葉（画面が、自分のアドレスに /api/location?token= をつけて出す）"""
        return {"path": "/api/location", "token": self.token(), "photos": self.places.ready, "ready": self.has_points()}

    def check(self, given: str) -> bool:
        import hmac
        return bool(given) and hmac.compare_digest(given.encode(), self.token().encode())


def _body(text: str) -> str:
    """先頭のプロパティ（--- の間）を除いた本文"""
    if text.startswith("---"):
        end = text.find("\n---", 3)
        if end >= 0:
            return text[end + 4:].split("\n", 1)[1] if "\n" in text[end + 4:] else ""
    return text


def _example(rel: str) -> bool:
    from .views import _example as ex
    return ex(rel)


def summary(visits: list[dict], daily: dict, gym: dict | None) -> str:
    """日記の書き出し（AI は使わない。決まった形で書く）"""
    out = []
    away = [v for v in visits if not v.get("named")]
    if away:
        long = max(away, key=lambda v: v.get("minutes", 0))
        out.append(f"{len(away)}か所に出かけました。" + (f"いちばん長くいたのは{long['name']}（{span(long['minutes'] * 60)}）。" if long.get("name") else ""))
    elif visits:
        out.append(f"{'・'.join(dict.fromkeys(v['name'] for v in visits))}で過ごしました。")
    if daily["events"]:
        out.append(f"予定は{len(daily['events'])}件。")
    if daily["done"]:
        out.append(f"やることを{len(daily['done'])}個終えました。")
    if gym:
        out.append(f"筋トレをしました（{'・'.join(gym['exercises'][:2])}{'など' if len(gym['exercises']) > 2 else ''}）。")
    if daily["moods"]:
        m = daily["moods"][-1]
        out.append(f"気分は {m['score']}/5" + (f"「{m['note']}」。" if m["note"] else "。"))
    return "".join(out) or "まだ、この日の記録はありません。"
