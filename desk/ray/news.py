"""RayChat のニュースタブ：RSS・Atom を読んで、一覧にする（Feedly のように、出どころと用語を選ぶ）

- 選んだ出どころと用語は、Cmd の Notes/ニュースの設定.md に書く（MD Workstation や iPhone でも同じものが見える）
- 読むのは http・https の RSS 2.0 と Atom だけ。大きさ・待ち時間に上限。XML の宣言（DOCTYPE・ENTITY）があるものは捨てる
- 自分の Mac や家の中のアドレス（localhost・192.168.* など）は読まない
- AI は呼ばない。外へ渡すのは、フィードの URL への取りに行くことだけ（持ち主の記録は渡さない）
"""

from __future__ import annotations

import datetime as dt
import email.utils
import html
import ipaddress
import re
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SETTINGS = "Notes/ニュースの設定.md"
CACHE_SEC = 600
MAX_BYTES = 2_000_000
TIMEOUT = 8
PER_SOURCE = 30
MAX_SOURCES = 20
MAX_TERMS = 30
UA = "RayChat-news/1.0"

# 選ぶだけで足せる出どころ（公式のフィード。止まっていたら、その出どころだけ「読めませんでした」と出る）
PRESETS = [
    {"group": "一般", "name": "NHK 主要ニュース", "url": "https://www3.nhk.or.jp/rss/news/cat0.xml"},
    {"group": "一般", "name": "NHK 経済", "url": "https://www3.nhk.or.jp/rss/news/cat5.xml"},
    {"group": "一般", "name": "NHK 科学・文化", "url": "https://www3.nhk.or.jp/rss/news/cat3.xml"},
    {"group": "IT", "name": "ITmedia NEWS", "url": "https://rss.itmedia.co.jp/rss/2.0/news_bursts.xml"},
    {"group": "IT", "name": "Publickey", "url": "https://www.publickey1.jp/atom.xml"},
    {"group": "IT", "name": "GIGAZINE", "url": "https://gigazine.net/news/rss_2.0/"},
    {"group": "開発", "name": "Zenn", "url": "https://zenn.dev/feed"},
    {"group": "開発", "name": "はてなブックマーク IT", "url": "https://b.hatena.ne.jp/hotentry/it.rss"},
]
DEFAULT_URLS = [PRESETS[0]["url"], PRESETS[3]["url"]]

LINE_RE = re.compile(r"^\s*[-*]\s+(.*\S)\s*$")
TAG_RE = re.compile(r"<[^>]+>")


# ------------------------------------------------------------ 設定（Cmd のノート）

def default_settings() -> dict:
    return {"sources": [{"name": p["name"], "url": p["url"]} for p in PRESETS if p["url"] in DEFAULT_URLS], "terms": []}


def read_settings(root: Path) -> dict:
    p = root / SETTINGS
    if not p.is_file():
        return default_settings()
    sources, terms, sec = [], [], ""
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.startswith("## "):
            sec = line[3:].strip()
            continue
        m = LINE_RE.match(line)
        if not m:
            continue
        if sec == "出どころ":
            name, _, url = m[1].rpartition(" ")
            if url.startswith(("http://", "https://")):
                sources.append({"name": name.strip() or urllib.parse.urlsplit(url).netloc, "url": url})
        elif sec == "用語":
            terms.append(m[1].strip())
    return {"sources": sources[:MAX_SOURCES], "terms": terms[:MAX_TERMS]}


def clean_settings(d: dict) -> tuple[dict | None, str]:
    """画面から届いた設定を整える。だめなら (None, 理由)"""
    sources, seen = [], set()
    for s in (d.get("sources") or [])[:MAX_SOURCES]:
        if not isinstance(s, dict):
            continue
        url = str(s.get("url") or "").strip()
        name = re.sub(r"\s+", " ", str(s.get("name") or "")).strip()[:60]
        ok, why = check_url(url)
        if not ok:
            return None, why
        if url in seen:
            continue
        seen.add(url)
        sources.append({"name": name or urllib.parse.urlsplit(url).netloc, "url": url})
    terms = []
    for t in (d.get("terms") or [])[:MAX_TERMS]:
        t = re.sub(r"\s+", " ", str(t or "")).strip()[:40]
        if t and not t.startswith(("#", "-", "[")) and t.lower() not in [x.lower() for x in terms]:
            terms.append(t)
    return {"sources": sources, "terms": terms}, ""


def write_settings(root: Path, s: dict) -> Path:
    lines = ["---", "tags: [ニュース, ray]", "---", "# ニュースの設定", "",
             "RayChat のニュースタブで選んだものです（画面から直すと、ここが書きかわります）。", "",
             "## 出どころ"]
    lines += [f"- {x['name']} {x['url']}" for x in s["sources"]]
    lines += ["", "## 用語"]
    lines += [f"- {t}" for t in s["terms"]]
    p = root / SETTINGS
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


# ------------------------------------------------------------ 読む

def _private(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False  # 引けないものは、そのあと読めずに「読めませんでした」になる
    for i in infos:
        ip = ipaddress.ip_address(i[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


def check_url(url: str) -> tuple[bool, str]:
    u = urllib.parse.urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or len(url) > 500:
        return False, "出どころは http か https のアドレスで入れてください"
    if u.hostname == "localhost" or _private(u.hostname):
        return False, "自分の機械や家の中のアドレスは読めません"
    return True, ""


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not check_url(newurl)[0]:
            raise urllib.error.URLError("つなぎ先が使えません")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> bytes:
    ok, why = check_url(url)
    if not ok:
        raise ValueError(why)
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"})
    with urllib.request.build_opener(_Redirect).open(req, timeout=TIMEOUT) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("大きすぎます")
    return data


def _text(e: ET.Element | None) -> str:
    return "".join(e.itertext()).strip() if e is not None else ""


def _plain(s: str, n: int = 140) -> str:
    s = html.unescape(TAG_RE.sub(" ", s or ""))
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[:n] + "…"


def _date(s: str) -> str:
    """日時を ISO（日本時間ではなく UTC）にそろえる。読めなければ空"""
    s = (s or "").strip()
    if not s:
        return ""
    try:
        d = email.utils.parsedate_to_datetime(s)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_link(u: str) -> str:
    u = (u or "").strip()
    return u if u.startswith(("http://", "https://")) else ""


def parse(data: bytes) -> list[dict]:
    """RSS 2.0・RSS 1.0（RDF）・Atom を、{title, link, date, summary} の一覧にする"""
    head = data[:4096].lower()
    if b"<!doctype" in head or b"<!entity" in data[:20000].lower():
        raise ValueError("読めない形です")
    root = ET.fromstring(data)
    tag = lambda e: e.tag.rsplit("}", 1)[-1].lower()  # noqa: E731 名前空間をはずす
    out = []
    for e in root.iter():
        t = tag(e)
        if t not in ("item", "entry"):
            continue
        kids = {}
        for k in e:
            kids.setdefault(tag(k), k)
        link = ""
        if t == "entry":
            for k in e:
                if tag(k) == "link" and k.get("rel", "alternate") == "alternate":
                    link = k.get("href", "")
                    break
        else:
            link = _text(kids.get("link"))
        # 子のない要素は「偽」になるので、or ではなく名前の有無で選ぶ
        first = lambda *names: next((kids[n] for n in names if n in kids), None)  # noqa: E731
        title = _plain(_text(kids.get("title")), 200)
        if not title or not _safe_link(link):
            continue
        out.append({"title": title, "link": _safe_link(link),
                    "date": _date(_text(first("pubdate", "date", "published", "updated"))),
                    "summary": _plain(_text(first("description", "summary", "encoded", "content")))})
    return out[:PER_SOURCE]


def hits(item: dict, terms: list[str]) -> list[str]:
    hay = f"{item['title']} {item['summary']}".lower()
    return [t for t in terms if t.lower() in hay]


GENERAL_URLS = {p["url"] for p in PRESETS if p["group"] == "一般"}
EXPORT = "Data/news.json"
EXPORT_SEC = 3600
NEWS_ASK_RE = re.compile(r"ニュース|速報")
# 「ニュース」のほかに話題がある頼み（例：トヨタのニュース）は、これまでどおり調べに行く
_PLAIN_RE = re.compile(r"^(?:ねえ|あの|ちょっと|今日の|今の|最近の|きょうの|いまの|朝の|今朝の|主な|主要な|一般の)*(?:ニュース|速報)"
                       r"(?:を|は|って|、)*(?:なに|何|どう|ある|教えて|聞かせて|読んで|知りたい|お願い|ください|くれ|ない|です|ます|\?|？|。|\s)*$")


def is_plain_news_ask(text: str) -> bool:
    t = re.sub(r"\s+", "", text or "")
    return bool(NEWS_ASK_RE.search(t)) and bool(_PLAIN_RE.match(t))


def _voiceable(title: str) -> str:
    """読み上げ用：記号を「、」に、かっこは外す。英字が混ざる見出しは呼び出し側で後回しにする"""
    t = re.sub(r"[「」『』（）()\[\]【】<>＜＞\"'“”]", "", title)
    t = re.sub(r"[:：;；/／|｜･・\-－—―〜~]+", "、", t)
    t = re.sub(r"[%％]", "パーセント", t)
    t = re.sub(r"\s+", "", t).strip("、")
    return t[:60]


def _has_latin(s: str) -> bool:
    return bool(re.search(r"[A-Za-z]", s))


def voice_digest(root: Path, shared: "News | None" = None, general: int = 3) -> list[str]:
    """声のニュースで話す文だけを返す（取れなければ空）"""
    return [s for _, s in voice_scenes(root, shared, general)]


def voice_scenes(root: Path, shared: "News | None" = None, general: int = 3) -> list[tuple[str, str]]:
    """声のニュース：重要な一般ニュースを先に話し、そのあとに、選んだ用語の知らせと別の出どころの新着を話す。
    重要度は RSS に無いので、一般の出どころ（NHK など）の新しいものを上から数件とする。
    [(画面の指示の行, 話す文)] を返す。画面は見出しの表で、いま話している行が光る（取れなければ空）"""
    settings = read_settings(root)
    data = (shared or SHARED).get(settings)
    items = data["items"]
    if not items:
        return []
    pick = lambda xs: sorted(xs, key=lambda i: _has_latin(i["title"]))  # noqa: E731 英字の見出しは後ろへ（sorted は安定）
    gen = [i for i in items if i["url"] in GENERAL_URLS]
    out, used, rows = [], set(), []  # out は (話す文, 光らせる行。無ければ None)

    def say(item: dict) -> None:
        rows.append([item["source"], item["title"][:60]])
        out.append((_voiceable(item["title"]) + "。", len(rows) - 1))

    if gen:
        top = pick(gen[:8])[:general]
        out.append(("主なニュースです。", None))
        for i in top:
            used.add(i["link"])
            say(i)
    terms = [i for i in items if i["hit"] and i["link"] not in used]
    if terms:
        t = terms[0]
        out.append((f"お知らせです。選んでいる用語の{_voiceable(t['hit'][0])}に関する記事が{len(terms)}件あります。", None))
        say(t)
        used.add(t["link"])
    else:
        other = [i for i in items if i["url"] not in GENERAL_URLS and i["link"] not in used]
        if other:
            o = pick(other[:6])[0]
            out.append((f"お知らせです。{_voiceable(o['source'])}の新着です。", None))
            say(o)
    if not out:
        return []
    out.append(("続きは、画面のニュースで見られます。", None))
    import json

    def line(hl: int | None) -> str:
        return "@画面 table " + json.dumps({"title": "ニュース", "columns": ["出どころ", "見出し"], "rows": rows,
                                         "highlight": [] if hl is None else [hl]}, ensure_ascii=False)

    return [(line(hl), s) for s, hl in out]


def export_json(root: Path, data: dict, now: dt.datetime | None = None) -> Path:
    """Cmd の Data/news.json に、最新の記事を置く（ほかのアプリや AI が読める）"""
    import json
    now = now or dt.datetime.now(dt.timezone.utc)
    body = {"updated": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "terms": data["terms"],
            "sources": [{"name": s["name"], "url": s["url"], "general": s["url"] in GENERAL_URLS} for s in data["sources"]],
            "items": [{k: i[k] for k in ("title", "link", "date", "source", "summary", "hit")} for i in data["items"][:60]]}
    p = root / EXPORT
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return p


class News:
    def __init__(self, fetcher=fetch, clock=time.monotonic):
        self.fetcher, self.clock = fetcher, clock
        self.cache: dict[str, tuple[float, list[dict] | str]] = {}
        self.lock = threading.Lock()

    def _one(self, src: dict) -> tuple[list[dict], str]:
        url = src["url"]
        with self.lock:
            c = self.cache.get(url)
        if c and self.clock() - c[0] < CACHE_SEC:
            return (c[1], "") if isinstance(c[1], list) else ([], c[1])
        try:
            items = parse(self.fetcher(url))
            val: list[dict] | str = items
        except (OSError, ValueError, ET.ParseError) as e:
            items, val = [], f"読めませんでした（{str(e)[:60] or type(e).__name__}）"
        with self.lock:
            self.cache[url] = (self.clock(), val)
        return items, "" if isinstance(val, list) else val

    def get(self, settings: dict) -> dict:
        srcs = settings["sources"]
        with ThreadPoolExecutor(max_workers=6) as ex:
            res = list(ex.map(self._one, srcs))
        items, errors = [], {}
        for s, (its, err) in zip(srcs, res):
            if err:
                errors[s["url"]] = err
            for i in its:
                items.append({**i, "source": s["name"], "url": s["url"], "hit": hits(i, settings["terms"])})
        items.sort(key=lambda i: i["date"], reverse=True)
        return {"sources": srcs, "terms": settings["terms"], "presets": PRESETS, "items": items[:300], "errors": errors,
                "empty": not srcs}


SHARED = News()  # 画面と声の Ray で、読んだ結果を分け合う（10分は読み直さない）
