"""読み上げの直前の守り：日本語だけ・記号なし・6文まで

指示文（brain.VOICE_PROMPT）で頼んでも、Claude はたまに決まりを破る。
ここで最後に直してから読み上げる。
"""

from __future__ import annotations

import os
import re

MAX_SENTENCES = 6
OPENER_MAX = 12  # この字数までのひとことは、最初の1回だけ数えない

# 英語の名前の読み方（長いものから順に置き換える）
READINGS = {
    "マネーフォワードME": "マネーフォワード",
    "Money Forward ME": "マネーフォワード",
    "Money Forward": "マネーフォワード",
    "MoneyForward": "マネーフォワード",
    "Claude Code": "クロードコード",
    "GitHub Actions": "ギットハブのアクションズ",
    "MD Workstation": "エムディーワークステーション",
    "actionwithvoice": "アクションウィズボイス",
    "Anthropic": "アンソロピック",
    "Claude": "クロード",
    "GitHub": "ギットハブ",
    "Cmd": "コマンド",
    "Mac": "マック",
    "iPhone": "アイフォーン",
    "Whisper": "ウィスパー",
    "OpenAI": "オープンエーアイ",
    "Cloudflare": "クラウドフレア",
    "Google": "グーグル",
    "LINE": "ライン",
    "PayPay": "ペイペイ",
    "ZOZOTOWN": "ゾゾタウン",
    "Ray": "レイ",
    "Inbox": "インボックス",
    "Notes": "ノート",
    "Projects": "プロジェクト",
    "Data": "データ",
    "OK": "オッケー",
    "git": "ギット",
    "push": "プッシュ",
}
LETTERS = dict(zip("ABCDEFGHIJKLMNOPQRSTUVWXYZ", [
    "エー", "ビー", "シー", "ディー", "イー", "エフ", "ジー", "エイチ", "アイ", "ジェー", "ケー", "エル", "エム",
    "エヌ", "オー", "ピー", "キュー", "アール", "エス", "ティー", "ユー", "ブイ", "ダブリュー", "エックス", "ワイ", "ゼット",
]))
UNITS = [("kcal", "キロカロリー"), ("kg", "キロ"), ("km", "キロメートル"), ("cm", "センチ"), ("mm", "ミリ"),
         ("GB", "ギガバイト"), ("MB", "メガバイト"), ("KB", "キロバイト"), ("%", "パーセント"), ("％", "パーセント")]

_NOT_LATIN_BEFORE = r"(?<![A-Za-z])"
_NOT_LATIN_AFTER = r"(?![A-Za-z])"
_READING_RES = [
    (re.compile(_NOT_LATIN_BEFORE + re.escape(k) + _NOT_LATIN_AFTER, re.I if k.islower() else 0), v)
    for k, v in sorted(READINGS.items(), key=lambda kv: -len(kv[0]))
]
_FILE = re.compile(r"[A-Za-z0-9_\-/]+\.(?:json|md|py|csv|toml|js|ts|html|txt|ya?ml|png|jpe?g|b64)" + _NOT_LATIN_AFTER, re.I)
_URL = re.compile(r"https?://\S+")
_ACRONYM = re.compile(_NOT_LATIN_BEFORE + r"[A-Z]{1,4}" + _NOT_LATIN_AFTER)
_LATIN = re.compile(r"[A-Za-z]")
_SENT_END = "。？"
_SPLIT = re.compile(r"(?<=[。？])")


# 無料枠が中国語の字を混ぜることがある（2026-12-07：「十分钟遅れました」）。日本語に無い簡体字を、日本語に直す
_ZH_WORDS = [("分钟", "分"), ("秒钟", "秒"), ("点钟", "時"), ("小时", "時間"), ("时间", "時間"), ("时候", "とき"),
             ("没有", "ない"), ("这个", "この"), ("那个", "あの"), ("怎么", "どう"), ("我们", "私たち"), ("他们", "彼ら")]
_ZH_CHARS = str.maketrans("钟时间门东车费头药过还这个们说话见现边长开关问题书买卖发电动乐图会议气样请认识应该对从实写读语转钱铁银错", 
                          "鐘時間門東車費頭薬過還這個們説話見現辺長開関問題書買売発電動楽図会議気様請認識応該対従実写読語転銭鉄銀錯")


# 呼び名（2026-12-26 決定）：答えの中で「持ち主」とは言わず「オペレーター」と呼ぶ（12-23 からの「けいごさん」をやめた）
# 指示の中では「持ち主」のまま。どの AI の答えも、話す・画面に出す前にここで直す
CALL_NAME = "オペレーター"
_OWNER_RE = re.compile(r"持ち主(?:さん|様|さま)?")


def call_name(text: str, name: str | None = None) -> str:
    if not text or "持ち主" not in text:
        return text
    return _OWNER_RE.sub(name or CALL_NAME, text)


def no_chinese(text: str) -> str:
    """日本語に無い簡体字を、日本語の字に直す"""
    for zh, ja in _ZH_WORDS:
        text = text.replace(zh, ja)
    return text.translate(_ZH_CHARS)


def to_japanese(text: str) -> str:
    """英字・記号を、読み上げてよい日本語の形にする"""
    t = _URL.sub("リンク", no_chinese(text))
    t = _FILE.sub("ファイル", t)
    t = re.sub(r"[¥￥]\s*(\d[\d,]*)", r"\1円", t)
    for unit, word in UNITS:
        t = re.sub(r"(\d)\s*" + re.escape(unit) + _NOT_LATIN_AFTER, r"\1" + word, t)
    t = re.sub(r"(?<!\d)(\d{4})-(\d{1,2})-(\d{1,2})(?!\d)", r"\1年\2月\3日", t)
    t = re.sub(r"(\d{1,2}):00(?!\d)", r"\1時", t)
    t = re.sub(r"(\d{1,2}):(\d{2})(?!\d)", r"\1時\2分", t)
    t = re.sub(r"(?<!\d)(\d{1,2})/(\d{1,2})(?!\d)", r"\1月\2日", t)
    t = re.sub(r"(\d)\s*[〜~～-]\s*(\d)", r"\1から\2", t)
    for pat, word in _READING_RES:
        t = pat.sub(word, t)
    t = _ACRONYM.sub(lambda m: "".join(LETTERS[c] for c in m.group()), t)
    # 記号：中身は残してかっこだけ消す。区切りの記号は読点に。文の終わりは句点・疑問符にそろえる
    t = re.sub(r"[「」『』（）()\[\]【】〈〉《》<>\"'“”‘’`*_#|>]", "", t)
    t = re.sub(r"[!！]", "。", t)
    t = t.replace("?", "？")
    t = re.sub(r"(?<!\d)[.．](?!\d)", "。", t)
    t = re.sub(r"[:：;；/／→⇒・…〜~～=＝+＋&＆@＠]", "、", t)
    t = re.sub(r"\s*、\s*", "、", t)
    t = re.sub(r"、+", "、", t)
    t = re.sub(r"、([。？])", r"\1", t)
    t = re.sub(r"([。？])、", r"\1", t)
    t = re.sub(r"。+", "。", t)
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"(?<=[^\x00-\x7f]) | (?=[^\x00-\x7f])", "", t)  # 日本語のとなりの空白
    return t.strip(" 、")


_JA = re.compile(r"[぀-ヿ一-龯々]")
_EN_SPLIT = re.compile(r"(?<=[。？！?!])|(?<=[.:;])\s+|\n+")


def drop_english(text: str) -> str:
    """英語の文を捨てる（Claude が作業の途中に英語でつぶやくことがある。カタカナにして読むと意味が通らない）
    日本語の文字が無く英字が3文字以上の文と、英字が日本語の文字の2倍より多い文を英語とみなす"""
    parts = [p for p in _EN_SPLIT.split(text) if p and p.strip()]
    keep = []
    for part in parts:
        ja, en = len(_JA.findall(part)), len(_LATIN.findall(part))
        if (ja == 0 and en >= 3) or (en >= 6 and en > ja * 2):
            continue
        keep.append(part)
    if len(keep) == len(parts):
        return text  # 捨てるものが無ければ、元のまま（改行などを崩さない）
    return " ".join(k.strip() for k in keep)


def has_latin(text: str) -> bool:
    return bool(_LATIN.search(text))


def join(parts) -> str:
    """文をつなぐ。終わりが句点でなければ句点を足し、空白は入れない"""
    out = ""
    for p in parts:
        p = p.strip()
        if not p:
            continue
        if out and out[-1] not in _SENT_END:
            out += "。"
        out += p
    return out


def sentences(text: str) -> list[str]:
    return [s for s in (x.strip() for x in _SPLIT.split(text)) if s]


class Budget:
    """1つの返事で話してよい文の数。超えた分は rest にためる"""

    def __init__(self, limit: int = MAX_SENTENCES):
        self.left = limit
        self.rest: list[str] = []
        self.opened = False

    @property
    def overflow(self) -> bool:
        return bool(self.rest)

    def take(self, text: str, opener_ok: bool = True) -> str:
        s = sentences(text)
        # 作業の前の「検索中」のような短いひとことは、文の数に数えない（最初の1回だけ）
        if opener_ok and not self.opened and len(s) == 1 and len(s[0]) <= OPENER_MAX:
            self.opened = True
            return s[0]
        self.opened = True
        keep = s[: max(self.left, 0)]
        self.rest += s[len(keep):]
        self.left -= len(keep)
        return "".join(keep)


# ---------------------------------------------------------------- 書いていないのに「記録しました」と言わない（2026-12-31）
# ファイルを書けない無料枠が、12/26 と 12/29 に「気分を3として記録しました」と答え、何も残っていなかった

_SAVE = r"(?:記録|追記|登録|保存|メモ|追加|記入|書き込み)"
SAVED_RE = re.compile(rf"{_SAVE}(?:を|は|が)?(?:いた)?(?:しました|しておきました|完了しました|できました)"
                      r"|(?:に|へ)[^。\n]{0,24}(?:書きました|書いておきました|書き込みました|足しました|残しました|入れておきました)")
PAST_RE = re.compile(r"昨日|一昨日|先週|先月|以前|前回|さっき|\d+[月日]|時点")
NOT_SAVED = "すみません、これはまだ記録できていません。"


def claims_saved(text: str) -> bool:
    return any(SAVED_RE.search(l) for l in text.splitlines() if not l.lstrip().startswith("@"))


# 操作の頼み（「コントローラーオフ」）に、操作できない頭が「オフにしました」と答えた（2026-12-31）
OPERATE_RE = re.compile(r"(?:オン|オフ)(?:に)?(?:して|する)?(?:ください|ね|よ)?[。.!！]?$"
                        r"|(?:止め|とめ|消し|けし|つけ|付け|切っ|変え|下げ|上げ|開い|閉じ|切り替え|送っ|(?:再生|起動|停止|設定|送信|接続)し)て(?:ください|ね|よ)?[。.!！]?$")
DID_RE = re.compile(r"(?:(?:オン|オフ)に(?:し|なり)|止め|消し|つけ|付け|切り|変え|下げ|上げ|開き|閉じ|切り替え|送り|(?:再生|起動|停止|設定|送信|接続)(?:を)?し)(?:ておき)?ました")
NOT_DONE = "すみません、それはわたしからは操作できていません。"


def claims_did(question: str, text: str) -> bool:
    """操作を頼まれて「しました」と答えているか（質問・昔の話への答えは入れない）"""
    return bool(OPERATE_RE.search(question.strip())) and any(
        DID_RE.search(l) for l in text.splitlines() if not l.lstrip().startswith("@"))


def drop_claims(text: str, note: str = NOT_SAVED, claim: re.Pattern = SAVED_RE) -> str:
    """「記録しました」の文を、書けていないという文に置きかえる（画面の指示の行には触らない。note は1回だけ）"""
    said, out = False, []
    for line in text.split("\n"):
        if line.lstrip().startswith("@") or not claim.search(line):
            out.append(line)
            continue
        keep = []
        for s in re.findall(r"[^。]+。?", line):
            if not claim.search(s):
                keep.append(s)
            elif not said:
                said = True
                keep.append(note)
        out.append("".join(keep))
    return "\n".join(out)


_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", "uploads", "screenlog", "ray.log"}


def changed_since(roots, since: float, skip=(), limit: int = 30000) -> bool:
    """roots の中のファイルが、since（time.time()）より後に変わったか。多すぎて見きれなければ True（うそと決めつけない）"""
    skip = {str(p) for p in skip}
    seen, stack = 0, [str(r) for r in roots]
    while stack:
        d = stack.pop()
        try:
            if d not in skip and os.stat(d).st_mtime >= since:
                return True  # 足した・消した
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            seen += 1
            if seen > limit:
                return True
            if e.name in _SKIP_DIRS or e.path in skip or e.name.endswith((".log", ".pyc")) or e.name == ".DS_Store":
                continue
            try:
                if e.is_dir(follow_symlinks=False):
                    stack.append(e.path)
                elif e.stat(follow_symlinks=False).st_mtime >= since:
                    return True
            except OSError:
                continue
    return False
