"""店の答えを、時刻からみて返す：今（または言われた時刻）に開いているか、あと何分で閉まるか

2026-12-26「上星川　夜遅くまでやってる飲食店」：検索結果に営業時間はあったのに、「分かりませんでした」と答えた。
- 時間帯の中かどうかの計算は、小さいモデルが間違えやすいので、ここで計算して、検索結果の時間帯のすぐ後ろに書き足す
- どの曜日の時間帯かは、書き方がページごとに違うので、要約する頭に選ばせる（見る曜日はこちらで渡す）
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta

WEEKDAYS = "月火水木金土日"
DAY_START = 5  # 朝5時までは、前の日の夜の営業の続きとして見る（金曜の深夜1時は、金曜の営業時間）
SOON = 60      # 閉まるまでがこの分以内なら「もうすぐ閉まる」

SHOP_RE = re.compile(r"店|飲食|レストラン|食堂|居酒屋|(?<![ァ-ヶー])バー(?![ァ-ヶー])|カフェ|喫茶|ラーメン|焼肉|焼き肉|焼き鳥|寿司|うどん|そば屋|牛丼|定食|ファミレス"
                     r"|ご飯屋|ごはん屋|飯屋|コンビニ|スーパー|薬局|ドラッグストア|銭湯|サウナ|スパ|温泉|ジム|カラオケ|ネットカフェ|漫画喫茶|施設")
NOT_SHOP_RE = re.compile(r"レシピ|作り方|カロリー|栄養|意味|歴史")
FIND_RE = re.compile(r"近く|近所|周辺|駅|おすすめ|オススメ|教えて|探して|見つけて|ある[？?]?$|ない[？?]?$|どこ")
PRICE_RE = re.compile(r"料金|値段|価格|いくら|安い|会費")
# 時刻が答えを左右する聞き方
OPEN_RE = re.compile(r"夜遅|深夜|夜中|朝まで|早朝|24時間|(?:まだ|今|いま|遅くまで|時まで|時に|時でも).{0,4}(?:やって|開いて|空いて|あいて|営業)"
                     r"|(?:やって|開いて|空いて|あいて|営業して)(?:い)?(?:る|ます)|営業時間|何時まで|何時から|閉店時間|ラストオーダー"
                     r"|(?:今|いま|これ)から.{0,8}(?:行け|食べられ|食べれ|飲め|入れ|間に合)")
RANGE_RE = re.compile(r"(?<![\d:/])(\d{1,2})(?::(\d{2})|時(?:(\d{1,2})分|(半))?)\s*(?:[~〜～\-－–—―ー]|から)\s*"
                      r"(翌日?|深夜|午前)?\s*(\d{1,2})(?::(\d{2})|時(?:(\d{1,2})分|(半))?)(?!\d)")
AT_RE = re.compile(r"(午前|朝|午後|夜|夕方|深夜|夜中)?の?(\d{1,2})時(?!間)(半)?")
AFTER_RE = re.compile(r"(\d{1,2})時間後")
UNKNOWN_RE = re.compile(r"^\s*(?:(?:けいごさん|オペレーター)[、,]\s*)?(?:申し訳ありませんが、)?調べた範囲では[^。]{0,20}(?:分かり|わかり)ませんでした[。\s]*$")


def is_shop(text: str) -> bool:
    return bool(SHOP_RE.search(text)) and not NOT_SHOP_RE.search(text)


def finds_shop(text: str) -> bool:
    """「近くの家系ラーメン教えて」：時間は聞いていないが、行く店を探している（料金などの調べものは除く）"""
    return is_shop(text) and bool(FIND_RE.search(text)) and not PRICE_RE.search(text)


def asks_open(text: str) -> bool:
    """「夜遅くまでやってる飲食店」「今から行ける居酒屋」：開いている時間が答えの中心になる店探し"""
    return is_shop(text) and bool(OPEN_RE.search(text))


@dataclass
class When:
    at: datetime       # この時刻で見る
    now: bool = True   # 今のこと（False：明日・22時など、言われた時刻）
    timed: bool = True  # 時刻まで分かっている（「明日やってる店」は曜日だけ）
    until: bool = False  # 「2時までやってる」：ちょうど2時に閉まる店も入れる

    @property
    def day(self) -> datetime:
        """営業日。深夜は前の日の営業の続き"""
        return self.at - timedelta(days=1) if self.timed and self.at.hour < DAY_START else self.at

    @property
    def minutes(self) -> int:
        """営業日の0時からの分（深夜1時は25時）"""
        return self.at.hour * 60 + self.at.minute + (1440 if self.at.hour < DAY_START else 0)

    @property
    def label(self) -> str:
        return f"{self.at.hour}時{self.at.minute:02d}分" if self.at.minute else f"{self.at.hour}時"


def when(text: str, now: datetime) -> When:
    """いつの話か。何も言わなければ今"""
    from .route import said_dates

    t = unicodedata.normalize("NFKC", text)
    m = AFTER_RE.search(t)
    if m:
        return When(now + timedelta(hours=int(m.group(1))), now=False)
    dates = said_dates(t, now)
    base = now
    if dates:
        d = datetime.fromisoformat(dates[0])
        base = now.replace(year=d.year, month=d.month, day=d.day)
    today = base.date() == now.date()
    m = AT_RE.search(t)
    if not m or int(m.group(2)) > 29:
        return When(base, now=today, timed=today)
    part, h, mi = m.group(1) or "", int(m.group(2)), 30 if m.group(3) else 0
    if part in ("午後", "夜", "夕方") and h < 12 and not (part == "夜" and h < DAY_START):
        h += 12
    at = base.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(hours=h, minutes=mi)
    if part in ("夜", "深夜", "夜中") and h < DAY_START and not (today and now.hour < DAY_START):
        at += timedelta(days=1)  # 「土曜の深夜1時」は、土曜の営業の続き
    elif at <= now and today:
        # 16時に「8時に行ける店」は夜の8時、「2時までやってる店」は日付が変わった2時
        later = at + timedelta(hours=12)
        at = later if not part and h < 12 and later > now else at + timedelta(days=1)
    return When(at, now=False, until=t[m.end():].startswith(("まで", "ごろまで", "頃まで")))


def _minutes(h: str, m1: str | None, m2: str | None, half: str | None) -> int:
    return int(h) * 60 + (30 if half else int(m1 or m2 or 0))


def _span(n: int) -> str:
    return (f"{n // 60}時間" if n >= 60 else "") + (f"{n % 60}分" if n % 60 or n < 60 else "")


def clock(x: int) -> str:
    """分 → 読み上げやすい時刻（25:00 → 深夜1時）"""
    h, m = x // 60, x % 60
    if h == 24:
        return "深夜0時" + (f"{m}分" if m else "")
    return ("翌朝" if h >= 24 + DAY_START else "深夜" if h > 24 else "") + f"{h % 24}時" + (f"{m}分" if m else "")


def _range(m: re.Match) -> tuple[int, int] | None:
    """時間帯を（開く分, 閉まる分）に。日をまたぐものは24時を足す。時間帯らしくなければ None"""
    a = _minutes(m.group(1), m.group(2), m.group(3), m.group(4))
    b = _minutes(m.group(6), m.group(7), m.group(8), m.group(9))
    if a >= 1440 or b > 30 * 60 or a == b:
        return None
    return a, b + 1440 if b < a else b


def clean(text: str) -> str:
    """話す前に：計算のメモ《》を消し、「25:00」「27時30分」を「深夜1時」「深夜3時30分」に直す"""
    t = re.sub(r"《[^》]*》?", "", text)
    return re.sub(r"(?:翌|深夜)?(?<![\d:])(2[4-9])(?::(\d{2})|時(?!間)(?:(\d{1,2})分)?)", lambda m: clock(_minutes(m.group(1), m.group(2), m.group(3), None)), t)


def _near(lines: list[str], place: str) -> bool:
    """聞かれた場所から歩いて5分（400m）以内と書いてあるか。いちばん近くの行で決める（ほかの駅からの近さは数えない）"""
    for ln in reversed(lines):
        if place and place in ln:
            walk, m = re.search(r"徒歩\D{0,3}(\d+)分", ln), re.search(r"(?<![\d.])(\d{1,4})\s*m(?![a-z])", ln)
            if walk or m:
                return int(walk.group(1)) <= 5 if walk else int(m.group(1)) <= 400
    return False


def latest(results: list[dict], w: When, n: int = 8, place: str = "") -> str:
    """まだ間に合う時間帯を、閉まるのが遅い順に並べた一覧。店名は書き方がページごとに違うので、前後の行をつけて頭に読ませる"""
    if not w.timed:
        return ""
    rows, seen = [], set()
    for r in results:
        text = unicodedata.normalize("NFKC", r["raw"] if has_hours(r.get("raw", "")) else r["content"])
        for m in RANGE_RE.finditer(text):
            ab = _range(m)
            if not ab or ab[1] < w.minutes or (ab[1] == w.minutes and not w.until):
                continue
            start, end = text.rfind("\n", 0, m.start()) + 1, text.find("\n", m.end())
            line = text[start:end if end > 0 else len(text)]
            before: list[str] = []
            for x in reversed(text[:start].split("\n")[-16:]):
                if RANGE_RE.search(x):
                    break  # ここから上は、前の店のこと
                if x.strip(" :"):
                    before.insert(0, x.strip(" :"))
            after = text[end:end + 60].strip() if end > 0 else ""
            around = f"{r['title'][:40]}／{' '.join(before)[-170:]} {annotate(line.strip(' :')[:120], w)} {after}"
            around = re.sub(r"\s+", " ", around)
            key = (ab[1], line.strip(), " ".join(before)[-60:])
            if key not in seen:
                seen.add(key)
                state = "もう開いている" if ab[0] <= w.minutes else f"{clock(ab[0])}に開く"
                rows.append((_near([*before[-6:], line], place), ab[1], f"- 閉まるのは{clock(ab[1])}・{state}：{around}"))
    rows.sort(key=lambda x: -x[1])
    near, far = [x[2] for x in rows if x[0]][:n], [x[2] for x in rows if not x[0]][:n]
    return "\n".join(([f"〔{place}から歩いて5分以内〕", *near] if near else []) + (["〔それより遠い・近さが分からない〕", *far] if far else []))


def annotate(text: str, w: When) -> str:
    """時間帯（17:00〜翌2:00 など）のすぐ後ろに、見る時刻がその中かを書き足す"""
    t = unicodedata.normalize("NFKC", text)
    if not w.timed:
        return t
    text_ = t

    def mark(m: re.Match) -> str:
        ab = _range(m)
        if not ab:
            return m.group(0)
        a, b = ab
        x = w.minutes
        if a < x == b and w.until:
            note = f"{w.label}まで開いている"
        elif a <= x < b:
            left = b - x
            note = f"{w.label}は時間内・閉まるのは{clock(b)}・閉まるまで{_span(left)}" + ("・もうすぐ閉まる" if left <= SOON else "")
        elif x < a:
            note = f"{w.label}はまだ開いていない・あと{_span(a - x)}で開く・閉まるのは{clock(b)}"
        else:
            note = f"{w.label}はもう閉まっている"
        said = m.group(0)
        if int(m.group(6)) >= 24:  # 「25:00」のまま渡すと、そのまま読む
            said = text_[m.start():m.start(5) if m.group(5) else m.start(6)] + clock(b)
        return f"{said}《{note}》"
    return RANGE_RE.sub(mark, t)


def has_hours(text: str) -> bool:
    return bool(RANGE_RE.search(unicodedata.normalize("NFKC", text or "")))


def place_of(query: str) -> str:
    """検索の言葉のはじめから、場所の名前（「上星川駅周辺で」→ 上星川）"""
    head = (query.split() or [""])[0]
    return re.sub(r"(?:駅|周辺|近く|あたり)*(?:[のでに].*)?$", "", head)


def queries(query: str) -> list[str]:
    """検索の言葉：聞かれたままと、営業時間の載ったページを狙うもの"""
    base = re.sub(r"(?:夜遅く|遅く|朝|\d{1,2}時)まで|(?:今|いま|これ)から|まだ|(?:やって|開いて|空いて|あいて|営業して)(?:い)?(?:る|ます)(?:か|の)?"
                  r"|深夜|夜中|夜遅く|(?:行け|食べられ|食べれ|飲め|入れ)る|^(?:今|いま)|飲食店|営業時間|何時まで", " ", query)
    base = re.sub(r"\s+", " ", base).strip(" のにはでが")
    kind = "" if SHOP_RE.search(base) else " 居酒屋 焼肉 ラーメン"
    late = " 深夜営業" if re.search(r"夜遅|遅くまで|深夜|夜中|朝まで|(?<!\d)[0-5]時まで|2[4-9]時まで", unicodedata.normalize("NFKC", query)) else ""
    base = re.sub(r"^(\S+?)[のでに](?=\s|$)", r"\1", base)  # 「西谷で」→「西谷」
    return [query, f"{base}{kind}{late} 営業時間 定休日".strip()]


def results_text(results: list[dict], w: When, n: int = 12, chars: int = 2600, total: int = 20000, place: str = "") -> str:
    """検索結果。営業時間の載ったページを先に、本文を長めに渡す（一覧のページは、店名と時間が別の行にあるので抜き出さない）"""
    rows = []
    for r in results:
        raw = r.get("raw") or ""
        rows.append((r, raw if has_hours(raw) else r["content"], has_hours(raw) or has_hours(r["content"])))
    rows.sort(key=lambda x: not x[2])
    out, used = [], 0
    for i, (r, body, timed) in enumerate(rows[:n], 1):
        body = re.sub(r"[ \t　]+", " ", body)
        if timed:  # 上のメニューで長さを使い切らないように、はじめの営業時間の少し前から
            m = RANGE_RE.search(unicodedata.normalize("NFKC", body))
            body = body[max(0, m.start() - 500):] if m and m.start() > 700 else body
        body = annotate(body[:chars if timed else 300], w)
        if used and used + len(body) > total:
            break
        used += len(body)
        tag = "【公式】" if r.get("official") else "【掲載サイト】"
        date = f"・日付 {r['published'][:10]}" if r.get("published") else ""
        out.append(f"[{i}] {tag}{r['title']}（{r['site']}{date}）\n{body}")
    top = latest(results, w, place=place)
    if top:
        out.insert(0, f"【まとめ】まだ間に合う時間帯を、閉まるのが遅い順に並べたもの（前後の文から店の名前を読む。候補はまずここから、上から順に選ぶ）：\n{top}\n\n【もとのページ】")
    return "\n".join(out)


def _view(w: When) -> str:
    """どの時刻・曜日で見るか"""
    d = w.day
    day = f"{d.month}月{d.day}日（{WEEKDAYS[d.weekday()]}曜）"
    if not w.timed:
        return f"{day}に開いているかで答える。見るのは{WEEKDAYS[d.weekday()]}曜の営業時間"
    late = "（日付は変わっているが、前の日の夜の営業の続きとして見る）" if d.date() != w.at.date() else ""
    return f"{'今の' if w.now else ''}{w.label}からみて答える。見るのは{day}の営業時間{late}"


def rules(w: When) -> str:
    """要約する頭に渡す、店の答え方"""
    return f"""- 店の答え方：{_view(w)}
- 時間帯の後ろの《》は、その時刻が時間内かを計算したもの。自分で計算し直さず、これを使う。ただし、別の曜日の時間帯の《》は使わない。祝日・年末年始・定休日にも気をつける
- はじめに第一候補を1つ、店の名前・その曜日の営業時間・駅からの近さ（書いてあれば）で言う。次に、ほかの候補を1つか2つ。もう閉まっている店や間に合わない店は、聞かれた条件に近いものだけ「間に合いません」と短く言う
- 今は開店前でも、聞かれたこと（夜遅くまで など）に合う店は候補に入れ、何時に開くかを言う。遅くまでの店を聞かれたら、はじめの【まとめ】から、閉まる時刻の遅さと駅からの近さで選ぶ（〔歩いて5分以内〕のいちばん上の、聞かれた種類に合う店が第一候補。まだ開いていなくても外さず、何時に開くかを言う。〔それより遠い〕の上のほうは次の候補）
- 営業時間が掲載サイトの情報だけでも、答えてよい。「〜という掲載があります」のように、掲載の情報だと分かる言い方をする
- 同じ店で閉まる時刻が食い違うときは、両方を言い、行く前の電話確認をすすめる。電話番号が書いてあれば添える
- 時刻は「25時」「27時30分」ではなく「深夜1時」「深夜3時30分」と言う。曜日の書かれていない営業時間は、その曜日も同じとは言い切らない
- 載っているサイトの名前を、店の名前に混ぜない。「ぜひ行ってみてください」のような締めの言葉は書かない
- ラストオーダーは閉店と混ぜない。聞かれた場所から離れた店は、どの駅の近くかを言う
- 営業時間の書かれた店が1つも無いときだけ「調べた範囲では分かりませんでした」とだけ言う"""


LIGHT_RULE = ("- 時間帯の後ろの《》は、{view}時刻が時間内かを計算したもの。すすめる店の営業時間が分かれば、これを使って"
              "今開いているか・何時までかも短く添える。別の曜日の時間帯の《》は使わない。見るのは{day}曜")


def light_rule(w: When) -> str:
    """時間は聞かれていない店探しに足す1行"""
    return LIGHT_RULE.format(view=w.label if not w.now else "今の", day=WEEKDAYS[w.day.weekday()])


def note(text: str, now: datetime) -> str:
    """Claude・Codex に店探しを頼むときに添える決まり（こちらは自分で調べて計算する）"""
    if not (asks_open(text) or finds_shop(text)):
        return ""
    w = when(text, now)
    return (f"\n（店の答え方：{_view(w)}。今は{now.month}月{now.day}日{now.hour}時{now.minute}分。"
            "第一候補の店名・その曜日の営業時間・駅からの近さを先に言い、次の候補と、間に合わない店を短く言う。"
            "閉まる時刻が掲載どうしで食い違えば両方を言い、電話番号を添えて確認をすすめる）")
