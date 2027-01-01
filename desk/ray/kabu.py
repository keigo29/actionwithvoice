"""株の予測のプレゼン：「株価予測を見せて」「トヨタの株価予測を教えて」に、Ray が計算して場面を組む（AI は使わない）

- 株価は、株の予測帳（keigo29/kabuka）が平日に取り込んで公開しているものを読むだけ。聞かれた文や持ち主のデータは送らない
- 計算は MD Workstation の「資産運用」（DataStore の app/invest.js）と同じ式。変えるときは両方直す（tests/invest_golden.json も同じもの）
- 株の予測帳の式から変えたところ（2027-01-01）：点数が満点の半分に届かなければ「様子見」にし、正解率は予測を出した日だけで数える。
  長く持つ場合は数字のないルールを満点に入れず、指数など会社の数字がない銘柄は流れの向きだけを出す
- 知らない銘柄・ほかの頼みがまざった文は受けない（いつもの振り分けへ）
"""

from __future__ import annotations

import json
import math
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from itertools import product

from .route import BRIEF_ASK_RE, brief_ask, panel_line

BASE = "https://raw.githubusercontent.com/keigo29/kabuka/main/site/data/"
CACHE_SEC = 1800
TIMEOUT = 6
MAX_BYTES = 2_000_000
FIRST, MIN_DAYS = 60, 200
ENOUGH = 30  # 正解率を比べてよい、予測を出した日の数


# ------------------------------------------------------------ 計算（app/invest.js と同じ）

def _sma(c: list, k: int) -> list:
    out, s = [None] * len(c), 0.0
    for i, v in enumerate(c):
        s += v
        if i >= k:
            s -= c[i - k]
        if i >= k - 1:
            out[i] = s / k
    return out


def _ema(a: list, k: int) -> list:
    out, al, e = [None] * len(a), 2 / (k + 1), None
    for i, v in enumerate(a):
        if v is not None:
            e = v if e is None else al * v + (1 - al) * e
            out[i] = e
    return out


def _cmp(a: float, b: float) -> int:
    return (a > b) - (a < b)


RULES = ("終値と20日平均", "20日平均と60日平均", "MACD とシグナル", "RSI（14日）", "ボリンジャーバンド")
LONG_RULES = (("ROE の水準", 2), ("ROE の推移", 1), ("PER", 1), ("PBR", 1), ("配当利回り", 1), ("自己資本比率", 1), ("200日平均", 1))
# 重み（0〜2）の組み合わせ。並びは invest.js と同じ（左の桁から増える。同点のとき、先のものを選ぶため）
COMBOS = [w[::-1] for w in product(range(3), repeat=5)][1:]


class Stock:
    def __init__(self, d: dict):
        self.code, self.name, self.unit = str(d["code"]), str(d.get("name") or d["code"]), str(d.get("unit") or "円")
        self.dates, self.close, self.fund = d["dates"], d["close"], d.get("fund") or {}
        c, n = self.close, len(self.close)
        self.ma20, self.ma200 = _sma(c, 20), _sma(c, 200)
        ma60, e12, e26 = _sma(c, 60), _ema(c, 12), _ema(c, 26)
        macd = [e12[i] - e26[i] if i >= 25 else None for i in range(n)]
        sig = _ema(macd, 9)
        self.signs: list = [None] * n
        self.rsi = 50.0
        for t in range(FIRST, n):
            gain = loss = 0.0
            for i in range(t - 13, t + 1):
                d1 = c[i] - c[i - 1]
                if d1 > 0:
                    gain += d1
                else:
                    loss -= d1
            self.rsi = rsi = 50.0 if gain + loss == 0 else 100 * gain / (gain + loss)
            m = self.ma20[t]
            sd = math.sqrt(sum((x - m) ** 2 for x in c[t - 19:t + 1]) / 20)
            self.signs[t] = (_cmp(c[t], m), _cmp(m, ma60[t]), _cmp(macd[t], sig[t]), 1 if rsi < 30 else -1 if rsi > 70 else 0,
                             1 if c[t] < m - 2 * sd else -1 if c[t] > m + 2 * sd else 0)
        rs = [math.log(c[i] / c[i - 1]) for i in range(n - 20, n)]
        mean = sum(rs) / 20
        self.vol = math.sqrt(sum((x - mean) ** 2 for x in rs) / 19)

    @property
    def change(self) -> float:
        return self.close[-1] / self.close[-2] - 1

    def _weights(self, h: int, end: int) -> tuple:
        """end より前に答え（h 日後の終値）が出ている日だけで、いちばん当たった重みを選ぶ"""
        tally: dict[tuple, int] = {}
        for t in range(FIRST, end - h):
            tally[self.signs[t]] = tally.get(self.signs[t], 0) + (1 if self.close[t + h] > self.close[t] else -1)
        return max(COMBOS, key=lambda w: (sum(_cmp(_dot(w, s), 0) * n for s, n in tally.items()), -sum(w)))

    def predict(self, h: int) -> dict:
        c, n = self.close, len(self.close)
        w, s = self._weights(h, n), self.signs[-1]
        score, sd = _dot(w, s), self.vol * math.sqrt(h)
        return {"score": score, "max": sum(w), "w": list(w), "sig": list(s), "dir": (d := _call(score, sum(w))),
                "judge": ("様子見", "上がりそう", "下がりそう")[d],
                "range": (c[-1] * math.exp(-sd), c[-1] * math.exp(sd)), "test": self._backtest(h)}

    def _backtest(self, h: int) -> dict:
        """前の7割で重みを決めて、まだ見ていない後ろの3割で試す"""
        c, n = self.close, len(self.close)
        start = FIRST + math.floor((n - 1 - h - FIRST) * 0.7)
        w = self._weights(h, start)
        hit = taken = up = total = 0
        for t in range(start, n - h):
            y, d = c[t + h] > c[t], _call(_dot(w, self.signs[t]), sum(w))
            total += 1
            if d:
                taken, up, hit = taken + 1, up + y, hit + ((d > 0) == y)
        return {"w": list(w), "total": total, "taken": taken, "enough": taken >= ENOUGH,
                "acc": hit / taken if taken else None, "base": up / taken if taken else None}  # base：同じ日に、いつも「上がる」と答えた場合

    def long_term(self) -> dict:
        f = self.fund
        roe, per, pbr, div, eq = (f.get(k) for k in ("roe", "per", "pbr", "divYield", "eqRatio"))
        hist = [x["roe"] for x in f.get("roeHist") or [] if x.get("roe") is not None]
        diff = hist[-1] - sum(hist[:-1]) / (len(hist) - 1) if len(hist) > 1 else 0
        bank = "financial" in str(f.get("sector") or "").lower()
        sig = [0 if roe is None else 1 if roe >= 0.10 else -1 if roe < 0.05 else 0,
               1 if diff >= 0.02 else -1 if diff <= -0.02 else 0,
               0 if per is None else -1 if per <= 0 else 1 if per <= 15 else -1 if per > 30 else 0,
               0 if pbr is None else 1 if pbr < 1 else -1 if pbr > 5 else 0,
               1 if div is not None and div >= 0.03 else 0,
               0 if eq is None or bank else 1 if eq >= 0.4 else -1 if eq < 0.2 else 0,
               _cmp(self.close[-1], self.ma200[-1])]
        # 使える数字のあるルールだけを満点に入れる（金融の会社の自己資本比率も入れない）
        ok = [roe is not None, len(hist) > 1, per is not None, pbr is not None, div is not None, eq is not None and not bank, True]
        score = sum(w * s for (_, w), s, k in zip(LONG_RULES, sig, ok) if k)
        most, full = sum(w for (_, w), k in zip(LONG_RULES, ok) if k), sum(w for _, w in LONG_RULES)
        out = {"score": score, "max": most, "sig": sig, "ok": ok, "trend": sum(ok) == 1}
        if out["trend"]:  # 指数など：200日平均だけ。候補・見送りは決めない
            return {**out, "dir": score, "judge": ("様子見", "流れは上向き", "流れは下向き")[score]}
        ratio = score / most if most * 2 >= full else 0  # 数字が半分もそろわなければ、決めつけない
        d = 1 if ratio >= 0.3 else -1 if ratio <= -0.3 else 0
        return {**out, "dir": d, "judge": ("様子見", "長く持つ候補", "見送り")[d]}


def _call(score: int, most: int) -> int:
    """予測の向き。満点の半分に届かなければ 0（様子見）"""
    return _cmp(score, 0) if abs(score) * 2 >= most else 0


def _dot(w: tuple, s: tuple) -> int:
    return w[0] * s[0] + w[1] * s[1] + w[2] * s[2] + w[3] * s[3] + w[4] * s[4]


# ------------------------------------------------------------ 読み込み

_cache: dict[str, tuple[float, object]] = {}
_lock = threading.Lock()


def _get(name: str):
    req = urllib.request.Request(BASE + urllib.parse.quote(name), headers={"User-Agent": "Ray-kabu/1.0"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return json.loads(r.read(MAX_BYTES).decode("utf-8"))


def _valid(d) -> bool:
    return (isinstance(d, dict) and isinstance(d.get("close"), list) and isinstance(d.get("dates"), list) and len(d["close"]) == len(d["dates"]) >= MIN_DAYS
            and all(isinstance(v, (int, float)) and v > 0 for v in d["close"]))


def _cached(name: str, make):
    with _lock:
        got = _cache.get(name)
    if got and time.time() - got[0] < CACHE_SEC:
        return got[1]
    try:
        v = make(_get(name))
    except Exception:  # noqa: BLE001 読めなければ、前に読んだもの（最後の日付は画面に出る）
        if got:
            return got[1]
        raise
    with _lock:
        _cache[name] = (time.time(), v)
    return v


def listing() -> list[dict]:
    return _cached("index.json", lambda d: [s for s in d["stocks"] if s.get("file") and s.get("name")])


def _stock(row: dict) -> Stock | None:
    try:
        return _cached(row["file"], lambda d: Stock(d) if _valid(d) else None)
    except Exception as e:  # noqa: BLE001 1銘柄が読めなくても、ほかは出す
        print(f"（株価を読めませんでした：{row['file']}：{type(e).__name__}）")
        return None


def load(rows: list[dict]) -> list[Stock]:
    with ThreadPoolExecutor(8) as ex:
        return [s for s in ex.map(_stock, rows) if s]


# ------------------------------------------------------------ 聞かれ方

# 受け方（2027-01-01 に作りかえ）：知らない言葉があっても、株の話で、聞いている形なら受ける。
# 受けないのは、(1) 別の用事（保存・送る・作る・やり方・ニュースなど）(2) 計算できない時期 (3) 予測帳に無い名前が株についているとき だけ
_TOPIC_RE = re.compile(r"(?<!切り)株(?!式会社|分け|主|券)|銘柄|資産運用|日経|s&p500|sp500")
_PREDICT_RE = re.compile(r"予測|予想|見通し|上が|下が|どう|どっち|分析|判定|プレゼン|資産運用|長期|長く|長い目|候補|(?:買い|売り)時|買うべき|調子")
_ASK_RE = re.compile(_PREDICT_RE.pattern + r"|様子|状況|動き|推移|いくら|一覧|結果|グラフ|チャート|画面|見せて|みせて|見て|見たい|チェック|比べ|教えて|おしえて|聞かせて|話して|出して|まとめて|知りたい|株ある|株価(?:は|って|を)?$")
_LONG_RE = re.compile(r"長期|長く(?:持|もつ)|長い目|(?:1|一)年以上")
_WEEK_RE = re.compile(r"(?:5|五)(?:営業)?日(?:先|後)|(?:1|一)週間(?:後|先)?|来週")
_OTHER_RE = re.compile(
    # 何かをしてほしい（書く・送る・作る・売り買い・知らせる・開く）
    r"保存|記録し|書い|書き|書く|メモ|ノート|スプレッドシート|登録して|追加し|足して|消して|削除|送って|流して|メール|slack|作って|作る|作り|作成|開発|直して|プログラム|コード|コマンド|アプリ|pdf|サイト|開いて"
    r"|(?:買|売)(?:って|っと|い(?:方|ま|たい)|う(?:の|に))|注文|知らせ|通知|アラート|朝(?:に)?(?:話|教|言)|毎(?:日|朝|晩|週)|(?:たら|れば)(?:教|知|言|話)"
    # わけ・やり方・言葉の意味・ほかの調べもの
    r"|理由|なぜ|なんで|どうして|やり方|方法|始め(?:方|たい|れば|る)|相談|傾向|会社|仕組み|勉強|意味|とは|って何|って なに|ってなに|どうやって|どうしよう|どうすれ|どうしたら|違い|精度|ニュース|記事|新聞|の本|動画"
    r"|税金|nisa|口座|手数料|優待|総会|持株|損し|儲け")
# 頼みの最後の動きが、見せる・話す・予想する のどれでもなければ、別の用事（「〜を閉じて」「〜に入れて」「〜をやめて」）
_LAST_RE = re.compile(r"(.+?)(?:て|で|といて)(?:おいて|ほしい|欲しい|くれ\w*|もら\w*|ください|ちょうだい|いただ\w*|みて\w*|いい|いる|る|よ|ね|な|か|の|から|けど)*$")
_SHOW_END_RE = re.compile(r"(?:見せ|みせ|見|始め|開始し|チェックし|比べ|教え|おしえ|聞かせ|話し|喋っ|しゃべっ|出し|まとめ|説明し|解説し|まし|計算し|表示し|映し|頼ん|やっ|予想|予測|分析|判定|プレゼン|プレゼンテーション|資産運用|株価|株|って|[^一-龥ァ-ヴーa-z]し|[想測析定ンを]し|っ)$")
_PAST_RE = re.compile(r"(?:った|でした)(?:の|か|かな|ね|よ|っけ)*$")
# この計算では出せない時期（出せるのは、次の営業日・5営業日先・1年以上持つ場合）
_WHEN_RE = re.compile(r"\d{4}年|年末|年始|来年|去年|昨年|昨日|先週|先月|来月|今年|半年|(?:\d+|[二三四五六七八九十]+)(?:か月|ヶ月|カ月|ケ月|箇月|年(?!以上))|昔|頃|ころ|過去最高")
_CMD_RE = re.compile(r"cmd|シーエムディー")  # Cmd に株価は無いので、Cmd と言われたら、そのことを話す
# 株のすぐ前に来ても、銘柄の名前ではない言葉
_PLAIN_RE = re.compile(
    r"予測帳|cmd|シーエムディー|mdworkstation|datastore|データストア|データ|記録|計算式?|過去|今日|明日|明後日|本日|翌日|今朝|今週|来週|今後|今回|次回|次|最近|最新|現在|今|(?:営業)?日(?:先|後)|営業日|\d+|一週間|週間|週明け|[月火水木金土日]曜日?|(?:もう)?(?:一|1)(?:度|回)|再度|ai"
    r"|全部|全体|全|登録|個別|主要|日本|国内|米国|アメリカ|海外|自分|俺|私|僕|相場|市場|調子|様子|状況|動き|推移|一覧|結果|画面|点数|候補|長期|短期|株価|株式|予測|予想|見通し|分析|判定|計算|プレゼン(?:テーション)?|グラフ|チャート|レイ|ray|オペレーター|開始|買い時|売り時|時")
_PLAIN_KANA_RE = re.compile(r"(?:おすすめ|みんな|これから|このあと|うち|わたし|ぼく|おれ|いま|あした|あす|きょう|さっき|ところ|ほう|この|その|あの|いつも|つぎ|ぜんぶ|すべて)$")
_TAIL_RE = re.compile(r"自動車|グループ|ホールディングス|フィナンシャル|株式会社")
# 声で言うときの別の呼び方（予測帳の名前 → 呼び方）
_ALIAS = {"日経平均": ("日経",), "アルファベット": ("グーグル", "google"), "アップル": ("apple",), "マイクロソフト": ("microsoft",), "エヌビディア": ("nvidia",), "s&p500": ("s&p", "エスアンドピー")}


def _norm(s: str) -> str:
    return re.sub(r"[。？！?!、,.\s]+", "", unicodedata.normalize("NFKC", s).lower()).replace("s&p500", "sp500").replace("ufj銀行", "ufj")


def _names(row: dict) -> set[str]:
    name = _norm(row["name"])
    code = _norm(str(row.get("code") or "").replace("^", ""))
    alias = {_norm(x) for k, v in _ALIAS.items() if _norm(k) == name for x in v}
    return {x for x in (name, _TAIL_RE.sub("", name), code, re.sub(r"t$", "", code) if code[:1].isdigit() else "", *alias) if x}


def _stranger(t: str) -> bool:
    """予測帳に無い名前が株についているか（知っている銘柄は、先に取ってある）。
    漢字・カタカナ・英数字の続きが「◯◯の株」「◯◯は上がる」「◯◯と△△の株」の◯◯の位置にあれば、名前と見る"""
    t = re.sub(f"(?:{_PLAIN_RE.pattern})+(?:で|に)?", "|", re.sub(r"株価|株式|銘柄|株|資産運用|上が|下が|どう|どっち|いくら|(?:予測|予想|見通し)", lambda m: "|" + ("#" if m[0][0] in "株銘" else "") + "|", t))
    t = re.sub(r"\|(?:の|は|って|が|も)?(?=\|)", "|", t)
    if re.search(r"[一-龥々ァ-ヴーa-z&]{2,}(?:の|は|って|が|も|と|や|とか)?(?:\||<)|[一-龥々ァ-ヴーa-z&]{2,}(?:の|は|で|について)?$", t):
        return True
    # 「◯◯で株は…」（きっかけの話）、「株の◯◯」（予想・動き ではないこと）、「株で…」「株をやる」も別の話
    if re.search(r"[^>](?:たら|れば)\|+#", t):  # 「◯◯が起きたら株は…」（もしもの話）
        return True
    if re.search(r"(?<!急い)(?<!つい)(?<=[^|<>])で\|+#|#\|*(?:で(?!き)|をや)|#\|*の(?!話|感じ|方|件|こと)[一-龥々ァ-ヴーa-z]", t):
        return True
    m = re.search(r"([ぁ-んーゝゞ]{3,})の\|+#", t)
    return bool(m) and not _PLAIN_KANA_RE.search(m[1])


def wants(text: str) -> bool:
    """株の予想・株価を聞いているか（ここでは外へ取りに行かない）。別の用事・計算できない時期は受けない"""
    t = _norm(text)
    return len(t) <= 60 and bool(_TOPIC_RE.search(t) and _ASK_RE.search(t)) and not _OTHER_RE.search(t) and not _WHEN_RE.search(t) \
        and not _PAST_RE.search(t) and ((m := _LAST_RE.match(t)) is None or bool(_SHOW_END_RE.search(m[1])))


def pick(text: str, rows: list[dict]) -> list[dict] | None:
    """聞かれた銘柄。名前が無ければ全部。予測帳に無い名前が混ざっていたら None"""
    t, got = _norm(text), []
    for n, i in sorted(((n, i) for i, r in enumerate(rows) for n in _names(r) if len(n) >= 2), key=lambda x: -len(x[0])):
        if n in t:  # 長い名前から先に見つける
            got.append((t.index(n), i))
            t = t.replace(n, "<" + "_" * (len(n) - 1))  # 位置がずれないように、同じ長さで置きかえる
    if _stranger(re.sub(r"<_*(?:自動車|グループ|銀行)?", "<>", t)):
        return None
    return [rows[i] for i in dict.fromkeys(i for _, i in sorted(got))] or rows


# ------------------------------------------------------------ 場面

NOTE = "計算式だけの目安です。売り買いをすすめるものではありません"


def _price(v: float, unit: str) -> str:
    if unit == "ドル":
        return f"{v:,.2f}"
    return f"{round(v):,}" if v >= 1000 else f"{v:,.1f}".removesuffix(".0")


def _sign(v: int) -> str:
    return f"+{v}" if v > 0 else f"−{-v}" if v < 0 else "0"


def _say_sign(v: int) -> str:
    return f"プラス{v}点" if v > 0 else f"マイナス{-v}点" if v < 0 else "0点"


def _pct(v: float, d: int = 1) -> str:
    return f"{'+' if v >= 0 else '−'}{abs(v) * 100:.{d}f}%"


def _day(s: str) -> str:
    return f"{int(s[5:7])}月{int(s[8:10])}日"


def _move(v: float) -> str:
    return "ほぼ変わりません" if abs(v) < 0.0005 else f"{abs(v) * 100:.1f}パーセント{'上が' if v > 0 else '下が'}りました"


def _past(t: dict) -> tuple[str, str]:
    """過去の正解率の（画面の行, 話す文）"""
    if not t["enough"]:
        return f"過去に予測を出せたのは {t['taken']}日だけ（当たりやすさは分かりません）", "過去に予測を出せた日が少ないので、当たりやすさは分かりません。"
    acc, base, d = round(t["acc"] * 100), round(t["base"] * 100), t["acc"] - t["base"]
    than = "より当たりました" if d > 0.01 else "より外れました" if d < -0.01 else "と同じくらいでした"
    return f"過去の正解率 {acc}%（いつも「上がる」なら {base}%）", f"過去の正解率は{acc}パーセントで、いつも上がると答える方法{than}。"


def _price_scene(s: Stock, p: dict | None, when: str) -> tuple[str, list[str]]:
    k = 57  # 約3か月。横軸の終わりの日付が、その手前の目盛りと重ならない数
    said = [f"{_day(s.dates[-1])}の終値は{_price(s.close[-1], s.unit)}{s.unit}で、前の日から{_move(s.change)}。"]
    if p:
        said.append(f"{when}の値動きは、{_price(p['range'][0], s.unit)}{s.unit}から{_price(p['range'][1], s.unit)}{s.unit}くらいが目安です。")
    return (panel_line("chart", {"title": f"{s.name}の株価（約3か月）", "type": "line", "unit": s.unit, "labels": [d[5:].replace("-", "/") for d in s.dates[-k:]],
                                 "series": [{"name": "終値", "values": s.close[-k:]}]}), said)


def _one(s: Stock, h: int) -> list[tuple[str, list[str]]]:
    when = "次の営業日" if h == 1 else "5営業日先"
    p = s.predict(h)
    line, past = _past(p["test"])
    head = {1: "上がりそうです", -1: "下がりそうです", 0: "合図が弱いので、様子見です" if p["score"] else "どちらともいえず、様子見です"}[p["dir"]]
    sig = {1: "上がる合図", -1: "下がる合図", 0: "合図なし"}
    used = [(n, x) for n, x, w in zip(RULES, p["sig"], p["w"]) if w and x]
    ups, downs = sum(x > 0 for _, x in used), sum(x < 0 for _, x in used)
    lt = s.long_term()
    return [
        (panel_line("text", {"title": f"{s.name}：{when}は{p['judge']}",
                             "body": f"点数 {_sign(p['score'])}（−{p['max']}〜+{p['max']}）\n{line}\n{NOTE}"}),
         [f"{s.name}の{when}は、{head}。",
          past]),
        _price_scene(s, p, when),
        (panel_line("table", {"title": "点数の中身", "columns": ["ルール", "いまの合図", "重み", "点数"],
                              "rows": [[n, sig[x], w, _sign(w * x)] for n, x, w in zip(RULES, p["sig"], p["w"])],
                              "highlight": [i for i, (x, w) in enumerate(zip(p["sig"], p["w"])) if x * w]}),
         [f"5つのルールのうち、点数に入ったのは、上がる合図が{ups}個、下がる合図が{downs}個です。"]),
        (panel_line("comparison", {"title": "短い目と長い目", "items": [
            {"name": f"{when}：{p['judge']}", "points": [f"点数 {_sign(p['score'])} / {p['max']}", "株価の動きだけで計算"]},
            {"name": f"1年以上：{lt['judge']}", "points": [f"点数 {_sign(lt['score'])} / {lt['max']}", *_fund_points(s)]}]}),
         [f"長い目で見た{lt['judge']}です。" if lt["trend"] else f"1年以上持つ場合の判定は、{lt['judge']}です。", "どちらも計算式だけの目安なので、決めるときは、ほかの情報も見てください。"]),
    ]


def _fund_points(s: Stock) -> list[str]:
    f = s.fund
    got = [f"{n} {f[k] * 100:.1f}%" if pc else f"{n} {f[k]:.1f}倍" for n, k, pc in (("ROE", "roe", True), ("PER", "per", False), ("PBR", "pbr", False)) if f.get(k) is not None]
    return ["・".join(got)] if got else ["会社の数字なし（200日平均だけ）"]


def _one_long(s: Stock) -> list[tuple[str, list[str]]]:
    lt = s.long_term()
    if lt["trend"]:  # 指数など
        return [(panel_line("text", {"title": f"{s.name}：{lt['judge']}", "body": f"終値 {_price(s.close[-1], s.unit)}{s.unit}・200日平均 {_price(s.ma200[-1], s.unit)}{s.unit}\n会社の数字がないので、流れの向きだけ\n{NOTE}"}),
                 [f"{s.name}の、長い目で見た{lt['judge']}です。", "会社の数字がない銘柄なので、200日平均より上か下かだけを見ています。"]),
                _price_scene(s, None, "")]
    good, bad = [n for (n, _), x in zip(LONG_RULES, lt["sig"]) if x > 0], [n for (n, _), x in zip(LONG_RULES, lt["sig"]) if x < 0]
    return [
        (panel_line("text", {"title": f"{s.name}：1年以上なら{lt['judge']}", "body": f"点数 {_sign(lt['score'])}（−{lt['max']}〜+{lt['max']}）\n{_fund_points(s)[0]}\n{NOTE}"}),
         [f"{s.name}を1年以上持つ場合の判定は、{lt['judge']}です。点数は{_say_sign(lt['score'])}です。"]),
        (panel_line("table", {"title": "長い目の7つのルール", "columns": ["ルール", "判定", "点数"],
                              "rows": [[n, {1: "良い", -1: "悪い", 0: "なし"}[x], _sign(w * x)] if k else [n, "データを使わない", "–"] for (n, w), x, k in zip(LONG_RULES, lt["sig"], lt["ok"])],
                              "highlight": [i for i, x in enumerate(lt["sig"]) if x]}),
         [(f"良いのは、{'、'.join(good)}です。" if good else "良いと出たルールはありません。") + (f"悪いのは、{'、'.join(bad)}です。" if bad else "")]),
        _price_scene(s, None, ""),
    ]


def _many(stocks: list[Stock], h: int) -> list[tuple[str, list[str]]]:
    when = "次の営業日" if h == 1 else "5営業日先"
    ps = [(s, s.predict(h)) for s in stocks]
    by = {d: [s.name for s, p in ps if p["dir"] == d] for d in (1, -1, 0)}
    tests = [(s.name, p["test"]) for s, p in ps if p["test"]["enough"]]
    won = [n for n, t in tests if t["acc"] - t["base"] > 0.01]
    moved = sorted(ps, key=lambda x: -abs(x[0].change))  # 表は5行ほどしか大きく出ないので、よく動いた順に
    top = moved[0][0]
    lines = [f"{k}：{'、'.join(by[d])}" for d, k in ((1, "上がりそう"), (-1, "下がりそう"), (0, "様子見")) if by[d]]
    longs = [(s, s.long_term()) for s in stocks]
    groups = [(j, [s.name for s, x in longs if x["dir"] == d and not x["trend"]]) for d, j in ((1, "長く持つ候補"), (0, "様子見"), (-1, "見送り"))]
    cand = groups[0][1]
    groups.append(("指数など（流れの向きだけ）", [f"{s.name}：{x['judge'].removeprefix('流れは')}" for s, x in longs if x["trend"]]))
    out = [
        (panel_line("text", {"title": f"{when}の株の予測", "body": "\n".join([*lines, NOTE])}),
         [f"{len(ps)}銘柄のうち、{when}に上がりそうなのは{len(by[1])}銘柄、下がりそうなのは{len(by[-1])}銘柄、様子見は{len(by[0])}銘柄です。" if by[1] or by[-1]
          else f"{len(ps)}銘柄とも、{when}は様子見です。はっきりした合図は出ていません。"]),
        (panel_line("table", {"title": f"よく動いた順（予測は{when}）", "columns": ["銘柄", "終値", "前の日から", "予測", "点数"],
                              "rows": [[s.name, f"{_price(s.close[-1], s.unit)} {s.unit}", _pct(s.change), p["judge"], f"{_sign(p['score'])} / {p['max']}"] for s, p in moved],
                              "highlight": [0]}),
         [f"前の日からいちばん動いたのは、{top.name}で、{_move(top.change)}。"]),
    ]
    if tests:
        out.append((panel_line("chart", {"title": "過去に試した正解率", "type": "bar", "unit": "%", "labels": [n for n, _ in tests],
                                         "series": [{"name": "正解率", "values": [round(t["acc"] * 100, 1) for _, t in tests]}], "highlight": won}),
                    [f"過去に試すと、いつも上がると答えるより当たったのは、色のちがう{len(won)}銘柄だけです。" if 0 < len(won) < len(tests)
                     else "過去に試すと、いつも上がると答えるより当たった銘柄は、ありませんでした。" if not won else "過去に試すと、どの銘柄も、いつも上がると答えるより当たりました。",
                     *([f"{len(ps) - len(tests)}銘柄は、予測を出せた日が少ないので、入れていません。"] if len(tests) < len(ps) else []), "あくまで目安として見てください。"]))
    shown = [{"name": j, "points": names} for j, names in groups if names]
    if len(shown) > 1:
        out.append((panel_line("comparison", {"title": "1年以上持つ場合", "items": shown, "highlight": ["長く持つ候補"] if cand else []}),
                    [f"1年以上持つなら、候補に入るのは{'、'.join(cand)}です。" if cand else "1年以上持つ候補に入る銘柄は、いまはありません。"]))
    return out


def _many_long(stocks: list[Stock]) -> list[tuple[str, list[str]]]:
    got = sorted(((s, s.long_term()) for s in stocks), key=lambda x: (x[1]["trend"], -x[1]["score"] / x[1]["max"]))
    cand = [s.name for s, x in got if x["dir"] > 0 and not x["trend"]]
    tops = [s.name for s, x in got if not x["trend"] and x["score"] * got[0][1]["max"] == got[0][1]["score"] * x["max"]] or [got[0][0].name]  # 同じ点なら全部
    return [
        (panel_line("text", {"title": f"1年以上持つ候補は{len(cand)}銘柄", "body": "\n".join(["、".join(cand) or "いまはありません", NOTE])}),
         [f"{len(got)}銘柄のうち、1年以上持つ候補は、{'、'.join(cand)}です。" if cand else "1年以上持つ候補に入る銘柄は、いまはありません。"]),
        (panel_line("table", {"title": "長い目の点数", "columns": ["銘柄", "判定", "点数", "会社の数字"],
                              "rows": [[s.name, x["judge"], f"{_sign(x['score'])} / {x['max']}", _fund_points(s)[0]] for s, x in got],
                              "highlight": [i for i, (s, _) in enumerate(got) if s.name in cand]}),
         [f"いちばん良いのは、{'と'.join(tops)}で、{got[0][1]['max']}点満点の{_say_sign(got[0][1]['score'])}です。", "会社の数字と、200日平均で見た目安です。"]),
    ]


def scenes(text: str) -> list[tuple[str, list[str]]]:
    """株の頼みなら場面の列。違う頼み・知らない銘柄なら空。株価を読めなければ、その一言だけ"""
    if not wants(text):
        return []
    try:
        rows = pick(text, listing())
    except Exception as e:  # noqa: BLE001
        print(f"（株価の一覧を読めませんでした：{type(e).__name__}: {e}）")
        return [] if _stranger(_norm(text)) else [("", ["株価を取得できませんでした。少し待って、もう一度聞いてください。"])]
    if not rows:
        return []
    stocks = load(rows)
    if not stocks:
        return [("", ["株価を取得できませんでした。少し待って、もう一度聞いてください。"])]
    t = _norm(text)
    h = 5 if _WEEK_RE.search(t) else 1
    if _LONG_RE.search(t):
        out = _one_long(stocks[0]) if len(stocks) == 1 else _many_long(stocks)
    elif len(stocks) == 1:
        out = _one(stocks[0], h) if _PREDICT_RE.search(t) or h == 5 else [_price_scene(stocks[0], None, "")]
    else:
        out = _many(stocks, h)
    if len(stocks) < len(rows):
        out[0][1].append(f"{len(rows) - len(stocks)}銘柄は、株価を取得できませんでした。")
    if _CMD_RE.search(t):
        out[0][1].append("Cmd に株価の記録はないので、株の予測帳の株価で計算しました。")
    return out[:1] if brief_ask(text) else out
