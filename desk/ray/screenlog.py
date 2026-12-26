"""共同操作モード：Mac で見ている画面を文字で覚えておき、「さっき見てたやつ」「あのエラー」に答える（2026-12-13）

設計の正は Cmd の Notes/音声連携.md「共同操作モード（検討：2026-12-11）」。
- 撮って読むのは RayScreen.app（screenlog/RayScreen.swift）。画面収録の許可は、そのアプリだけに出す
- Ray は control.json で指示し（止める・除外・間隔）、status.json で様子を見る。inbox.jsonl に届いた文字を、
  伏せ字にしてから SQLite（~/.ray/screen/screen.db）に入れる。画像は残さない。同じ文字の繰り返しは入れない
- ログは Mac の中だけ（Cmd には置かない。Cmd は push されるため）。Time Machine からも外す。既定で3日たったら消す
- 質問に使うのは、机の Ray への質問だけ。探して絞った断片だけを、作業レーン（Codex → Claude）に渡す（local.py の _stage_screen）
- 残す価値のある情報（期限・値段・決めたこと・エラー）は、プログラムの決まりで拾い、候補として出すだけ。保存は確かめてから
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

# ---------------------------------------------------------------- 伏せ字（保存する前に）

MASK = "［伏せ字］"
_SECRET_RES = [
    # 鍵の形（読み違いで名前が崩れても、値の形で見つける）
    re.compile(r"\b(?:sk|pk|rk)-(?:[A-Za-z]+-)?[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:gsk|hf|tvly|glpat|npm|pypi)[_-][A-Za-z0-9_\-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),  # JWT
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-~+/=]{16,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    # 英字と数字がまじった長い文字列（鍵らしいもの）
    re.compile(r"\b(?=[A-Za-z0-9_\-]{32,}\b)(?=[A-Za-z_\-]*[0-9])(?=[0-9_\-]*[A-Za-z])[A-Za-z0-9_\-]{32,}\b"),
]
# 「名前=値」「名前: 値」で、名前が鍵・パスワードらしいもの：値を伏せる
_KV_RE = re.compile(r"(?i)((?:api[_ ]?key|secret|token|passw(?:or)?d|passwd|pwd|credential|暗証番号|パスワード|合言葉|key)"
                    r"[A-Za-z0-9_ ]{0,20}\s*[=:：]\s*)(\S+)")
_CARD_RE = re.compile(r"(?<!\d)(?:\d[ \-]?){13,19}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+81[ \-]?\d{1,4}|0\d{1,4})[ \-‐ー]?\d{1,4}[ \-‐ー]?\d{3,4}(?!\d)")
_MAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")


def mask(text: str) -> str:
    """鍵・パスワード・カード番号・電話番号・メールアドレスを伏せ字にする（保存する前に必ず通す）"""
    for r in _SECRET_RES:
        text = r.sub(MASK, text)
    text = _KV_RE.sub(lambda m: m[1] + MASK, text)
    text = _CARD_RE.sub(lambda m: MASK if len(re.sub(r"\D", "", m[0])) >= 13 else m[0], text)
    text = _PHONE_RE.sub(lambda m: MASK if len(re.sub(r"\D", "", m[0])) >= 10 else m[0], text)
    return _MAIL_RE.sub(MASK, text)


# ---------------------------------------------------------------- 声の指示

PAUSE_RE = re.compile(r"^(?:画面の?(?:記録|ログ)|共同操作(?:モード)?)(?:を)?(?:止めて|とめて|停止して?|一時停止して?|オフにして|切って)(?:ください)?[。.!！\s]*$")
RESUME_RE = re.compile(r"^(?:画面の?(?:記録|ログ)|共同操作(?:モード)?)(?:を)?(?:再開して?|始めて|はじめて|オンにして|つけて)(?:ください)?[。.!！\s]*$")
DELETE_RE = re.compile(r"^(?:画面の?(?:記録|ログ)の?)?(?:さっきの|今の|いまの|直近の?)?(\d+|[一二三四五六七八九十]+)分(?:間)?(?:の分|分の(?:画面の?)?(?:記録|ログ))?(?:を)?(?:消して|削除して)(?:ください)?[。.!！\s]*$"
                       r"|^(?:画面の?(?:記録|ログ)の?)?(今日|きょう)の(?:分|画面の?(?:記録|ログ)|記録|ログ)(?:を)?(?:全部)?(?:消して|削除して)(?:ください)?[。.!！\s]*$")
CANDS_RE = re.compile(r"^(?:画面(?:から)?の?(?:候補|拾った(?:もの|こと)?)|拾った(?:候補|もの|こと))(?:は|を見せて|を出して|ある)?[？?。\s]*$")
KEEP_RE = re.compile(r"^(?:候補の?)?(\d+|[一二三四五六七八九十]+)番(?:目)?(?:を|の候補を)?(?:残して|保存して|メモして|書いて)(?:ください)?[。.!！\s]*$")
DROP_RE = re.compile(r"^(?:候補の?)?(?:(\d+|[一二三四五六七八九十]+)番(?:目)?|候補(?:を)?全部)(?:を)?(?:消して|捨てて|いらない)(?:です)?[。.!！\s]*$")
_KANSUJI = {c: i for i, c in enumerate("〇一二三四五六七八九", 0)}


def num(s: str) -> int:
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if s.startswith("十"):
        return 10 + _KANSUJI.get(s[1:], 0)
    if "十" in s:
        a, _, b = s.partition("十")
        return _KANSUJI.get(a, 1) * 10 + (_KANSUJI.get(b, 0) if b else 0)
    return _KANSUJI.get(s, 0)


# ---------------------------------------------------------------- 画面のことを聞いているか（指示語）

SCREEN_Q_RE = re.compile(
    r"(?:さっき|さきほど|先ほど|先程|今|いま|前に|少し前|ちょっと前|最近|さいきん|直近|昨日|きのう|今日|きょう|\d+分前)[^。？?]{0,14}?"
    r"(?:見て(?:い)?た|開いて(?:い)?た|読んで(?:い)?た|出て(?:い)?た|表示されて(?:い)?た|映って(?:い)?た|調べて(?:い)?た)"
    r"|あの(?:エラー|画面|ページ|サイト|記事|表|コード|ファイル|メッセージ|ウィンドウ|ログ|警告)"
    r"|画面(?:に|で)(?:出て|映って|表示されて|見て)"
    r"|画面の(?:ログ|記録)(?:から|を|で|に)"
    # 「最近の画面を見て気になったことは？」（2026-12-15：見分けられず、ログを渡さずに答えて空の返事になった）
    r"|(?:最近|さいきん|直近|さっき|さっきまで)の画面")
# 「今何の画面見てる？」「この画面何？」：いま前面にある画面のこと。言葉では探さず、いまの窓を読む（だめなら直近の窓）
# Ray 自身の画面の操作（画面を閉じて・消して・つけて・戻して・見せて）は入れない
NOW_Q_RE = re.compile(
    r"(?:今|いま)(?!日)[^。？?]{0,10}?"
    r"(?:見て(?:い)?る|開いて(?:い)?る|読んで(?:い)?る|映って(?:い)?る|出て(?:い)?る|表示されて(?:い)?る|やって(?:い)?る|作業して(?:い)?る)"
    r"|(?:(?:今|いま)の?|この)(?:画面|ページ|ウィンドウ|窓|タブ)(?!を?(?:閉じ|消し|つけ|戻し))"
    r"|(?:何|なん|どこ)の画面"
    # 「ブラウザに何が映ってる？」（2026-12-16：「今」が無く見分けられず、Codex が自分のブラウザを見て「空白です」と答えた）
    r"|(?:ブラウザ|クローム|Chrome|chrome|Safari|タブ|ウィンドウ|窓|VS ?Code|エディタ|ターミナル)\s?(?:に|で|には|では)[^。？?]{0,10}?"
    r"(?:映って|表示されて|出て|開いて|見えて)(?:い)?る"
    r"|画面(?:を|の中身を|の内容を)?(?:見て|みて)(?!た|る|い)"
    r"|画面の(?:内容|中身)"
    r"|画面(?:を|について)(?:要約|説明|まとめ|読んで|教えて)")
NOW_SEC = 600
_SINCE_RES = [
    (re.compile(r"(\d+)分前"), lambda m: int(m[1]) * 60 + 300),
    (re.compile(r"昨日|きのう"), None),
    (re.compile(r"今日|きょう"), "today"),
    (re.compile(r"さっき|さきほど|先ほど|先程|今|いま|少し前|ちょっと前"), 3600),
]
_STOP_WORDS = {"さっき", "さきほど", "先ほど", "先程", "見てた", "見ていた", "開いてた", "読んでた", "出てた", "表示", "画面",
               "やつ", "あれ", "これ", "それ", "なに", "何", "どう", "教えて", "ログ", "記録", "きのう", "昨日", "今日", "きょう",
               "ページ", "サイト", "ウィンドウ", "あの", "その", "って", "について", "だった", "でした",
               "最近", "直近", "内容", "中身", "要約", "説明", "気", "今", "いま", "見て"}
_ERROR_RE = re.compile(r"(?i)error|exception|traceback|failed|fatal|エラー|失敗|警告|warning")


# 画面の横の小さな窓（RayIsland）のチャットから書いた頼み：いまの画面を添える（2026-12-16 持ち主の頼み）。
# 届いた頼みの文を30秒だけ覚えておき、同じ文の頼みのときだけ「画面について」として扱う
_HINT = {"text": "", "until": 0.0}
HINT_SEC = 30


def hint(text: str) -> None:
    _HINT.update(text=text.strip(), until=time.monotonic() + HINT_SEC)


# 窓から書いても、サイトを開く・押す・遊ぶなどの頼みは、画面の質問にしない（ブラウザの係へ）。
# 2026-12-26：「ブラウザで寿司打を開いて」が画面の係に回り、道具の無い AI が「始めます」とだけ答えた
_DO_RE = re.compile(r"ブラウザー?で|(?:chrome|クローム)で|(?:開いて|押して|クリックして|タップして|プレイして|再生して|流して|検索して|遊んで)(?!い?[るた])|開け$", re.I)
_THIS_RE = re.compile(r"この|その|あの|これ|それ|ここ|画面|エラー")  # 見ているものを指す：画面を添える


def hinted(text: str) -> bool:
    if _DO_RE.search(text) and not _THIS_RE.search(text):
        return False
    return bool(_HINT["text"]) and _HINT["text"] == text.strip() and time.monotonic() < _HINT["until"]


def wants(text: str) -> bool:
    return bool(SCREEN_Q_RE.search(text) or NOW_Q_RE.search(text) or hinted(text))


def is_now(text: str) -> bool:
    """いまの画面のこと（その場で読む）：「今の画面」の言い方か、チャットから書いた頼み。「さっき見てた」は昔のこと"""
    return bool((NOW_Q_RE.search(text) or hinted(text)) and not SCREEN_Q_RE.search(text))


def query_of(text: str, now: dt.datetime | None = None) -> tuple[list[str], float, float]:
    """質問から、探す言葉と時間の範囲（UNIX 秒）"""
    now = now or dt.datetime.now()
    end = now.timestamp()
    if is_now(text):
        return [], end - NOW_SEC, end  # 新しい窓から順に
    since = end - 2 * 3600
    for r, v in _SINCE_RES:
        m = r.search(text)
        if not m:
            continue
        if v is None:  # 昨日
            y = (now - dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            since, end = y.timestamp(), (y + dt.timedelta(days=1)).timestamp()
        elif v == "today":
            since = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        else:
            since = end - (v(m) if callable(v) else v)
        break
    words = re.findall(r"[A-Za-z][A-Za-z0-9_.\-]{1,}|[ァ-ヴー]{2,}|[一-龥々]{2,}|\d{3,}", text)
    words = [w for w in words if w not in _STOP_WORDS and not re.fullmatch(r"\d+分", w)]
    if "エラー" in text and "エラー" not in words:
        words.append("エラー")
    return list(dict.fromkeys(words))[:6], since, end


# ---------------------------------------------------------------- 残す価値のある情報（プログラムの決まりで拾う。AI は使わない）

_DATE = r"(?:\d{4}[/\-年]\d{1,2}[/\-月]\d{1,2}日?|\d{1,2}月\d{1,2}日|\d{1,2}/\d{1,2})"
CAND_RULES = [
    ("期限", re.compile(rf"(?:締切|締め切り|〆切|期限|期日|まで|due|deadline)[^\n]{{0,20}}{_DATE}|{_DATE}[^\n]{{0,12}}(?:締切|締め切り|〆切|期限|まで)", re.I)),
    ("値段", re.compile(r"(?:[¥￥]\s?\d[\d,]{2,}|\d[\d,]{2,}\s?円|\$\s?\d[\d,]*(?:\.\d+)?)")),
    ("決めたこと", re.compile(r"決定|決まりました|決まった|確定|合意|承認されました|にしましょう|に決めました")),
    ("エラー", re.compile(r"(?i)\b(?:[A-Z][A-Za-z]+Error|Exception|Traceback|FATAL|failed)\b|エラーが発生|エラー[:：]")),
]


def find_candidates(text: str) -> list[tuple[str, str]]:
    """文字から、候補（種類・行）を拾う。エラーは次の2行も添える（直し方が続くことが多い）"""
    lines = [l.strip() for l in text.split("\n")]
    out: list[tuple[str, str]] = []
    for i, line in enumerate(lines):
        if not line or MASK in line and len(line) < 20:
            continue
        for kind, r in CAND_RULES:
            if r.search(line):
                body = line if kind != "エラー" else " / ".join(x for x in lines[i:i + 3] if x)
                out.append((kind, body[:200]))
                break
    return out


# ---------------------------------------------------------------- ログ（SQLite）

def _digest(*parts: str) -> str:
    return hashlib.sha1("\x00".join(parts).encode()).hexdigest()


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        if new:
            os.chmod(path, 0o600)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS log (id INTEGER PRIMARY KEY, ts REAL, app TEXT, title TEXT, url TEXT, text TEXT, hash TEXT);
            CREATE INDEX IF NOT EXISTS log_ts ON log(ts);
            CREATE INDEX IF NOT EXISTS log_hash ON log(hash);
            CREATE TABLE IF NOT EXISTS cands (id INTEGER PRIMARY KEY, ts REAL, kind TEXT, text TEXT, app TEXT, title TEXT,
                                              hash TEXT UNIQUE, state TEXT DEFAULT 'new');
            CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
        """)

    def add(self, ts: float, app: str, title: str, url: str, text: str) -> bool:
        """入れたら True。同じ窓で同じ文字（直近の50件）なら入れない"""
        h = _digest(app, title, text)
        with self.lock:
            recent = {r[0] for r in self.db.execute("SELECT hash FROM log ORDER BY id DESC LIMIT 50")}
            if h in recent:
                return False
            self.db.execute("INSERT INTO log (ts, app, title, url, text, hash) VALUES (?,?,?,?,?,?)", (ts, app, title, url, text, h))
            self.db.commit()
        return True

    def purge(self, before: float) -> int:
        with self.lock:
            n = self.db.execute("DELETE FROM log WHERE ts < ?", (before,)).rowcount
            self.db.execute("DELETE FROM cands WHERE ts < ? AND state != 'new'", (before,))
            self.db.commit()
        return n

    def delete_since(self, since: float) -> int:
        with self.lock:
            n = self.db.execute("DELETE FROM log WHERE ts >= ?", (since,)).rowcount
            self.db.execute("DELETE FROM cands WHERE ts >= ?", (since,))
            self.db.commit()
            self.db.execute("VACUUM")
        return n

    def rows(self, since: float, end: float, limit: int = 2000) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT ts, app, title, url, text FROM log WHERE ts >= ? AND ts <= ? ORDER BY ts DESC LIMIT ?",
                                   (since, end, limit)).fetchall()

    def get(self, k: str, default: str = "") -> str:
        with self.lock:
            r = self.db.execute("SELECT v FROM meta WHERE k = ?", (k,)).fetchone()
        return r[0] if r else default

    def put(self, k: str, v: str) -> None:
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, v))
            self.db.commit()

    def add_cand(self, ts: float, kind: str, text: str, app: str, title: str) -> bool:
        with self.lock:
            cur = self.db.execute("INSERT OR IGNORE INTO cands (ts, kind, text, app, title, hash) VALUES (?,?,?,?,?,?)",
                                  (ts, kind, text, app, title, _digest(kind, text)))
            self.db.commit()
        return cur.rowcount > 0

    def cands(self) -> list[tuple]:
        with self.lock:
            return self.db.execute("SELECT id, ts, kind, text, app, title FROM cands WHERE state = 'new' ORDER BY ts DESC LIMIT 9").fetchall()

    def set_cand(self, cid: int, state: str) -> None:
        with self.lock:
            self.db.execute("UPDATE cands SET state = ? WHERE id = ?", (state, cid))
            self.db.commit()


def search(store: Store, words: list[str], since: float, end: float, max_chars: int = 2500) -> list[dict]:
    """言葉と時間で探して、断片（前後数行）にする。言葉が無ければ、直近の窓をいくつか"""
    rows = store.rows(since, end)
    hits: list[tuple[int, tuple]] = []
    for r in rows:
        hay = f"{r[2]}\n{r[4]}"
        score = sum(1 for w in words if w.lower() in hay.lower()) if words else 1
        if words and "エラー" in words and _ERROR_RE.search(r[4]):
            score += 1
        if score:
            hits.append((score, r))
    hits.sort(key=lambda x: (-x[0], -x[1][0]))
    out, seen, total = [], set(), 0
    for _, (ts, app, title, url, text) in hits:
        key = (app, title)
        if key in seen:
            continue
        seen.add(key)
        lines = text.split("\n")
        idx = [i for i, l in enumerate(lines) if any(w.lower() in l.lower() for w in words)
               or ("エラー" in words and _ERROR_RE.search(l))] if words else []
        if idx:
            keep = sorted({j for i in idx[:4] for j in range(max(0, i - 3), min(len(lines), i + 4))})
            body = "\n".join(lines[j] for j in keep)
        else:
            body = "\n".join(lines[:20])
        body = body[:700]
        if total + len(body) > max_chars:
            break
        total += len(body)
        out.append({"ts": ts, "app": app, "title": title, "url": url, "text": body})
        if len(out) >= 5:
            break
    return out


SCREEN_RULES = ("答え方：画面のログは、持ち主が自分の Mac で最近見ていた画面を、Mac の中で文字にしたものの一部です。"
                "［伏せ字］は、保存する前に消した鍵や個人の情報です。復元しようとしないでください。"
                "ログに書かれていないことは、書かれていないと言ってください。読み上げは3文以内で、記号を使わないでください。"
                "くわしい中身（エラーの全文・表・手順）は、画面の場面に回してください。"
                "ページを開く・押す・入力するなどの操作は、その道具が渡されていなければできません。"
                "「始めます」「開きます」と言わず、できないと答えてください。していないことを、したと言わないでください。")


def now_note(text: str) -> str:
    """「今何の画面見てる？」のとき、記録係のいまの様子を1文にする（前面の画面を記録しているか）。それ以外は空"""
    if CURRENT is None or not is_now(text):
        return ""
    try:
        st = CURRENT.status()
    except Exception:  # noqa: BLE001
        return ""
    app = f"（{st.app}）" if st.app else ""
    if st.state == "rec":
        return f"いま前面にある画面{app}は記録しています。ログのいちばん新しい窓が、いま見ている画面です。"
    if st.state == "excluded":
        why = REASON_JA.get(st.reason, "記録しない画面")
        return f"いま前面にある画面{app}は、{why}なので記録していません。中身は分かりません。"
    if st.state == "paused":
        return "いまは画面の記録を止めているので、前面の画面は分かりません。"
    return "いまは画面を記録していない（休み中）ので、前面の画面は分かりません。"


HINT_RULE = ("（この頼みは、画面の横の小さな窓のチャットから書いたものです。いまの画面は下に添えてあります。"
             "画面と関係のある頼みなら画面を使って答え、関係のない頼みなら画面には触れずに、ふつうに答えてください）\n\n")


def context(snips: list[dict], note: str = "", from_chat: bool = False) -> str:
    parts = []
    for s in snips:
        when = "いま前面にある窓（その場で読んだ部品と文字）" if s.get("now") else dt.datetime.fromtimestamp(s["ts"]).strftime("%m/%d %H:%M")
        head = f"[{when} {s['app']}「{s['title']}」{(' ' + s['url']) if s['url'] else ''}]"
        parts.append(head + "\n" + s["text"])
    if any(s.get("now") for s in snips):  # その場で読めた：それが、いま見ている画面
        now = ("（いまの様子）\nいちばん上の窓は、いま前面にある画面を、その場で読んだものです。"
               "いまの画面を聞かれたら、その窓が何のアプリの何の画面で、何が書いてあるかを答えてください。\n\n")
    else:
        now = (f"（いまの様子）\n{note}\nいまの画面を聞かれたら、まずこの様子を言い、そのあと、ログの新しい窓を「その前に見ていた画面」として答えてください。\n\n"
               if note else "")
    return (HINT_RULE if from_chat else "") + now + "（画面のログ）\n" + "\n\n".join(parts) + "\n\n" + SCREEN_RULES


# ---------------------------------------------------------------- 動かす係（RayScreen.app と、届いた文字の取り込み）

CHROME_LIKE = ["com.google.Chrome", "com.google.Chrome.beta", "com.brave.Browser", "com.microsoft.edgemac",
               "com.vivaldi.Vivaldi", "company.thebrowser.Browser"]
OTHER_BROWSERS = ["com.apple.Safari", "com.apple.SafariTechnologyPreview", "org.mozilla.firefox", "org.mozilla.firefoxdeveloperedition"]
STATE_LABEL = {"rec": "REC", "paused": "PAUSED", "excluded": "EXCLUDED", "idle": "IDLE", "stopped": "OFF",
               "no_permission": "NO ACCESS", "starting": "STARTING", "dead": "OFF"}
REASON_JA = {"app": "記録しないアプリ", "title": "記録しないウィンドウ", "browser": "プライベートか確かめられないブラウザ",
             "private": "プライベートウィンドウ", "domain": "記録しないサイト", "unknown": "アドレスを確かめられない",
             "locked": "画面のロック中", "hot": "Mac が熱い", "battery": "電池が少ない"}


@dataclass
class Status:
    state: str
    reason: str = ""
    app: str = ""

    def label(self) -> str:
        return f"SCREEN // {STATE_LABEL.get(self.state, self.state.upper())}"

    def note(self) -> str:
        if self.state == "rec":
            return "画面を文字で記録しています"
        if self.state == "paused":
            return "画面の記録を止めています"
        if self.state == "excluded":
            return f"記録していません（{REASON_JA.get(self.reason, self.reason)}）"
        if self.state == "idle":
            return f"記録を休んでいます（{REASON_JA.get(self.reason, self.reason)}）"
        if self.state == "no_permission":
            return "画面収録の許可がありません（システム設定 → プライバシーとセキュリティ → 画面収録 で RayScreen を許可）"
        return "画面の記録は止まっています"


def _age_sec(etime: str) -> int:
    """ps の etime（[[日-]時:]分:秒）→ 秒"""
    days, _, rest = etime.rpartition("-")
    n = 0
    for part in rest.split(":"):
        n = n * 60 + int(part)
    return n + int(days or 0) * 86400


def close_stale(exe: Path, run=subprocess.run) -> bool:
    """アプリを作り直したあとも動いている、古いほうを閉じる（open は、動いているアプリを入れ替えないため）"""
    closed = False
    try:
        for line in (run(["ps", "-axo", "pid=,etime=,command="], capture_output=True, text=True, timeout=5).stdout or "").splitlines():
            pid, age, cmd = line.split(None, 2)
            if cmd.startswith(str(exe)) and time.time() - _age_sec(age) < exe.stat().st_mtime - 1:
                run(["kill", pid], capture_output=True, timeout=5)
                time.sleep(0.5)
                closed = True
    except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError):
        pass
    return closed


class ScreenLog:
    """RayScreen.app を動かし、届いた文字を伏せ字にしてログに入れる。状態は hub の screen に出す"""

    def __init__(self, cfg: dict, hub=None, run=subprocess.run, clock=time.time):
        c = cfg["screen"]
        self.cfg, self.c, self.hub, self.run, self.clock = cfg, c, hub, run, clock
        self.dir = Path(c.get("dir", "~/.ray/screen")).expanduser()
        self.app = Path(c.get("app", "~/.ray/RayScreen.app")).expanduser()
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        self.store = Store(self.dir / "screen.db")
        self.paused = c.get("start_paused", False)
        self.stop_ev = threading.Event()
        self.last_status: Status | None = None
        self.last_scan = 0.0

    # --- 指示（control.json） ---
    def control(self, quit_: bool = False) -> dict:
        c = self.c
        d = {"ts": self.clock(), "paused": self.paused, "quit": quit_,
             "min_sec": c.get("min_sec", 5), "max_sec": c.get("max_sec", 30), "battery_min": c.get("battery_min", 20),
             # extra_exclude_*：config.toml で足す分（既定の一覧を書き写さなくてよいように）
             **{f"exclude_{k}": list(c.get(f"exclude_{k}", [])) + list(c.get(f"extra_exclude_{k}", [])) for k in ("apps", "titles", "domains")},
             "chrome_like": CHROME_LIKE, "other_browsers": [b for b in OTHER_BROWSERS if b not in c.get("allow_browsers", [])]}
        tmp = self.dir / "control.json.tmp"
        tmp.write_text(json.dumps(d, ensure_ascii=False))
        os.chmod(tmp, 0o600)
        tmp.replace(self.dir / "control.json")
        return d

    def set_paused(self, on: bool) -> None:
        self.paused = on
        self.control()
        self.publish(Status("paused") if on else Status("starting"))

    def toggle(self) -> bool:
        self.set_paused(not self.paused)
        return self.paused

    # --- 様子（status.json） ---
    def status(self) -> Status:
        try:
            d = json.loads((self.dir / "status.json").read_text())
        except (OSError, ValueError):
            return Status("paused" if self.paused else "dead")
        # 返事が来ない（落ちた・固まった）：記録中と出さない
        if self.clock() - float(d.get("ts", 0)) > max(15, 3 * self.c.get("max_sec", 30)):
            return Status("paused" if self.paused else "dead")
        return Status(d.get("state", "dead"), d.get("reason", ""), d.get("app", ""))

    def publish(self, s: Status) -> None:
        if self.hub and s != self.last_status:
            self.hub.set(screen={"state": s.state, "label": s.label(), "note": s.note()})
        self.last_status = s

    # --- 取り込み ---
    def ingest(self) -> int:
        inbox = self.dir / "inbox.jsonl"
        if not inbox.exists():
            return 0
        reading = self.dir / "inbox.reading"
        try:
            inbox.replace(reading)
        except OSError:
            return 0
        n = 0
        try:
            for line in reading.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                text = mask(str(r.get("text", ""))).strip()
                if not text:
                    continue
                if self.store.add(float(r.get("ts", self.clock())), str(r.get("app", "")), mask(str(r.get("title", ""))),
                                  str(r.get("url", "")).split("?")[0].split("#")[0], text):
                    n += 1
        finally:
            reading.unlink(missing_ok=True)  # 伏せる前の文字は、読んだらすぐ消す
        return n

    def scan(self) -> int:
        """前に見たところから先のログで、候補を拾う"""
        since = float(self.store.get("scanned", "0") or 0)
        rows = list(reversed(self.store.rows(since, self.clock(), limit=5000)))
        n = 0
        for ts, app, title, _url, text in rows:
            for kind, body in find_candidates(text):
                n += self.store.add_cand(ts, kind, body, app, title)
        if rows:
            self.store.put("scanned", str(rows[-1][0] + 0.001))
        self.last_scan = self.clock()
        return n

    def housekeep(self) -> None:
        keep = float(self.c.get("keep_days", 3))
        self.store.purge(self.clock() - keep * 86400)

    # --- 起動・止める ---
    def launch(self) -> bool:
        exe = self.app / "Contents" / "MacOS" / "RayScreen"
        if not exe.exists():
            print(f"共同操作モード：{self.app} がありません。desk/screenlog/build.sh で作ってください")
            return False
        self.control()
        fresh = close_stale(exe, self.run)  # 作り直したあとは、動いていても入れ替える
        if not fresh and self.status().state not in ("dead", "stopped", "no_permission"):
            return True  # もう動いている（Ray を起動し直したときなど）：2つ目は起こさない
        # open で起動する（ターミナルの子にしない。画面収録の許可を、このアプリだけに出すため）
        self.run(["open", "-g", str(self.app), "--args", "--dir", str(self.dir)], capture_output=True, timeout=10)
        return True

    def exclude_from_backup(self) -> None:
        try:
            self.run(["tmutil", "addexclusion", str(self.dir)], capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass

    def start(self) -> None:
        self.exclude_from_backup()
        self.housekeep()
        self.launch()
        threading.Thread(target=self._loop, daemon=True, name="screenlog").start()

    def stop(self) -> None:
        self.stop_ev.set()
        try:
            self.control(quit_=True)
        except OSError:
            pass

    def _loop(self) -> None:
        last_ctl = last_house = 0.0
        dead_since = 0.0
        while not self.stop_ev.wait(2):
            now = self.clock()
            try:
                if now - last_ctl > 30:
                    self.control()  # 2分書き直さないと、RayScreen は自分で終わる
                    last_ctl = now
                self.ingest()
                s = self.status()
                self.publish(s)
                if s.state == "dead" and not self.paused:  # 落ちた：少し待ってから起動し直す
                    dead_since = dead_since or now
                    if now - dead_since > 60:
                        self.launch()
                        dead_since = 0.0
                else:
                    dead_since = 0.0
                if now - self.last_scan > float(self.c.get("scan_min", 60)) * 60:
                    self.scan()
                if now - last_house > 3600:
                    self.housekeep()
                    last_house = now
            except Exception as e:  # noqa: BLE001 記録の失敗で Ray は止めない
                print(f"共同操作モード：{e}")

    # --- 質問・声の指示 ---
    def find(self, text: str, now: dt.datetime | None = None) -> list[dict]:
        self.ingest()  # 届いたばかりの分も探す
        words, since, end = query_of(text, now)
        found = search(self.store, words, since, end, int(self.c.get("max_chars", 2500)))
        if is_now(text):
            fresh = self.look_now()
            if fresh:  # いま読んだ窓を先頭に。ログの同じ窓は重ねない
                found = [fresh] + [s for s in found if (s["app"], s["title"]) != (fresh["app"], fresh["title"])][:3]
        return found

    def look_now(self) -> dict | None:
        """「今の画面」：記録の間隔（5〜30秒）を待たずに、前面の窓をその場で読む（RayScreen の hands_look。伏せ字ずみ）。
        記録を止めているとき・読めないとき（古い RayScreen・許可がない・除外の窓）は None（ログの直近の窓を使う）"""
        if self.paused:
            return None
        from . import hands  # hands は screenlog を読み込むので、ここで読む
        try:
            snap = hands.look(self.cfg, timeout=float(self.c.get("look_timeout", 2.5)))
        except Exception as e:  # noqa: BLE001
            print(f"いまの画面を読めませんでした：{e}")
            return None
        if snap.get("error"):
            print(f"いまの画面を読めませんでした：{hands.error_ja(snap)}")
            return None
        body = hands.as_text(snap)
        return {"ts": self.clock(), "app": snap.get("app", ""), "title": snap.get("title", ""), "url": "",
                "text": body[:int(self.c.get("look_chars", 1500))], "now": True}

    def delete_recent(self, minutes: int | None) -> int:
        if minutes is None:
            since = dt.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        else:
            since = self.clock() - minutes * 60
        (self.dir / "inbox.jsonl").unlink(missing_ok=True)
        return self.store.delete_since(since)


# 動いている机の Ray の ScreenLog（iPhone 用の Ray では None のまま。画面のログはそちらでは使わない）
CURRENT: ScreenLog | None = None


def snippets_for(text: str) -> list[dict]:
    """机の Ray で、画面のことを聞いているときだけ、探した断片。記録を止めている間も、残っている分は探す"""
    if CURRENT is None or not wants(text):
        return []
    try:
        return CURRENT.find(text)
    except Exception as e:  # noqa: BLE001
        print(f"画面のログを探せませんでした：{e}")
        return []


# ---------------------------------------------------------------- 候補を Cmd に残す（確かめたあとだけ。形を確かめてからコミット）

ERROR_NOTE = "Notes/エラーと対処.md"
ERROR_NOTE_HEAD = ("---\ntags: [個人開発]\n---\n# エラーと対処\n\n"
                   "画面のログ（Ray の共同操作モード）から拾って、確かめて残したもの。新しいものを下に足す。\n\n## 記録\n")


def candidate_line(kind: str, text: str, app: str, ts: float) -> str:
    """1行のメモにする。やること（- [ ]）や期限の印（📅・🛫）に化けないように外す"""
    body = re.sub(r"\s+", " ", text).strip()
    body = re.sub(r"\[[ xX]?\]", "", body).replace("📅", "").replace("🛫", "").strip(" -")
    when = dt.datetime.fromtimestamp(ts)
    return f"- {when:%H:%M} 画面から（{kind}・{app}）：{body[:200]}"


def valid_line(line: str) -> bool:
    return (line.startswith("- ") and "\n" not in line and not re.match(r"^- \[[ xX]?\]", line)
            and "📅" not in line and "🛫" not in line and len(line) <= 260)


def save_candidate(cfg: dict, kind: str, text: str, app: str, ts: float, now: dt.datetime | None = None) -> str:
    """エラーは Notes/エラーと対処.md、ほかは今日のデイリーの ## メモ（無ければ Inbox.md の末尾）。書いた所（Cmd からの相対）を返す"""
    from . import actions
    root = Path(cfg["cmd_dir"]).expanduser()
    now = now or dt.datetime.now()
    line = candidate_line(kind, text, app, ts)
    if not valid_line(line):
        raise ValueError("形が合いません")
    actions.pull_first(root)
    if kind == "エラー":
        rel, heading = ERROR_NOTE, "## 記録"
        line = f"- {dt.datetime.fromtimestamp(ts):%Y-%m-%d} " + line[2:]
        path = root / rel
        old = path.read_text(encoding="utf-8") if path.exists() else ERROR_NOTE_HEAD
    else:
        rel, heading = f"{now:%Y/%m/%d}/デイリー.md", "## メモ"
        path = root / rel
        if not path.exists():
            rel, heading = "Inbox.md", None
            path = root / rel
        old = path.read_text(encoding="utf-8") if path.exists() else ""
    if line in old.split("\n"):
        return rel
    new = actions.insert_under(old, heading, line)
    if new is None or new.split("\n").count(line) != 1 or not new.startswith(old.split("\n")[0]):
        raise ValueError("書く先の見出しが見つかりません")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8")
    actions.save(cfg, path, f"Ray：画面から残す（{kind}）")
    return rel
