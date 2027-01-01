"""検索の受け皿：検索 API で取りに行き → Gemini 無料枠で要約 → だめなら Claude

Cmd の Notes/音声連携.md「検索の受け皿（2026-11-19）」の方針：
- Gemini 無料枠の検索（google_search）は上限が早く枯れるので、ふだんの検索は検索 API（Tavily）で結果を取る
- 要約は Gemini 無料枠（Flash-Lite）。枠が枯れた・止めてある・失敗したら Claude（WebSearch）へ
  （ローカル 14B は使わない。2026-11-19 本人の判断。Gemini が使えないときは検索 API も呼ばず、枠を減らさない）
- 深い検索（いくつもの情報源を比べる）だけは、これまでどおり Gemini の検索か Claude へ（Gemini の検索枠は温存）
- 外へ出るのは検索の言葉と公開情報だけ。予定や家計などの持ち主のデータは混ぜない
  （ここに来るのは、振り分けで持ち主のデータ・作業の言葉が無いと分かった質問だけ。言葉も公開の検索結果も外に出してよい側）

公式で確かめる（2026-12-07 決定）：ページの本文も取り、公式のページ（役所・学校のドメイン、題に「公式」）を見分けて先に渡す。
上位に公式が無ければ「公式」をつけてもう1回だけ探す。金額・期限・条件は公式の本文にあるときだけ言い切らせる。

検索 API は SEARCHERS で差し替えられる（Exa などを足すときは、同じ形の関数を1つ足す）。
API キーは config.toml の [search] api_key か環境変数 TAVILY_API_KEY。コードにもログにも Cmd にも書かない。
"""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlparse

from . import hours, progress
from .brain import SEARCH_PRESENT, SEARCH_PRESENT_ASK

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"

SUMMARY_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま日本語で読み上げられます。
今は{now}です。
下の「検索結果」だけを元に、持ち主の質問に答えてください。
- 店や場所を聞かれたら、検索結果にある実在の名前を、結果に書いてあるとおりに挙げる。結果に無い名前や情報は作らない
- 検索結果に答えが無ければ「調べた範囲では分かりませんでした」とだけ言う
- 料金・時間・数を答えるときは、結果に書いてある条件（平日と休日、通常と最大、時間帯、日帰りと宿泊、「〜から」の意味など）を落とさず、数字ごとに添える。条件が分からない数字は「条件は不明」と言う
- 料金と営業時間・利用できる時間は混ぜない。別のものとして書く。結果に無い時間は書かない
- 結果どうしで数字が食いちがうときは、1つに決めず、どちらもサイト名つきで挙げる
- 出典のサイト名は言ってよい。URL は書かない
{verify}
- 持ち主の予定やファイルなどのデータが要る、作業が要るときは、答えずに「@クロード」とだけ書く
{rules}

検索結果：
{results}"""

# 検索の言葉から落とすもの（頼みの言い回し）
_ASK_WORDS = re.compile(
    r"(?:を|について|のこと)?(?:ちょっと)?(?:調べて|検索して|ググって|教えて|探して|見つけて)(?:くれる|ください|ほしい|欲しい|みて|もらえる)?"
    r"(?:？|\?|。|か|な|よ)*|(?:って|は)?(?:何|なに)(?:か|が)?(?:ある|あります)?[？?]|ってある[？?]|[？?。]"
)
_NEAR = re.compile(r"(?<![駅町区市村])(?:この辺|このへん|この近く|近所|近く|周辺|周り|まわり)(?:の|に|で)?")
_POINTING = re.compile(r"^(?:その|そこの|あの|この|そこ|それ|あれ)|(?:その|そこの|あの)")


def build_query(text: str, near: str = "", previous: str = "") -> str:
    """検索の言葉を作る。「近く」は場所の名前に置き換え、「その店の」などは前の検索の言葉を足す"""
    from .rewrite import tidy  # 言いよどみを落とす（rewrite は local に読み込まれるので遅れて読む）

    q = tidy(text)
    q = _ASK_WORDS.sub(" ", q)
    if near and _NEAR.search(q):
        q = _NEAR.sub(f"{near} ", q)
    q = re.sub(r"[、,\s]+", " ", q).strip()
    if previous and (_POINTING.search(q) or len(q) <= 6):
        q = f"{previous} {_POINTING.sub('', q).strip()}".strip()
    return q or text.strip()


# ---------------------------------------------------------------- 検索 API（差し替えられる部分）

class SearchError(Exception):
    def __init__(self, message: str, exhausted: bool = False, bad_key: bool = False):
        super().__init__(message)
        self.exhausted = exhausted  # 無料枠を使い切った（この月はもう使わない）
        self.bad_key = bad_key      # 鍵が使えない（401・403）。作り直してもらうまで使わない


def tavily_search(query: str, c: dict, key: str, urlopen=urllib.request.urlopen) -> list[dict]:
    """Tavily の基本検索（1クレジット）。結果は [{"title", "url", "content", "site"}]"""
    body = {"query": query, "search_depth": c.get("depth", "basic"), "max_results": c["max_results"],
            "include_answer": False, "topic": "news" if re.search(r"ニュース|速報", query) else "general"}
    if c.get("verify", True):
        body["include_raw_content"] = "text"  # ページの本文（公式のページで確かめるため）
    if c.get("country"):
        body["country"] = c["country"]

    def post(b: dict):
        req = urllib.request.Request("https://api.tavily.com/search", json.dumps(b).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {key}"})
        with urlopen(req, timeout=c["timeout"]) as r:
            return json.loads(r.read())

    try:
        try:
            data = post(body)
        except urllib.error.HTTPError as e:
            if e.code == 400 and "country" in body:  # 国の指定が受け付けられないときは、外してもう一度
                body.pop("country")
                data = post(body)
            else:
                raise
    except urllib.error.HTTPError as e:
        # 429 は混み合い、432・433 は枠の上限、401・403 は鍵が使えない（Tavily の決まり）
        if e.code in (401, 403):
            raise SearchError(f"Tavily の鍵が使えません（{e.code}）。https://tavily.com で鍵を作り直して、"
                              "config.toml の [search] api_key に貼り、Ray を起動し直してください", bad_key=True) from e
        raise SearchError(f"Tavily がエラーを返しました（{e.code}）", exhausted=e.code in (432, 433)) from e
    except (OSError, ValueError) as e:
        raise SearchError(f"Tavily につながりません：{e}") from e
    out = []
    for r in data.get("results", []):
        if r.get("url") and (r.get("content") or r.get("title")):
            title = (r.get("title") or "").strip()
            out.append({"title": title, "url": r["url"], "content": (r.get("content") or "").strip(),
                        "site": urlparse(r["url"]).netloc, "raw": (r.get("raw_content") or "")[:20000],
                        "published": str(r.get("published_date") or ""), "official": is_official(r["url"], title)})
    return out


SEARCHERS: dict[str, Callable[..., list[dict]]] = {"tavily": tavily_search}
KEY_ENV = {"tavily": "TAVILY_API_KEY"}


# 公式の確かめ（2026-12-07 決定：検索は正確さを優先し、公式のページで確かめてから答える）
VERIFY_RULES = """- 一次情報（公式サイト・運営元・メーカー・役所・学校など、その事の持ち主のページ）に書いてあることを正とする。まとめ・口コミ・個人のページ・ニュースは、一次情報を補うときだけ使う
- 金額・期限・日付・営業時間・条件・数量など、間違えると行動が変わることは、【公式】のページの本文に書いてあるときだけ言い切る。【公式】に無ければ「公式のページでは確かめられませんでした」と添えて、どこのページの話かを言う
{say}
- ページどうしで食い違うときは、【公式】と、日付の新しいほうを正とし、食い違っていることも短く言う
- ページの日付（掲載日・更新日）が分かるときは見る。古いページ（1年より前）の情報は、そう言う"""

SAY_OFFICIAL = "- 【公式】のページで確かめたことには「公式サイトによると」のように、確かめたことが分かる言い方をする。【公式ではない】ページだけに書いてあることには、この言い方をしない"
SAY_NOT_OFFICIAL = "- 今回の検索結果に【公式】のページは無い。「公式サイトによると」「公式の発表では」とは言わない。出どころを言うときは「〇〇（サイトの名前）の記事によると」「調べたページによると」と言う"

# 公式のページが無いのに、公式で確かめたと言うところ（2027-01-01：note の記事などだけで「公式サイトによると」と話した）。
# 「公式のページでは確かめられませんでした」「詳しくは公式サイトで確認してください」は正しいので、さわらない
_OFFICIAL_NAME = r"(?:[^\s、。，．,.はがをにで「」『』（）()\"\\{}\[\]:]{1,20}の)?公式(?:の)?(?:ウェブサイト|webサイト|ホームページ|サイト|ページ|hp|アプリ|ブログ|情報|発表|資料|案内)?(?:の(?:情報|発表|案内|ページ|記載|説明))?"
_CLAIM_RE = re.compile(
    _OFFICIAL_NAME + r"(?P<by>に(?:よると|よれば|よりますと)|を(?:見る|確認する|確認した|調べた)(?:と|ところ)|で(?:確認した|確かめた|調べた)ところ)"
    r"|" + _OFFICIAL_NAME + r"(?P<at>に(?:は|も)?|で(?:は|も)?)(?=[^。\n]*(?:書いて|書かれて|載って|記載|掲載|発表|公表|案内され|紹介され|とのこと|となって|になって|とされて|です|ます))(?![^。\n]*(?:ません|ない|なかっ|ください|確認(?:し|を)|確かめ))", re.I)


def unclaim(text: str) -> str:
    """公式のページが無いときの答えから、「公式サイトによると」を「調べたページによると」に直す"""
    return _CLAIM_RE.sub(lambda m: "調べたページ" + (m["by"] or m["at"]), text)


# 公式とみなすドメイン（役所・学校など）と、公式ではないとみなすサイト（まとめ・口コミ・個人・SNS）
OFFICIAL_TLDS = (".go.jp", ".lg.jp", ".ac.jp", ".ed.jp", ".gov", ".edu", ".mil", ".int")
THIRD_PARTY = ("tabelog.com", "retty.me", "hotpepper.jp", "gnavi.co.jp", "jalan.net", "tripadvisor", "rakuten.co.jp",
               "amazon.", "kakaku.com", "note.com", "ameblo.jp", "hatenablog", "hatena.ne.jp", "fc2.com", "livedoor",
               "wikipedia.org", "yahoo.co.jp", "chiebukuro", "goo.ne.jp", "excite.co.jp", "matome", "x.com",
               "twitter.com", "instagram.com", "facebook.com", "youtube.com", "tiktok.com", "reddit.com", "quora.com",
               "nikkei.com", "asahi.com", "yomiuri.co.jp", "mainichi.jp", "nhk.or.jp", "itmedia.co.jp", "impress.co.jp",
               "prtimes.jp", "mynavi.jp", "allabout.co.jp", "4travel.jp", "walkerplus.com", "iko-yo.net", "navitime")


def is_official(url: str, title: str = "") -> bool:
    """公式のページらしいか（役所・学校のドメイン、または題に「公式」。まとめ・口コミ・SNS・ニュースは除く）"""
    host = urlparse(url).netloc.lower()
    if any(t in host for t in THIRD_PARTY):
        return False
    return host.endswith(OFFICIAL_TLDS) or bool(re.search(r"公式|オフィシャル|official", title, re.I))


def excerpt(raw: str, query: str, chars: int) -> str:
    """ページの本文から、質問の言葉と数字（金額・日付・時刻）がある行を、元の順で抜き出す"""
    words = [w for w in re.split(r"\s+", query) if len(w) >= 2]
    lines = [ln.strip() for ln in re.split(r"[\n。]", raw or "") if 4 <= len(ln.strip()) <= 400]
    scored = []
    for i, ln in enumerate(lines):
        score = sum(2 for w in words if w.lower() in ln.lower()) + (1 if re.search(r"\d", ln) else 0)
        if score:
            scored.append((score, i))
    keep, n = set(), 0
    for score, i in sorted(scored, key=lambda x: (-x[0], x[1])):
        if n + len(lines[i]) > chars:
            break
        keep.add(i)
        n += len(lines[i]) + 1
    return "。".join(lines[i] for i in sorted(keep))


def results_text(results: list[dict], n: int, chars: int = 500, raw_chars: int = 1200, query: str = "") -> str:
    out = []
    for i, r in enumerate(results[:n], 1):
        tag = "【公式】" if r.get("official") else "【公式ではない】"
        date = f"・日付 {r['published'][:10]}" if r.get("published") else ""
        body = r["content"][:chars]
        more = excerpt(r.get("raw", ""), query, raw_chars) if raw_chars else ""
        out.append(f"[{i}] {tag}{r['title']}（{r['site']}{date}）\n{body}" + (f"\n本文から：{more}" if more else ""))
    return "\n".join(out)


def _now_text(now: datetime) -> str:
    n = now.astimezone(JST)
    return f"{n.year}年{n.month}月{n.day}日（{WEEKDAYS[n.weekday()]}）{n.hour}時{n.minute}分"


@dataclass
class Found:
    answer: str | None = None
    by: str = ""                      # gemini（要約した頭脳）
    to_claude: bool = False           # 要約できなかった・「@クロード」と返した：Gemini の検索も飛ばして Claude へ
    log: dict = field(default_factory=dict)


class SearchBrain:
    """検索 API → 要約（Gemini 無料枠。止まっていれば backup＝無料枠の多段の Cloudflare など）。答えられなければ answer=None（次の段に回す）"""

    def __init__(self, cfg: dict, gemini, urlopen=urllib.request.urlopen, env: dict | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(JST), backup=None):
        self.cfg = cfg
        self.c = cfg["search"]
        self.gemini = gemini
        self.backup = backup  # FreeTierBrain（2026-12-21）
        self.bad_key = False
        self.urlopen = urlopen
        self.now = now
        env = os.environ if env is None else env
        provider = self.c.get("provider", "tavily")
        self.search_fn = SEARCHERS.get(provider)
        self.key = self.c.get("api_key") or env.get(KEY_ENV.get(provider, ""), "")
        self.exhausted_month = None
        self.count_month, self.count = None, 0
        self.previous = ""  # 直前の検索の言葉（「その店の営業時間」などに足す）
        self.cut = threading.Event()

    def available(self) -> bool:
        if not (self.c["enabled"] and self.search_fn and self.key):
            return False
        month = self.now().strftime("%Y-%m")
        if month != self.count_month:
            self.count_month, self.count = month, 0
        return not self.bad_key and self.exhausted_month != month and self.count < self.c["monthly_limit"]

    def near(self) -> str:
        return self.c.get("near") or self.cfg.get("weather", {}).get("place", "")

    def ask(self, text: str, history: list[tuple[str, str]], on_text: Callable[[str], None]) -> Found:
        self.cut.clear()
        log: dict = {"route": "", "provider": self.c.get("provider", "tavily")}
        if self.available():
            progress.step("ウェブで調べています")
        if not self.available():
            log["error"] = "search_unavailable"  # 鍵がない・止めてある・枠を使い切った
            return Found(log=log)
        gemini_ok = self.gemini.available()
        if not gemini_ok and not self._backup_tiers():
            # 要約できる頭脳が無いので、検索 API の枠も使わずに Claude へ
            log.update(route="claude", error="gemini_unavailable")
            return Found(log=log, to_claude=True)
        query = build_query(text, self.near(), self.previous)
        log["query"] = query
        self.count += 1
        # 開いている時間が答えの中心になる店探し：今の時刻からみて答える（2026-12-26。hours.py）
        now = self.now().astimezone(JST)
        shop_open = self.c.get("hours", True) and hours.asks_open(text)
        shop = self.c.get("hours", True) and not shop_open and hours.finds_shop(text)
        view = hours.when(text, now)
        try:
            if shop_open:
                results = self._shop_results(query, log)
            else:
                results = self.search_fn(query, self.c, self.key, urlopen=self.urlopen)
        except SearchError as e:
            print(e)
            if e.exhausted:
                self.exhausted_month = self.now().strftime("%Y-%m")
            self.bad_key = self.bad_key or e.bad_key
            log["error"] = str(e)
            return Found(log=log)
        except Exception as e:  # 検索の失敗で会話は止めない
            log["error"] = f"error: {type(e).__name__}"
            return Found(log=log)
        if results and not shop_open and self.c.get("verify", True) and not any(r.get("official") for r in results[: self.c["summary_results"]]):
            results = self._official(query, results, log)
        log["results"] = [{"title": r["title"], "url": r["url"], "official": bool(r.get("official"))}
                          for r in results[: 12 if shop_open else self.c["summary_results"]]]
        if not results:
            log["error"] = "no_results"
            return Found(log=log)
        self.previous = query
        from .local import for_chat
        official = any(r["official"] for r in log["results"])
        verify = VERIFY_RULES.format(say=SAY_OFFICIAL if official else SAY_NOT_OFFICIAL) if self.c.get("verify", True) else ""
        if shop_open:
            verify, body = hours.rules(view), hours.results_text(results, view, place=hours.place_of(query))
        else:
            body = results_text(results, self.c["summary_results"],
                                raw_chars=self.c.get("raw_chars", 1200) if verify else 0, query=query)
            if shop and hours.has_hours(body):
                verify, body = f"{verify}\n{hours.light_rule(view)}".strip(), hours.annotate(body, view)
        system = for_chat(SUMMARY_PROMPT.format(now=_now_text(now), rules=self._rules(), verify=verify, results=body))
        out, held = on_text, []
        if shop_open:
            on_text = held.append  # 「分かりませんでした」なら話さずに Claude へ回すので、答えがそろってから話す
        if not official:  # 指示しても言うことがあるので、話す前にも直す
            on_text = lambda piece, say=on_text: say(unclaim(piece))  # noqa: E731
        sources = [{"title": r["title"] or r["site"], "url": r["url"], "site": r["site"], "official": bool(r.get("official"))}
                   for r in results[: self.cfg["gemini"].get("max_sources", 5)]]
        # 要約：Gemini 無料枠。だめなら Claude
        if self.cut.is_set():
            return Found(log=log)
        # 「近く」は検索では場所の名前に置き換えたので、要約にも伝える。伝えないと「位置情報が分からない」と断った（2026-12-21）
        asked = f"{text}\n（「近く」は{self.near()}のあたり。検索もそこで調べた）" if self.near() and _NEAR.search(text) else text
        # 開いている店探しは、答えがそろうまで話さず調べ直しも決めるので、これまでどおり短く。予備の Cloudflare（Llama）は JSON を崩すので画面なし
        shown = system if shop_open else self._present(system, text)
        ask = asked + SEARCH_PRESENT_ASK if SEARCH_PRESENT in shown else asked
        answer = self.gemini.summarize(shown, history, ask, on_text) if gemini_ok else None
        if answer and not (shop_open and hours.UNKNOWN_RE.match(answer)):
            return self._found(answer, "gemini", log, sources, out, held)
        if answer:
            print("（検索結果から開いている店が分からなかったので、Claude に調べ直してもらいます）")
            log.update(route="claude", error="no_hours")
            return Found(log=log, to_claude=True)
        held.clear()
        handoff = gemini_ok and getattr(self.gemini, "last", "") == "handoff"
        tiers = self._backup_tiers()
        if not handoff and tiers and not self.cut.is_set():
            # Gemini が止まっている・失敗した：検索結果は公開の情報なので、学習しない無料枠（Cloudflare）にまとめさせる
            answer = self.backup.summarize(system, history, asked, on_text, only=tiers, cut=self.cut)
            if answer and not (shop_open and hours.UNKNOWN_RE.match(answer)):
                return self._found(answer, self.backup.last_by or tiers[0], log, sources, out, held)
        log.update(route="claude", error="handoff" if handoff else "summary_failed")
        return Found(log=log, to_claude=True)

    def _shop_results(self, query: str, log: dict) -> list[dict]:
        """開いている店探し：聞かれたままの言葉と、営業時間のページを狙う言葉で同時に探す（2クレジット。「公式」の探し直しはしない）"""
        c = {**self.c, "max_results": max(10, self.c["max_results"])}
        asks = hours.queries(query)
        if not self.available():
            asks = asks[:1]
        self.count += len(asks) - 1
        log["queries"] = asks

        def one(q: str):
            try:
                return self.search_fn(q, c, self.key, urlopen=self.urlopen)
            except Exception as e:  # noqa: BLE001 片方がだめでも、もう片方で答える
                return e
        with ThreadPoolExecutor(len(asks)) as ex:
            got = list(ex.map(one, asks))
        if all(isinstance(g, Exception) for g in got):
            raise got[0]
        rows: dict[str, dict] = {}
        for g in got:
            for r in g if isinstance(g, list) else []:
                rows.setdefault(r["url"], r)
        return sorted(rows.values(), key=lambda r: not (hours.has_hours(r.get("raw", "")) or hours.has_hours(r["content"])))

    def _backup_tiers(self) -> list[str]:
        """要約の予備に使える段の名前（config の search.backup_tiers のうち、今使えるもの）"""
        if self.backup is None:
            return []
        want = self.c.get("backup_tiers", ["cloudflare"])
        try:
            ready = {t["name"] for t in self.backup.available()}
        except Exception:  # noqa: BLE001
            return []
        return [n for n in want if n in ready]

    def _official(self, query: str, results: list[dict], log: dict) -> list[dict]:
        """はじめの結果に公式のページが無い：「公式」をつけて、もう1回だけ探す（1クレジット）。公式を前に並べる"""
        if not self.available():
            return results
        self.count += 1
        try:
            more = self.search_fn(f"{query} 公式", self.c, self.key, urlopen=self.urlopen)
        except SearchError as e:
            self.bad_key = self.bad_key or e.bad_key
            if e.exhausted:
                self.exhausted_month = self.now().strftime("%Y-%m")
            return results
        except Exception:  # noqa: BLE001 確かめの検索の失敗で、答えは止めない
            return results
        seen = {r["url"] for r in results}
        found = [r for r in more if r.get("official") and r["url"] not in seen]
        log["official_search"] = len(found)
        return found[:2] + results  # 公式を前に（要約に渡す上位に入るように）

    def _rules(self) -> str:
        from .local import speak_rules
        return speak_rules()

    def _present(self, system: str, text: str) -> str:
        """まとめの指示に、画面の決まり（「手短に」なら短く）を足す"""
        from .brain import BRIEF_RULES
        from .local import brief_ask, chatting
        if brief_ask(text):
            return system + BRIEF_RULES
        if chatting() or not self.cfg.get("ui", {}).get("enabled", True):
            return system
        return system.replace("全部で3文まで。", "全部で8文まで。") + SEARCH_PRESENT

    def _found(self, answer, by, log, sources, on_text, held=()) -> Found:
        if held:  # 店探し：そろうまで待っていた答え
            answer = hours.clean(answer)
            for piece in held:
                on_text(hours.clean(piece))
        if not any(s["official"] for s in log["results"]):
            answer = unclaim(answer)
        on_text(_panel(sources))  # 調べたページの一覧を画面に出す（読み上げはしない）
        log.update(route=f"{log['provider']}+{by}", answer=answer)
        return Found(answer=answer, by=by, log=log)

    def cancel(self) -> None:
        self.cut.set()


def _panel(sources: list[dict]) -> str:
    return f"@画面 sources {json.dumps({'items': sources}, ensure_ascii=False)}"
