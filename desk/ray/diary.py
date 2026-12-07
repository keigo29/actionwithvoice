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
FREE_LIMITS = {"nearby": 4500, "details": 4500, "photo": 900}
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


USAGE_LOCK = threading.Lock()
USAGE_NAME = {"nearby": "場所の名前", "details": "写真の場所", "photo": "写真"}


class Places:
    """Google の場所（Places API (New)）。鍵は Mac の中だけで使い、画面には写真の URL だけを渡す"""

    def __init__(self, key: str = "", http=_https, clock=time.time, usage: str | Path | None = None,
                 limits: dict | None = None):
        self.key = key
        self.http, self.clock = http, clock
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
            "X-Goog-FieldMask": "places.id,places.displayName,places.shortFormattedAddress,places.primaryTypeDisplayName,places.googleMapsUri",
        }, {"locationRestriction": {"circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 100.0}},
            "maxResultCount": 5, "rankPreference": "DISTANCE", "languageCode": "ja", "excludedPrimaryTypes": EXCLUDE_TYPES})
        if code != 200:
            if code:
                print(f"日記：Google の場所を読めませんでした（{code}）")
            return None
        got = None
        for p in d.get("places") or []:
            if PLACE_ID_RE.fullmatch(str(p.get("id") or "")):
                got = {"place_id": p["id"], "name": (p.get("displayName") or {}).get("text", ""),
                       "address": p.get("shortFormattedAddress", ""), "type": (p.get("primaryTypeDisplayName") or {}).get("text", ""),
                       "maps": p.get("googleMapsUri", "")}
                break
        self.near = self.near[-200:] + [(lat, lng, got)]
        return got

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
            if named:
                v.update({"name": named, "named": True})
            else:
                got = self.places.nearby(s["lat"], s["lng"])
                v.update(got or {"name": "", "address": ""})
                v["lat"], v["lng"] = round(s["lat"], 4), round(s["lng"], 4)
            out.append(v)
        return out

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
            v.update(self.places.nearby(v["lat"], v["lng"]) or {})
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
        for v in visits:
            v["photo"] = bool(self.places.ready and v.get("place_id"))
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
