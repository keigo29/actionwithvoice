"""持ち主の記録（Cmd）のうち、質問に答えるのに要るものを、AI に選ばせて Ray が数えて渡す

言葉のルールで先に当てていると、外れたとき無料枠は「見当たりません」としか言えない（2026-12-31：「お金の使い方」で家計が渡らなかった）。
- 学習に使わない無料枠に、出せる記録の一覧を見せ、種類と期間だけを選ばせる（中身はまだ渡さない）
- 数える・比べるのは Ray。AI には計算させない
- 顔チェックの結果・健康診断・鍵らしいノートは、一覧に出さない
"""

from __future__ import annotations

import datetime as dt
import json
import re
import unicodedata
from pathlib import Path

from . import route, visuals

MAX_NEED = 4        # 1回の質問で渡す記録の数
MAX_DAYS = 120
NOTE_CHARS = 3500
HIDDEN_RE = re.compile(r"顔チェック|健康診断|鍵|パスワード|認証|トークン|口座番号|暗証")
# 「記録には無い」とだけ答えた：渡した記録が足りなかった合図
MISSING_RE = re.compile(r"(?:見当たり|見つかり|確認でき|わかり|分かり)ませ(?:ん|んでした)|(?:記録|情報|データ)(?:に|は|が|には)[^。]{0,12}(?:ありません|ないです|無い|含まれていません)")

PROMPT = """あなたは、持ち主の質問に答えるために、どの記録を開けばよいか選ぶ係です。質問には答えません。JSON を1つだけ返します。

今日：{today}
開ける記録
- money：家計（収入・支出・項目・大きい支出。月ごと）。{{"kind":"money","months":["YYYY-MM"]}} 比べる質問なら、比べる月を両方入れる
- schedule：予定と期限。{{"kind":"schedule","from":"YYYY-MM-DD","to":"YYYY-MM-DD"}}
- todos：やること。{{"kind":"todos"}}
- body：体重と気分。{{"kind":"body","days":数}}
- habits：毎日の習慣。{{"kind":"habits"}}
- workout：筋トレ。{{"kind":"workout","days":数}}
- meals：食事とカロリー。{{"kind":"meals"}}
- daily：その日のデイリー（睡眠・したこと・思ったこと・振り返り）。{{"kind":"daily","from":"YYYY-MM-DD","to":"YYYY-MM-DD"}} 7日まで
- note：ノート1つ。{{"kind":"note","name":"下の名前のどれか"}}
ノートの名前：{notes}

{talk}質問：「{text}」

返す形：{{"about":"持ち主が何を知りたいのかを15字くらいで","need":[…]}} need は多くて{limit}つ。
- 持ち主自身のこと（お金・体・食事・睡眠・予定・やること・進み具合・前に話したこと・行きたい所）を聞いていたら、かならず1つ以上選ぶ。記録に無さそうでも、いちばん近いものを選ぶ
- 遠回しな言い方は、何を知りたいのかを考えて選ぶ。例：「今月ピンチ？」→ money の今月と先月、「太った？」→ body、「寝れてる？」→ daily の直近7日、「調子どう？」→ body と daily、「あとどれくらい食べていい？」→ meals、「〇日は何してた？」→ その日の daily と schedule
- 持ち主がどんな人かを聞いていたら（性格・強み・向いていること・「誰に似てる？」「〇〇に例えると？」）、相手が作品や動物でも一般知識ではない。自己分析・スキル・性格のことが書いてありそうなノートを選ぶ
- 答えに関わらない記録は、念のためでも足さない
- 質問の話題と同じ名前のノートがあれば、そのノートも選ぶ（「引っ越しにあといくら？」→ note の引越し貯金）
- 月や日を言っていなければ、質問に合う期間を自分で決める。前と比べる質問は、比べる相手の期間も入れる
- need を空にするのは、だれが聞いても答えが同じ一般知識・あいさつ・作業の頼みだけ"""


def note_names(root: Path) -> dict[str, Path]:
    """一覧に出すノート（名前 → 場所）"""
    out: dict[str, Path] = {}
    for folder in ("Notes", "Projects", "Finance"):
        for p in sorted((root / folder).glob("*.md")):
            name = unicodedata.normalize("NFC", p.stem)
            if not HIDDEN_RE.search(name):
                out.setdefault(name, p)
    return out


def choose(free, text: str, root: Path, today: dt.date, history=()) -> list[dict]:
    """要る記録の種類と期間。選べない・要らないときは空"""
    if free is None or not hasattr(free, "plain"):
        return []
    talk = "".join(f"持ち主：{q[:120]}\nレイ：{a[:160]}\n" for q, a in list(history)[-2:])
    out = free.plain(PROMPT.format(today=f"{today.isoformat()}（{route.WEEKDAYS[today.weekday()]}）", notes="、".join(note_names(root)),
                                   talk=f"ここまでの話：\n{talk}\n" if talk else "", text=text[:400], limit=MAX_NEED))
    m = re.search(r"\{.*\}", out or "", re.S)
    try:
        need = json.loads(m[0]).get("need") if m else None
    except (ValueError, AttributeError):
        need = None
    return [n for n in need if isinstance(n, dict)][:MAX_NEED] if isinstance(need, list) else []


def _day(v, default: dt.date) -> dt.date:
    try:
        return dt.date.fromisoformat(str(v))
    except ValueError:
        return default


def _days(v, default: int) -> int:
    try:
        return max(1, min(MAX_DAYS, int(v)))
    except (TypeError, ValueError):
        return default


def _md(d: dt.date) -> str:
    return f"{d.month}月{d.day}日"


def money(root: Path, months: list[str]) -> tuple[str, str]:
    """月ごとの家計と、2つの月の比べ（差は Ray が数える）"""
    months = sorted({m for m in months if re.fullmatch(r"20\d\d-(?:0[1-9]|1[0-2])", str(m))})[-3:]
    parts = [s for m in months if (s := route.money_month(root, m))]
    if not parts:
        return "", ""
    if len(months) >= 2:
        a, b = months[-2:]
        txs = [t for t in json.loads(visuals.read(root / "Data" / "kakei.json")).get("txs", []) if t.get("type") == "expense"]
        last = max((str(t.get("date", ""))[8:10] for t in txs if str(t.get("date", "")).startswith(b)), default="31")
        whole = b < visuals.today().strftime("%Y-%m")

        def total(m: str, until: str) -> int:
            return sum(int(t.get("amount", 0)) for t in txs if str(t.get("date", "")).startswith(m) and str(t["date"])[8:10] <= until)
        ma, mb = f"{int(a[5:])}月", f"{int(b[5:])}月"
        if not whole:
            x, y = total(a, last), total(b, last)
            parts.append(f"同じ日（1日から{int(last)}日）までの支出の比べ：{ma} {x}円、{mb} {y}円、{mb}は{abs(y - x)}円{'多い' if y > x else '少ない'}（{mb}の記録は{int(last)}日まで）")
        ca, cb = ({c["name"]: c["amount"] for c in visuals.kakei(root, {"month": m}).get("categories", [])} for m in (a, b))
        diff = sorted(((cb.get(k, 0) - ca.get(k, 0), k) for k in {*ca, *cb}), key=lambda d: -abs(d[0]))[:6]
        parts.append(f"項目の差（{mb} 引く {ma}。月の合計どうし）：" + "、".join(f"{k} {d:+}円" for d, k in diff if d))
    return "と".join(f"{int(m[5:])}月" for m in months) + "の家計", "\n\n".join(parts)


def _one(cfg: dict, root: Path, need: dict, today: dt.date) -> tuple[str, str]:
    kind = need.get("kind")
    if kind == "money":
        months = need.get("months")
        return money(root, months if isinstance(months, list) and months else [today.strftime("%Y-%m")])
    if kind == "schedule":
        a = _day(need.get("from"), today)
        b = min(max(a, _day(need.get("to"), a)), a + dt.timedelta(days=MAX_DAYS))
        ev = sorted((e for e in visuals.collect_events(root) if a.isoformat() <= e["date"] <= b.isoformat()),
                    key=lambda e: (e["date"], e.get("start") or "99:99"))
        body = "\n".join(f"{e['date']} {e.get('start') or ''} {e['title']}{'（済み）' if e.get('done') else ''}" for e in ev[:60])
        return (_md(a) if a == b else f"{_md(a)}から{_md(b)}") + "の予定", body or "この期間の予定はない（予定なしと答えてよい）"
    if kind == "todos":
        items = visuals.todos(root, {"limit": 30})["items"]
        return "やること", "\n".join(f"{i['due'] or '期限なし'} {i['title']}{'（' + i['project'] + '）' if i.get('project') else ''}" for i in items) or "やることはない"
    if kind == "body":
        b = visuals.body(root, {"days": _days(need.get("days"), 30)})
        rows = [f"{s['name']}（{s['unit']}）：" + ("、".join(f"{p['date']} {p['value']}" for p in s["points"][-40:]) or "記録なし") for s in b["series"]]
        return "体重と気分の記録", "\n".join(rows)
    if kind in ("habits", "workout"):
        return {"habits": "習慣の記録", "workout": "筋トレの記録"}[kind], route.health_text(cfg, [kind], _days(need.get("days"), 30))
    if kind == "meals":
        p = root / "Notes" / "食事ログ.md"
        return "食事ログ", visuals.read(p)[-NOTE_CHARS:] if p.is_file() else ""
    if kind == "daily":
        a = _day(need.get("from"), today)
        b = min(max(a, _day(need.get("to"), a)), a + dt.timedelta(days=6))
        rows, d = [], a
        while d <= b:
            p = root / d.strftime("%Y/%m/%d") / "デイリー.md"
            if p.is_file():
                rows.append(f"■ {d.isoformat()}\n{visuals.read(p)[:1500]}")
            d += dt.timedelta(days=1)
        return (_md(a) if a == b else f"{_md(a)}から{_md(b)}") + "のデイリー", "\n".join(rows)
    if kind == "note":
        names = note_names(root)
        name = unicodedata.normalize("NFC", str(need.get("name") or ""))
        return (f"「{name}」のノート", visuals.read(names[name])[:NOTE_CHARS]) if name in names else ("", "")
    return "", ""


def gather(cfg: dict, needs: list[dict], today: dt.date) -> tuple[list[str], str]:
    """選ばれた記録 →（話すときの名前, 渡す文）。読めなかったものは飛ばす"""
    root = Path(cfg["cmd_dir"]).expanduser()
    names, parts = [], []
    for need in needs:
        try:
            name, body = _one(cfg, root, need, today)
        except Exception as e:  # noqa: BLE001 1つ読めなくても、ほかの記録で答える
            print(f"（記録を読めませんでした：{need.get('kind')}：{e}）")
            continue
        if name and body and name not in names:
            names.append(name)
            parts.append(f"（{name}）\n{body}")
    return names, "\n\n".join(parts)


class Gate:
    """答えの出だしが「見当たりません」だけなら話さずに止める（ほかの記録を当たるため）。話し始めたら、そのまま流す"""

    def __init__(self, on_text, lead: str = ""):
        self.on_text, self.lead = on_text, lead
        self.started = self.missing = False

    def __call__(self, t: str) -> None:
        if self.missing:
            return
        if not self.started:
            said = " ".join(l for l in t.splitlines() if not l.lstrip().startswith("@"))
            if MISSING_RE.search(said):
                self.missing = True
                return
            if t.strip():
                self.started = True
                if self.lead:
                    self.on_text(self.lead)
        self.on_text(t)
