"""振り分け：Gemini 無料枠 → ほかの無料枠（freetier.py）→ Claude（ローカル LLM は 2026-12-04 から既定で使わない）

段の順番は HybridBrain.STAGES（2026-12-12 に ask() を段の表に分けた）。何の話かを決める言葉のルールは route.py。
下は始めたころの方針（今の線引きは Cmd の Notes/音声連携.md「プライバシーの線引き」）：

ノート（Cmd の Notes/音声連携.md「振り分けとフォールバック」「設計の決定事項」）の方針：
- 一次受けはローカル。あいさつ・一般知識・短い返事は、外に出さずにその場で答える
- ローカルは Cmd を自分では読めないので、体調・健康の記録（体重・気分・習慣・筋トレ）は Ray が読んで渡す
  ローカルで答えられなければ Gemini に渡す（決めた線引きで、体調・健康の記録は Gemini 無料枠でよい側）
- ローカルで足りない軽い質問は Gemini の無料枠（Flash-Lite）。Cmd のデータは渡さない
- お金の詳細・仕事の機密・予定やメモ・作業・調べものは Claude。迷うものも Claude に倒す
- 調べもの（ウェブ・最新の情報）は、持ち主のデータを含まなければ Gemini に Google 検索で答えさせる
- 振り分けは、明らかなものは言葉のルール、迷うものはモデルに決めさせる（「@クロード」と返させる）
- Gemini の無料枠の上限（429）・鍵がない・止まっているときは Claude へ回す。有料枠は使わない
"""

from __future__ import annotations

import csv
import json
import os
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import facecheck, facts, hours, intent, kabu, mail, news, pcops, progress, quickweb, recall, records, replay, screenlog, script, sushida, visuals, waiting
from .brain import BRIEF_RULES, LITE_MULTI, PRESENT_ASK, PRESENT_RULES, SCREEN_LITE, Result, classify_reply
from .brain import self_dir
from .codex import CodexBrain, is_limit
from .freetier import FreeTierBrain
from .rewrite import Rewriter, tidy
from .search import SearchBrain
from .route import *  # noqa: F401,F403  言葉のルール（route.py に分けた。前と同じ名前で使えるように）
from .route import _MD_RE, _RELDAYS, _RELDAY_RE, _SENTENCE_END, _SHORT_SCENE, _WEEKDAY_RE, _last_sentence, _now, _now_text, _yen  # noqa: F401
from .route import JST, WEEKDAYS  # noqa: F401

HANDOFF = "@クロード"
SEARCH_HANDOFF = "@検索"  # 無料枠が「ウェブで今の情報を調べないと答えられない」と返す合図（検索の経路へ回す）
# 許可がいる操作（送る・再起動・消すなど）は、Codex の囲いの中ではできない。Codex では受けず Claude へ回す。
# Claude は許可のない操作を断られると、Ray が「確認です。」を足して確認待ちにする（brain.describe_denied）。どの頭脳でも同じ確認になる（2026-12-08）
NEEDS_PERMISSION_RE = re.compile(r"プッシュ(?:して|を)|push\s*して|再起動|起動し直|kickstart|launchctl|コミットして|削除して|消して|rm\s|sudo")
# Codex 自身が「許可がなくてできなかった」と答えたとき（これも答えにせず Claude へ）
CODEX_BLOCKED_RE = re.compile(r"許可(?:が|を)?(?:ない|なく|され|必要|求め)|権限(?:が)?(?:ない|なく|足り)|拒否され|書き込めませ|実行できませんでした|ネットワーク(?:に|が)?(?:つなが|接続でき)")
CLAUDE_LIMIT = "クロードが使える量の上限に達しました。お金や予定の話は、上限が戻ってから聞いてください。"

SPEAK_RULES = "持ち主のことは「オペレーター」と呼ぶ（「さん」は付けない）。答えの中で「持ち主」「けいごさん」とは言わない。話し方：言葉づかいは「です・ます」の丁寧語。タメ口や「〜わ」「〜のよ」「〜だね」のようなくだけた語尾は使わない。日本語だけ。全部で3文まで。1文は40字くらいまで。記号は「、」「。」「？」だけ。アルファベット、箇条書き、Markdown は使わない。"

# チャットでは、図・表の下の本文は補足だけ（Groq が、手順のカードと同じ手順を本文にもう一度、しかも違う中身で書いていた）
CHAT_LITE_BODY = ("必ず改行して、その下に本文を書く。本文には、図や表に書いたことをくり返さない。"
                  "図や表で足りないこと（大事な注意・理由・まとめ）だけを、1〜3行で書く")
# SCREEN_LITE の「話す文は1〜3文」（チャットでは本文の長さを決めない）
LITE_SPEECH = "必ず改行して、その下に話す文を1〜3文書く（表だけで終わらない）"
assert LITE_SPEECH in SCREEN_LITE
# チャットでも、プレゼンテーションのように図・表・カードをつける（2026-12-06：前は「@画面」を書かせなかった）
CHAT_SCREEN = ("説明・手順・比較・計算・数の推移・持ち主のデータ（予定・やること・家計・筋トレ）の答えには、プレゼンテーションのように、本文の前に「@画面 種類 {JSON}」の行を1つ（多くて2つ）書いてよい（種類と JSON の形は画面の決まりと同じ）。指示の行はチャットに図・表・カードとして出て、文字には出ない。図や表と同じ中身（同じ手順・同じ表）を本文でくり返さない。本文は図や表にない補足だけにする。あいさつ・お礼・雑談・短い答えには書かない。")
# チャットの画面（RayChat）から書いて頼まれた間は、読み上げ用の決まりの代わりに、こちらを使う（2026-12-05 決定）
CHAT_RULES = ("持ち主のことは「オペレーター」と呼ぶ（「さん」は付けない）。答えの中で「持ち主」「けいごさん」とは言わない。書き方：言葉づかいは「です・ます」の丁寧語。日本語で、チャットの画面で読みやすく答える。"
              "長さは聞かれたことに合わせてよい。画面は Markdown を表示できるので、箇条書き（- ）・番号つきの手順（1. ）・表・"
              "太字（**）・コードの囲み（```）・見出し（### ）を、読みやすくなるときだけ使ってよい。" + CHAT_SCREEN
              + "最後の行に、相手が次に聞きそうな短い質問を2〜3個、「候補：質問｜質問｜質問」の形で書いてよい（無くてもよい）。")
SPOKEN = "返事はそのまま日本語で読み上げられます。"
WRITTEN = "返事はチャットの画面に文字で出ます（読み上げません）。"
STYLE = threading.local()  # 今の作業の糸が、チャットから頼まれた分か（Assistant.chatting）


# Claude の決まり（brain.py の VOICE_PROMPT）は会話の初めに渡すので、チャットの間は頼みの頭に添える
CHAT_NOTE = ("（この頼みはチャットの画面から書かれました。今回は読み上げないので、話し方の決まりのうち文の数と記号の決まりは使わず、"
             "読みやすい日本語で答えてください。画面は Markdown を表示できるので、箇条書き・番号つきの手順・表・太字・コードの囲み・見出しを、"
             "読みやすくなるときだけ使ってよい。" + CHAT_SCREEN.replace("{", "{{").replace("}", "}}") +
             "最後の行に、相手が次に聞きそうな短い質問を2〜3個、「候補：質問｜質問｜質問」の形で書いてよい。"
             "持ち主の予定・やることが関わる話は、今日のデイリー（{daily}）と Inbox.md を読んでから答える。"
             "持ち主の好みや決めたことは Notes/Rayの覚え書き.md にある（関わる話なら読む）。「覚えて」と頼まれたら、"
             "そこの「## 覚えていること」の下に「- {date} 内容」で書き足す）\n")


UPLOADS = Path(__file__).resolve().parent / "uploads"  # iPhone・チャットから届いた写真（ui.IMAGE_DIR と同じ）
_PHOTO_RE = re.compile(r"^添付画像を確認して、質問に答えてください。画像の場所：(?P<paths>.+?)。質問：(?P<q>.*)$", re.S)


PHOTO_BUY_RE = re.compile(r"買(?:う|お|い|っ)|お得|安い|高い|どれ(?:が|に)(?:いい|する)|いる[？?]?$")
PHOTO_BUY_REFS = ("Projects/減量.md", "Projects/引越し貯金.md", "Notes/資産目標.md")
PHOTO_PROMPT = ("添付の写真を見て答える。文字（値札・ラベル）は1枚ずつ読み、商品名と値段の組を取り違えない。読めないものは読めないと書く。"
                "買い物などの判断は、レイが先に読んだ持ち主の記録（減量・貯金の目標など）に照らして、理由をつけて答える。"
                "ほかの記録が要れば Cmd のファイルを探して読む。")


def photo_ask(text: str, uploads: Path | None = None) -> tuple[list[str], str] | None:
    """「添付画像を確認して…画像の場所：…。質問：…」から（写真のパス, 質問）。届いた写真のフォルダの外のパスは渡さない"""
    m = _PHOTO_RE.match(text.strip())
    if not m:
        return None
    root = (uploads or UPLOADS).resolve()
    paths = []
    for raw in re.split(r"[、,]\s*", m.group("paths")):
        p = Path(raw.strip()).expanduser().resolve()
        if root in p.parents and p.is_file():
            paths.append(str(p))
    return (paths, m.group("q").strip()) if paths else None


def chat_note(now: datetime | None = None) -> str:
    """Claude に添えるチャットの決まり（今日のデイリーの場所と、覚え書きの場所つき）"""
    now = now or datetime.now()
    return CHAT_NOTE.format(daily=now.strftime("%Y/%m/%d/デイリー.md"), date=now.strftime("%Y-%m-%d"))


# 答えの最後の「候補：…｜…」の行（RayChat が、次に聞くことのボタンにする）
SUGGEST_START_RE = re.compile(r"(?m)^\s*(?:\*\*)?(?:候補|次の候補|次に聞くこと)(?:\*\*)?\s*[:：]")
SUGGEST_RE = re.compile(r"^\s*(?:\*\*)?(?:候補|次の候補|次に聞くこと)(?:\*\*)?\s*[:：]\s*(.+?)\s*$")


def split_suggestions(text: str) -> tuple[str, list[str]]:
    """答えの終わりの「候補：…」の行を取り出す（本文から消す）"""
    lines = (text or "").rstrip().splitlines()
    for k in range(len(lines) - 1, max(-1, len(lines) - 4), -1):  # 終わりの3行まで（空行をはさむことがある）
        m = SUGGEST_RE.match(lines[k])
        if m:
            items = [re.sub(r"^[「『]|[」』]$", "", x.strip()) for x in re.split(r"[｜|／/]", m[1])]
            items = [x[:40] for x in items if x][:3]
            return "\n".join(lines[:k] + lines[k + 1:]).strip(), items
    return text, []


# チャットで選べる頭（RayChat の「答えるモデル」）。外の無料枠を選んでも、持ち主のデータの話は渡さない
PICK_NAMES = {"auto": "おまかせ", "gemini": "Gemini", "chatgpt": "ChatGPT", "claude": "Claude"}


def chatting() -> bool:
    return bool(getattr(STYLE, "chat", False))


def speak_rules() -> str:
    return CHAT_RULES if chatting() else SPEAK_RULES


def for_chat(system: str) -> str:
    """チャットの間は「読み上げられます」を「文字で出ます」に置きかえる"""
    return system.replace(SPOKEN, WRITTEN) if chatting() else system


def screen_lite(cfg: dict, data: str = "") -> str:
    """説明や手順に画面（手順・表・図）をつける決まり。チャットでは、図・表をチャットの中に出す（話す文の数の決まりは使わない）"""
    if data or not cfg.get("ui", {}).get("enabled", True):
        return ""
    return SCREEN_LITE.replace(LITE_SPEECH, CHAT_LITE_BODY).replace(LITE_MULTI + "\n", "") if chatting() else SCREEN_LITE


def length_rules(cfg: dict, text: str) -> str:
    """答えの長さ：「手短に」なら1〜2文、ふだんの説明は何枚かのプレゼン。指示のいちばん後ろに足す"""
    if brief_ask(text):
        return BRIEF_RULES
    return PRESENT_RULES if cfg.get("ui", {}).get("enabled", True) and not chatting() else ""


def lengthen(system: str, text: str, length: str) -> tuple[str, str]:
    """長さの決まりを入れた（指示, 質問）。プレゼンのときは、ぶつかる短さの決まりを外す（残すと、そちらに従って1枚で終わる）"""
    if length != PRESENT_RULES:
        return system + length, text
    for a, b in PRESENT_SWAPS:
        system = system.replace(a, b)
    return system + length, text + PRESENT_ASK


PRESENT_SWAPS = (("全部で3文まで。", "説明は全部で8文まで。"), ("考え方の相談に、短く分かりやすく答えて", "考え方の相談に、分かりやすく答えて"),
                 ("最初の行に画面の指示を1行だけ書いて", "場面ごとに画面の指示を1行書いて"), (LITE_SPEECH, "必ず改行して、その下に話す文を書く"),
                 (LITE_MULTI + "\n", ""))


def now_line(now: datetime | None = None) -> str:
    return f"\n今は{_now_text(now)}です。"


LOCAL_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま日本語で読み上げられます。
今は{now}です。
あなたが自分で答えてよいのは、あいさつ、お礼、ひとことの雑談、日付や時刻{data_ok}だけです。
画面つきで説明するのはクロードの仕事なので、一般知識、言葉の意味、計算、翻訳、相談、何かの説明やあらすじは、答えずに「@クロード」とだけ書いてください。
次のどれかに当てはまるときは、答えずに「@クロード」とだけ書いてください。ほかには何も書かないこと。
- {data_line}
- ウェブで調べる、最新の情報、ニュース、天気、店、値段が必要
- ファイルを書く、メモを追加する、コマンドを動かす、コードを書くなど、作業が必要
- 自信がない、詳しい説明を頼まれた、または長い説明が必要
{rules}{data}"""

# 時刻は、組み立てたあとのいちばん後ろに足す（now_line）：前に置くと、1分ごとに後ろの決まりのキャッシュが効かなくなる（2026-12-31）
GEMINI_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま日本語で読み上げられます。
一般知識、公開されている情報の説明、料理や物の作り方・手順、翻訳や言い換え、考え方の相談に、短く分かりやすく答えてください。方法やレシピを聞かれただけなら作業ではないので、自分で答えること。
肉・魚・卵の加熱、薬、けが、火や電気など、体に危険がありうる話では、聞かれたこと（作り方や手順）を2文で答えてから、最後の1文だけを安全の目安にしてください。安全の話だけで終わらないこと。肉のかたまりや鶏肉なら、中心を63度で30分以上、または75度で1分以上。確かでない数字は作らないこと。
それ以外の話（飲み物の淹れ方、道具や機能の説明など）には、安全や注意の一言を足さないこと。
ウェブで今の情報を調べないと答えられないとき（店や施設の営業・改装・混み具合、最近の出来事、今の値段など）は、答えずに「@検索」とだけ書いてください。
変わることがあって、間違えると行動が変わる事実（値段・料金、期限・締め切り、営業時間、キャンペーンや制度の条件、製品の仕様、無料枠の有無など）も、覚えている知識だけで言い切らず「@検索」とだけ書いてください（公式のページで確かめてから答えるため）。
製品・サービス・会社・作品などの名前を聞かれて、確かに知っていると言えないときや、最近出たかもしれないときは、推測で説明を作らず「@検索」とだけ書いてください。
持ち主の予定、メモ、ファイル、お金などのデータが必要なとき、レイに代わりにしてほしい作業（ファイルを書く、アプリを操作するなど）のときは、答えずに「@クロード」とだけ書いてください。
レイ自身（ロゴ、画面、文字、話し方、設定）を変える頼みも、ソースコードを直す作業なので「@クロード」とだけ書いてください。できないと断ったり、あとで知らせると約束したりしないこと。
あなたには、レイの設定・モード・表示・話し方を変える力はありません。「変えました」「以後そうします」「〇〇モードにします」と言わないこと。そうした頼みは「@クロード」とだけ書いてください。
レイ自身の仕組み（タイマー、アラーム、画面、振り分けなどがどう作られているか）は、あなたは知りません。一般論で作らず「@クロード」とだけ書いてください。
聞き取りの間違いで、つながらない言葉が並んでいる（「カレー、ヤホー」など）ときは、別々の話として両方に答えないこと。いちばんありそうな意味を1つ選び「〇〇のことですか？」と短く聞き返してください。
持ち主が、自分の出来事・気持ち・ひとりごとを話したとき（「今日は〇〇を作ったよ」「疲れたな」「いい天気だったな」）は、雑談です。その中身に触れて、ひとことの感想か共感を返し、話が続くように軽い質問を1つ添えてください（全部で2文まで）。「何についてですか」と聞き返したり、「画面に出しました」と言ったりしないこと。
「どうぞ、お話しください」は、「喋っていい？」「話していい？」「ちょっと聞いて」のように、中身の話がまだ何も無い合図だけのときに使う。何か出来事や気持ちが入っている話には、決して使わないこと。
ただし「ブロッコリーの栄養を表にして」「カレーの作り方を図で」のように、答えを表や図で見せてほしいという頼みは、レイを変える頼みではありません。一般知識なら自分で答えてください。
{rules}{data}"""

assert all(a in SPEAK_RULES + GEMINI_PROMPT + SCREEN_LITE for a, _ in PRESENT_SWAPS)  # 言い回しを変えたら、ここも直す

GEMINI_SEARCH_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま日本語で読み上げられます。
今は{now}です。
グーグル検索で調べて、分かったことの要点だけを答えてください。出典の名前は言ってよいが、URL は書かない。
公式サイト・運営元・メーカー・役所など、その事の持ち主のページで確かめてから答えてください。金額・期限・日付・営業時間・条件は、公式のページにあるときだけ言い切り、無ければ「公式のページでは確かめられませんでした」と添えてください。ページどうしで食い違うときは、公式と日付の新しいほうを正とします。
持ち主の予定、メモ、ファイル、お金などのデータが必要なとき、ファイルの編集などの作業が必要なときは、答えずに「@クロード」とだけ書いてください。
{rules}"""

SCENE_WAIT_MAX = 6000  # 閉じない JSON を待つのはここまで（それより長ければ1行目で切る）


def _scene_cut(lead: str, final: bool = False) -> int | None:
    """「@画面 種類 {…」の指示がどこ（改行の位置）で終わるか。JSON が次の行に続くときは、閉じた行の終わりまで。
    何行にも分けた JSON は1行につなぐ（呼んだ側は lead[:返した位置] を指示の行として使う）。まだ閉じていなければ None"""
    first = lead.index("\n")
    brace = lead.find("{", 0, first + 1)
    if brace < 0:
        return first
    head = re.sub(r'"(?:[^"\\]|\\.)*"', "", lead[brace:first]).rstrip()
    if head.endswith("}") and sum(map(head.count, "}]")) >= sum(map(head.count, "{[")):
        return first  # 括弧が多い（「]]]}」）：もう閉じている。続きを待つと、あとの話す文と場面まで飲み込む（2026-12-31）
    pos = first
    while True:
        try:
            json.JSONDecoder().raw_decode(lead[brace:pos].replace("\n", " "))
            return pos
        except json.JSONDecodeError:
            pass
        nxt = lead.find("\n", pos + 1)
        if nxt < 0:
            return first if (final or len(lead) > SCENE_WAIT_MAX) else None
        pos = nxt


def _scene_tail(line: str) -> tuple[str, str]:
    """「@画面 種類 {JSON}話す文」（改行を忘れた。Groq に多い）→（指示, 話す文）。
    JSON が書き崩れて読めなければ、指示は捨てて（空）、最後の括弧のあとの話す文だけ残す（2026-12-31：空の表と「画面に出しました」だけになった）"""
    from .scenes import DIRECTIVE_RE, loads_loose
    brace = line.find("{")
    try:
        end = brace + json.JSONDecoder().raw_decode(line[brace:])[1] if brace >= 0 else len(line)
    except json.JSONDecodeError:
        m = DIRECTIVE_RE.match(line)
        if m and loads_loose(m[2] or ""):
            return line, ""  # 括弧の数ずれだけ：画面の側で直して読める
        print("（画面の指示が書き崩れていたので、その画面は出しません）")
        return "", re.sub(r"^.*[}\]]", "", line).strip() if re.search(r"[}\]]", line) else ""
    tail = line[end:].strip()
    return (line[:end], tail) if re.match(r"[^\W_]", tail) else (line, "")


class _Sentences:
    """流れてくる文字を文に区切って話す。最初の文の前に「@クロード」が来たら、他に回す合図"""

    def __init__(self, on_text: Callable[[str], None], title: str = ""):
        self.on_text = on_text
        self.title = title  # 言葉の説明（route.explain_title）：画面の指示が無ければ、1文目を要点の画面にする
        self.spoken: list[str] = []
        self.breaks: list[str] = []  # その文のあとの区切り（空白・改行・空行）（チャットの箇条書き・表を、つなぎ直すときに崩さない）
        self.buf = ""
        self.scene: str | None = None  # 「@画面」の行。次の文と一緒に渡す（場面に話す文がつくように）
        self.wants_search = False  # 「@検索」と返した（今の情報を調べないと答えられない）

    def feed(self, piece: str) -> str:
        """go（続ける）／handoff（まだ何も話していない。他に回す）／stop（ここで打ち切る）"""
        self.buf += piece
        if not self.spoken and HANDOFF in self.buf.replace(" ", ""):
            return "handoff"
        if not self.spoken and SEARCH_HANDOFF in self.buf.replace(" ", ""):
            self.wants_search = True
            return "handoff"
        while True:
            lead = self.buf.lstrip()
            m = _SHORT_SCENE.match(lead)
            if m:
                lead = self.buf = f"{SCENE_MARK} {m.group(1)} " + lead[m.end():]
            elif (len(lead) < 12 and lead[:1] in "@＠" and not HANDOFF.startswith(lead.replace(" ", "")[:5])
                  and not SEARCH_HANDOFF.startswith(lead.replace(" ", "")[:3])):
                return "go"  # 「@dia」のように、まだ途中まで。何の指示か分かるまで待つ
            if lead.startswith(SCENE_MARK):
                # 画面の指示の行：JSON の中の「。」で切らないよう、行の終わりまで待つ
                if "\n" not in lead:
                    return "go"
                cut = _scene_cut(lead)
                if cut is None:
                    return "go"  # JSON を何行にも分けて書いた（Gemini）：閉じるまで待つ（2026-12-22：残りが声に出ていた）
                line, self.buf = lead[:cut].replace("\n", " "), lead[cut + 1:]
                self._flush_scene()
                self.scene, tail = _scene_tail(line.strip())
                if tail:
                    self.buf = f"{tail}\n{self.buf}"
                continue
            m = _SENTENCE_END.search(self.buf)
            if not m:
                return "go"
            sentence, self.buf = self.buf[:m.end()], self.buf[m.end():]
            r = self._emit(sentence)
            if r != "go":
                return r
        return "go"

    def finish(self) -> str:
        lead = self.buf.lstrip()
        m = _SHORT_SCENE.match(lead)
        if m:
            lead = f"{SCENE_MARK} {m.group(1)} " + lead[m.end():]
        if lead.startswith(SCENE_MARK):
            cut = _scene_cut(lead + "\n", final=True)
            self._flush_scene()
            self.scene, tail = _scene_tail(lead[:cut].replace("\n", " ").strip())
            lead = "\n".join(x for x in (tail, lead[cut + 1:]) if x)
        broken = lead.strip() == "" and self.scene == ""
        r = self._emit(lead)
        self.buf = ""
        if r == "go" and not self.spoken and broken:
            return "handoff"  # 画面の指示が書き崩れ、話す文も無い：答えになっていないので、ほかに回す
        if r == "go" and not self.spoken and self.scene:
            # 画面の指示だけで、話す文が無い（Groq に多い）：題から一言つけて、答えたことにする
            for s in _SENTENCE_END.sub(lambda m: m[0] + "\0", scene_line(self.scene)).split("\0"):
                r = self._emit(s) if r == "go" else r
        self._flush_scene()
        return r

    def _flush_scene(self) -> None:
        """話す文のつかなかった画面の指示も、画面だけは出す"""
        if self.scene:
            self.on_text(self.scene)
            self.scene = None

    def _emit(self, sentence: str) -> str:
        s = sentence.strip()
        if not s:
            if self.breaks and "\n" in sentence:  # 空の行：前の文のあとを空行にする（段落・表の前）
                self.breaks[-1] = "\n\n" if self.breaks[-1] == "\n" or sentence.count("\n") > 1 else "\n"
            return "go"
        if "@" in s:
            return "stop" if self.spoken else "handoff"
        lead = sentence[:len(sentence) - len(sentence.lstrip())]
        if self.breaks and "\n" in lead:
            self.breaks[-1] = "\n\n" if (self.breaks[-1] + lead).count("\n") > 1 else "\n"
        self.spoken.append(s)
        self.breaks.append("\n" if sentence.endswith("\n") else " ")
        if self.title and not self.scene and len(self.spoken) == 1 and not s.endswith(("？", "?")):
            self.scene = f"{SCENE_MARK} text " + json.dumps({"title": self.title, "body": s}, ensure_ascii=False)
        if self.scene:
            s, self.scene = f"{self.scene}\n{s}", None
        self.on_text(s)
        return "go"

    @property
    def answer(self) -> str | None:
        # 改行のあった所は改行でつなぐ（前は空白でつないでいて、チャットの箇条書きや表が1行につぶれていた）
        out = ""
        for i, s in enumerate(self.spoken):
            out += s if not i else self.breaks[i - 1] + s
        return out or None


def _read_stream(resp, out: _Sentences, piece_of: Callable[[str], str | None], who: str) -> str | None:
    """流れを最後まで（または打ち切りまで）読む。他に回すときは None"""
    r = "go"
    try:
        with resp:
            for raw in resp:
                line = raw.decode() if isinstance(raw, bytes) else raw
                piece = piece_of(line)
                if piece is None:  # 終わりの合図
                    break
                r = out.feed(piece)
                if r != "go":
                    break
        if r == "go":
            r = out.finish()
        return None if r == "handoff" else out.answer
    except Exception as e:  # 割り込みで閉じたときも、ここに来る
        if not out.spoken:
            print(f"{who}の返事が止まりました：{e}")
        return out.answer


class _Cancelable:
    def __init__(self):
        self.lock = threading.Lock()
        self.resp = None

    def _hold(self, resp) -> None:
        with self.lock:
            self.resp = resp

    def cancel(self) -> None:
        with self.lock:
            if self.resp is not None:
                try:
                    self.resp.close()
                except OSError:
                    pass


# ---------------------------------------------------------------- ローカル（Ollama）

class LocalBrain(_Cancelable):
    """Ollama の /api/chat を流しで読み、文ができるたびに返す"""

    def __init__(self, cfg: dict, urlopen=urllib.request.urlopen, clock=time.monotonic):
        super().__init__()
        self.c = cfg["local"]
        self.urlopen = urlopen
        self.clock = clock
        self.down_until = -1e9   # つながらなかったら、しばらく試さない
        self.warming = threading.Lock()

    def _url(self, path: str) -> str:
        return self.c["url"].rstrip("/") + path

    def _post(self, path: str, body: dict, timeout: float):
        req = urllib.request.Request(self._url(path), json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        return self.urlopen(req, timeout=timeout)

    def loaded(self) -> bool:
        """モデルがメモリに載っているか（載っていなければ、最初の返事に30秒ほどかかる）"""
        if self.clock() < self.down_until:
            return False
        try:
            with self.urlopen(self._url("/api/ps"), timeout=1) as r:
                names = [m.get("name") for m in json.loads(r.read()).get("models", [])]
        except (OSError, ValueError):
            self.down_until = self.clock() + 30
            return False
        model = self.c["model"]
        return any(n == model or n == f"{model}:latest" for n in names)

    def warm(self, block: bool = False) -> None:
        """モデルを読み込んでおく（起動したとき・載っていなかったとき）"""
        def work():
            # 裏で読み込み中なら、block のときは終わるのを待つ（そうでなければ任せる）
            if not self.warming.acquire(blocking=block):
                return
            try:
                with self._post("/api/generate", {"model": self.c["model"], "prompt": "",
                                                  "keep_alive": self.c["keep_alive"]}, timeout=300) as r:
                    r.read()
            except OSError as e:
                print(f"ローカル LLM を読み込めませんでした（Gemini か Claude で答えます）：{e}")
                self.down_until = self.clock() + 30
            finally:
                self.warming.release()

        if block:
            work()
        else:
            threading.Thread(target=work, daemon=True).start()

    def unload(self) -> None:
        """メモリから外す（Ray を止めるとき）"""
        try:
            with self._post("/api/generate", {"model": self.c["model"], "keep_alive": 0}, timeout=5) as r:
                r.read()
        except OSError:
            pass

    def ask(self, history: list[tuple[str, str]], text: str, on_text: Callable[[str], None],
            data: str = "") -> str | None:
        """答えた文をつないで返す。他に回すべきときは None（まだ何も話していない）"""
        system = LOCAL_PROMPT.format(
            now=_now_text(), rules=SPEAK_RULES,
            data_ok="、下にある持ち主の記録についての質問" if data else "",
            data_line=("下の記録に無い、持ち主のほかのデータが必要" if data else
                       "持ち主のファイル、予定、やること、家計、体重、筋トレ、メモ、デイリーなど、持ち主のデータが必要"),
            data=f"\n持ち主の記録（Ray が読んだもの。これを元に答える。無いことは無いと言う）：\n{data}" if data else "",
        )
        messages = [{"role": "system", "content": system}]
        for q, a in history[-self.c["history"]:]:
            messages += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        messages.append({"role": "user", "content": text})
        return self._chat(messages, on_text, self.c["model"], self.c["timeout"], self.c["keep_alive"])

    def _chat(self, messages: list[dict], on_text: Callable[[str], None], model: str, timeout: float,
              keep_alive) -> str | None:
        body = {"model": model, "stream": True, "keep_alive": keep_alive,
                "messages": messages, "options": {"temperature": self.c["temperature"], "num_ctx": self.c["num_ctx"]}}
        try:
            resp = self._post("/api/chat", body, timeout=timeout)
        except (OSError, ValueError) as e:
            print(f"ローカル LLM につながりません：{e}")
            self.down_until = self.clock() + 30
            return None
        self._hold(resp)

        def piece_of(line: str) -> str | None:
            if not line.strip():
                return ""
            ev = json.loads(line)
            return None if ev.get("done") and not ev.get("message", {}).get("content") else \
                ev.get("message", {}).get("content", "")

        try:
            return _read_stream(resp, _Sentences(on_text), piece_of, "ローカル LLM ")
        finally:
            self._hold(None)


# ---------------------------------------------------------------- Gemini 無料枠

def handoff_reason(raw: str, finish: str) -> str:
    """Gemini が答えなかった理由（ログ用）"""
    text = " ".join(raw.split())
    if HANDOFF in text.replace(" ", ""):
        return "自分では無理と返した"
    if SEARCH_HANDOFF in text.replace(" ", ""):
        return "調べないと答えられないと返した"
    if not text:
        return f"返事が空（{finish or '理由なし'}）"
    return f"読めない返事（{finish or '理由なし'}）{text[:60]}"


class GeminiBrain(_Cancelable):
    """Gemini API（無料枠のみ）。上限に当たったら、次のリセット（日本時間17時）まで使わない"""

    API = "https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"

    def __init__(self, cfg: dict, urlopen=urllib.request.urlopen, now=lambda: datetime.now(JST),
                 env: dict | None = None, store: Path | None = None):
        super().__init__()
        self.cfg = cfg
        self.c = cfg["gemini"]
        self.store = store       # 使った回数を残すファイル（Ray を起動し直しても数え直さない）
        self.last_usage: dict | None = None  # 最後の返事で使ったトークン（promptcheck.py で見る）
        self.urlopen = urlopen
        self.now = now
        env = os.environ if env is None else env
        self.key = self.c.get("api_key") or env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY") or ""
        self.day = None          # 枠の「日」（日本時間17時で切り替わる）
        self.count = 0
        self.search_count = 0    # そのうち検索つき（別の枠）
        self.exhausted_day = None
        self.search_exhausted_day = None  # 検索つきだけ上限に当たった日（ふつうの質問は使える）
        self._load()

    def _load(self) -> None:
        if not (self.store and self.store.exists()):
            return
        try:
            d = json.loads(self.store.read_text())
            day = datetime.fromisoformat(d["day"]).date()
        except (OSError, ValueError, KeyError, TypeError):
            return
        if day == self._quota_day():
            self.day, self.count = day, int(d.get("count", 0))
            self.search_count = int(d.get("search_count", 0))
            self.exhausted_day = day if d.get("exhausted") else None
            self.search_exhausted_day = day if d.get("search_exhausted") else None

    def _save(self) -> None:
        if not (self.store and self.day):
            return
        try:
            self.store.write_text(json.dumps({"day": self.day.isoformat(), "count": self.count,
                                              "search_count": self.search_count,
                                              "exhausted": self.exhausted_day == self.day,
                                              "search_exhausted": self.search_exhausted_day == self.day}))
        except OSError:
            pass

    def _quota_day(self):
        return (_now(self.now()) - timedelta(hours=self.c["reset_hour"])).date()

    def available(self) -> bool:
        if not (self.c["enabled"] and self.key):
            return False
        day = self._quota_day()
        if day != self.day:
            self.day, self.count, self.search_count = day, 0, 0
        return self.exhausted_day != day and self.count < self.c["daily_limit"]

    def search_available(self) -> bool:
        limit = self.c.get("search_daily_limit", 0)
        return (self.c["search"] and self.search_exhausted_day != self._quota_day()
                and not (limit and self.search_count >= limit))

    def ask(self, history: list[tuple[str, str]], text: str, on_text: Callable[[str], None],
            search: bool = False, data: str = "") -> str | None:
        self._load()  # 別に動いている Ray（iPhone 用）が使った分も数える
        if not self.available() or (search and not self.search_available()):
            return None
        progress.step("Gemini でウェブを調べています" if search else "Gemini に聞いています")
        self.count += 1
        if search:
            self.search_count += 1
        self._save()
        contents = []
        for q, a in history[-self.c["history"]:]:
            contents += [{"role": "user", "parts": [{"text": q}]}, {"role": "model", "parts": [{"text": a}]}]
        contents.append({"role": "user", "parts": [{"text": text}]})
        if search:
            system = GEMINI_SEARCH_PROMPT.format(now=_now_text(self.now()), rules=speak_rules())
        else:
            system = GEMINI_PROMPT.format(rules=speak_rules(), data=(
                f"\n持ち主の体調・健康の記録（これを元に答える。聞かれた期間だけの話をする。数は書いてあるものをそのまま使い、自分で計算しない。無いことは無いと言う）：\n{data}" if data else ""))
            system += screen_lite(self.cfg, data)  # 説明や手順には、画面（手順・表・図）をつける
            if not data:
                system, ask = lengthen(system, text, length_rules(self.cfg, text))
                contents[-1] = {"role": "user", "parts": [{"text": ask}]}
            system += now_line(self.now())
        return self._run(for_chat(system), contents, on_text, search)

    def spend(self, model: str = "") -> bool:
        """ほかの係（カメラモードの枠の取り直し）が、同じ無料枠を1回使う。枠が残っていなければ False。
        model が Ray の Gemini と別のモデルなら、別の枠なので数えない"""
        if model and model != self.c.get("model"):
            return True
        self._load()  # 別に動いている Ray が使った分も入れる
        if not self.available():
            return False
        self.count += 1
        self._save()
        return True

    def hit_limit(self) -> None:
        """ほかの係が 429（上限）を受けた。日本時間17時まで、ふつうの質問も Claude に回す"""
        print("Gemini の無料枠の上限に当たりました（日本時間17時まで Claude に回します）")
        self.exhausted_day = self._quota_day()
        self._save()

    def summarize(self, system: str, history: list[tuple[str, str]], text: str,
                  on_text: Callable[[str], None]) -> str | None:
        """検索結果の要約（search.py の受け皿）。Google 検索は使わない（検索の枠を減らさない）"""
        self._load()
        if not self.available():
            return None
        self.count += 1
        self._save()
        contents = []
        for q, a in history[-self.c["history"]:]:
            contents += [{"role": "user", "parts": [{"text": q}]}, {"role": "model", "parts": [{"text": a}]}]
        contents.append({"role": "user", "parts": [{"text": text}]})
        return self._run(system, contents, on_text, search=False)

    def _run(self, system: str, contents: list[dict], on_text: Callable[[str], None], search: bool) -> str | None:
        self.last = "error"  # 終わり方：ok／handoff（自分では無理と「@クロード」を返した）／error
        self.wants_search = False  # handoff のうち「@検索」（今の情報を調べないと答えられない）
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": contents,
                "generationConfig": {"temperature": self.c["temperature"], "maxOutputTokens": 2048}}
        if search:
            body["tools"] = [{"google_search": {}}]  # グーグル検索で裏づけて答える
        req = urllib.request.Request(self.API.format(model=self.c["model"]), json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "x-goog-api-key": self.key})
        try:
            resp = self.urlopen(req, timeout=self.c["timeout"])
        except urllib.error.HTTPError as e:
            if e.code == 429 and search:
                # 検索つき（Google 検索での裏づけ）は、ふつうの質問と別の枠。ふつうの質問はそのまま使う
                print("Gemini の検索つきの無料枠の上限に当たりました（日本時間17時まで、調べものは Claude に回します）")
                self.search_exhausted_day = self._quota_day()
                self._save()
            elif e.code == 429:
                print("Gemini の無料枠の上限に当たりました（日本時間17時まで Claude に回します）")
                self.exhausted_day = self._quota_day()
                self._save()
            else:
                print(f"Gemini がエラーを返しました（{e.code}）")
            return None
        except (OSError, ValueError) as e:
            print(f"Gemini につながりません：{e}")
            return None
        self._hold(resp)
        sources: list[dict] = []
        self.last_usage = None
        raw, finish = "", ""  # 回した理由をログに残すため

        def piece_of(line: str) -> str:
            nonlocal raw, finish
            if not line.startswith("data:"):
                return ""
            ev = json.loads(line[5:])
            if ev.get("usageMetadata"):
                m = ev["usageMetadata"]  # 流れの最後の分が、合計の量
                self.last_usage = {"input": m.get("promptTokenCount", 0), "output": m.get("candidatesTokenCount", 0),
                                   "thinking": m.get("thoughtsTokenCount", 0), "system_chars": len(system)}
            cand = (ev.get("candidates") or [{}])[0]
            for ch in cand.get("groundingMetadata", {}).get("groundingChunks", []):
                web = ch.get("web") or {}
                if web.get("uri") and all(s["url"] != web["uri"] for s in sources):
                    title = web.get("title") or "出典"
                    sources.append({"title": title, "url": web["uri"], "site": title})
            finish = cand.get("finishReason") or (ev.get("promptFeedback") or {}).get("blockReason") or finish
            parts = cand.get("content", {}).get("parts", [])
            piece = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            raw += piece
            return piece

        out = _Sentences(on_text)
        try:
            answer = _read_stream(resp, out, piece_of, "Gemini ")
        finally:
            self._hold(None)
        self.wants_search = out.wants_search
        if answer and sources:
            # 調べたページの一覧を画面に出す（読み上げはしない）
            on_text(panel_line("sources", {"items": sources[: self.c["max_sources"]]}))
        if not answer:
            print(f"（Gemini が答えずに回しました：{handoff_reason(raw, finish)}）")
        self.last = "ok" if answer else ("handoff" if answer is None else "error")
        return answer


# ---------------------------------------------------------------- 振り分け

@dataclass
class Turn:
    """1回の頼みの、振り分けのための状態（HybridBrain.ask の段から段へ渡す）"""
    text: str
    on_text: Callable[[str], None]
    confirmed: bool = False
    everything: list = field(default_factory=list)   # 全部のやり取り（Claude・Cmd の Codex に渡す）
    outside_ok: list = field(default_factory=list)   # 外の段に渡してよいやり取り
    private: bool = False   # 持ち主の話かもしれない（学習しうる外の段に渡さない）
    mine: bool = False      # 自分・身近な人などの話（ブラウザの速い段にも渡さない）
    pick: str = ""          # チャットで選んだ頭
    past: list = field(default_factory=list)  # 「先ほどの話」で読み直した会話
    screen: list = field(default_factory=list)  # 「さっき見てたやつ」で探した画面のログの断片（作業レーンにだけ渡す）
    screen_asked: bool = False  # 画面のことを聞いている（机の Ray で、共同操作モードが動いているとき）
    screen_chat: bool = False  # 画面の横の窓（RayIsland）のチャットから書いた頼み（画面と関係なければ画面に触れない）
    screen_note: str = ""  # 「今何の画面？」のときの、記録係のいまの様子
    reply: bool = False     # Claude に回すと決まった（話の続き・添付画像など）
    tried_cmd: bool = False  # Codex（Cmd）をもう試した
    search_log: dict | None = None  # 調べものなら、使った検索の経路（ログ用）
    pick_intent: dict = field(default_factory=dict)  # 段階2：ルールで決まらず、モデルの当てで振り分けた（intent.pickup）
    cut_by: str = "local"   # 止められたときに、だれの番だったか
    reading: tuple | None = None  # Ray が Cmd から先に読んだもの（_cmd_reading）。学習に使わない段と Codex で使い回す
    talked: bool = False  # 悩み・身近な人の話として、学習しない段にもう聞いた
    handed: bool = False  # 外の無料枠が「@クロード」（持ち主のデータか作業が要る）と返した
    heard: str = ""  # 動画の URL：音声を Mac で文字にしたもの（Codex がだめなら Claude にも渡す）


# 「じっくり考えて」：はじめから深いほうに、考える量を増やして聞く
DEEP_THINK_RE = re.compile(r"じっくり|(?:深く|よく|ちゃんと|しっかり|本気で|真剣に)考え|徹底的|熟考|深い(?:時|とき)?(?:モード|ほう|方)で")
LIGHT_TURNS, LIGHT_CHARS = 4, 800  # 軽い Claude に渡すやり取りの数と、1つの長さ

SEARCH_LATER = "調べておきますね。わかったら知らせます。"


class _Job:
    """裏の調べもの1件：待っている間に終わったか（done）、待つのをやめて知らせに回したか（late）"""

    def __init__(self):
        self.lock = threading.Lock()
        self.done = threading.Event()
        self.late = False
        self.result: tuple = (None, "", [], {})


class HybridBrain:
    """Brain と同じ形（ask / cancel）。会話の番号は自分で持ち、Claude のセッションは中で対応づける"""

    def __init__(self, cfg: dict, claude, local: LocalBrain | None = None, gemini: GeminiBrain | None = None,
                 rewriter: Rewriter | None = None, search: SearchBrain | None = None, codex=None,
                 free: FreeTierBrain | None = None, clock=time.monotonic):
        self.cfg = cfg
        self.claude = claude
        # コードの係と、Claude が上限のときの受け皿（codex.py）
        self.use_codex = cfg.get("codex", {}).get("enabled", False) and self_dir(cfg) is not None
        # Cmd の作業・持ち主のデータの話も、Claude より先に Codex が Cmd で受ける（2026-12-04 決定。Claude は最終手段）
        self.use_codex_cmd = cfg.get("codex", {}).get("enabled", False) and cfg.get("codex", {}).get("cmd", True)
        self.wants_search = False  # 無料枠が「@検索」と返した（_outside が決める）
        self.codex = codex or CodexBrain(cfg)
        self.clock = clock
        self.claude_limited_at: float | None = None  # Claude が上限を返した時刻。しばらくは Claude を起こさない
        self.codex_limited_at: float | None = None   # Codex が上限を返した時刻。しばらくは Codex を起こさない
        self.use_local = cfg["local"]["enabled"]
        self.local = local or LocalBrain(cfg)
        self.gemini = gemini or GeminiBrain(cfg)
        # 無料枠の多段（freetier.py）：Gemini のあとに Groq などを順に試す。声の即答は合わせて voice_max_tiers 段まで
        self.free = free or FreeTierBrain(cfg)
        # Claude に回す前の、ローカルでのプロンプト変換（rewrite.py。長い発話・長い履歴のときだけ）
        self.rewriter = rewriter or Rewriter(cfg, urlopen=self.local.urlopen)
        # 検索の受け皿（search.py）：検索 API → Gemini 無料枠で要約 → だめなら Claude
        self.search = search or SearchBrain(cfg, self.gemini, backup=self.free)
        self.conv: str | None = None
        self.claude_session: str | None = None
        self.last_light = False  # 直前に答えた Claude が軽いほうか（続きの話を、どちらが受けるか）
        self.history: list[tuple[str, str, str]] = []  # (質問, 答え, 答えた頭脳)
        self.unseen: list[tuple[str, str]] = []         # Claude がまだ知らない、ほかで答えたやり取り
        self.cut = threading.Event()
        self.explained: set[str] = set()  # 速い段が答えた、一般的な説明の質問（_stage_explain）
        self.decks = replay.Store(cfg)  # 前に作った説明のプレゼン（replay.py）
        self.replayed: tuple[str, str] | None = None  # 直前に出した・とっておいたプレゼンの（質問, 見出し）。「作り直して」用
        self.pick = ""       # チャットで選んだ頭（auto・groq などの無料枠の名前・gemini・claude）。Assistant.chatting が入れる
        self.pick_note = ""  # 選んだ頭で答えなかった理由（チャットの吹き出しの下に出す）
        self.last_intent: dict = {}  # 直前の頼みで、モデルの当てで振り分けたか（記録に intent_pick として残す）
        # 調べものを裏で（2026-12-21）：声の調べものは「調べておきますね」とすぐ返し、終わったら on_report で知らせる
        # on_report(質問, 画面の指示つきの答え, 読み上げの答え, 答えた頭) は Assistant が入れる。None なら、これまでどおりその場で調べる
        self.on_report: Callable[[str, str, str, str], None] | None = None
        self.bg_lock = threading.Lock()  # 裏の調べものは1つずつ（無料枠・検索の枠を同時に使わない）
        self.bg_brains: Callable[[], tuple] | None = None  # テスト用：裏で使う（検索, Gemini, Claude）を作る

    def conv_state(self) -> dict:
        """会話の続き（RayChat のチャットごとに入れかえる）"""
        return {"conv": self.conv, "claude_session": self.claude_session,
                "history": [list(h) for h in self.history], "unseen": [list(u) for u in self.unseen]}

    def set_conv_state(self, d: dict) -> None:
        self.conv, self.claude_session = d.get("conv"), d.get("claude_session")
        self.history = [tuple(h) for h in d.get("history", []) if len(h) == 3]
        self.unseen = [tuple(u) for u in d.get("unseen", []) if len(u) == 2]

    def choices(self) -> list[dict]:
        """チャットで選べる頭。おまかせ・速い無料枠（free.first）・Gemini・ChatGPT（Cmd の Codex）・Claude。使えないものは ready=False"""
        out = [{"id": "auto", "name": PICK_NAMES["auto"], "ready": True}]
        ready = {t["name"] for t in self.free.available()}
        for name in list(self.free.c.get("first") or [])[:1]:
            out.append({"id": name, "name": name.capitalize() if name.islower() else name, "ready": name in ready})
        out.append({"id": "gemini", "name": "Gemini", "ready": bool(self.gemini.available())})
        # ChatGPT：ChatGPT のアカウントで動く Codex（Cmd で作業）。学習をオフにしてあるので、持ち主のデータの話も渡す（2026-12-12）
        out.append({"id": "chatgpt", "name": PICK_NAMES["chatgpt"], "ready": self._codex_cmd_ready()})
        out.append({"id": "claude", "name": "Claude", "ready": True})
        return out

    def _picked(self, text: str, outside_ok: list[tuple[str, str]], on_text: Callable[[str], None]) -> Result | None:
        """チャットで外の頭（無料枠・Gemini）を選んだとき。持ち主のデータの話は渡さず、いつもの振り分けに戻す"""
        pick = self.pick
        name = PICK_NAMES.get(pick) or (pick.capitalize() if pick.islower() else pick)
        safe_talk = pick in self.free.no_training() and owner_talk_only(text, self.cfg["cmd_dir"])
        if (needs_claude(text) or (maybe_owner(text, self.cfg["cmd_dir"]) and not safe_talk) or needs_search(text)
                or self.last_intent.get("do") in ("mine", "private")  # 段階2：モデルがお金・予定などの話と当てた
                or text.startswith("添付画像") or recall.wants(text) or continues_claude(self.history, text)):
            self.pick_note = f"持ち主の記録や調べものが要る話なので、{name}ではなく、いつもの振り分けで答えました"
            return None
        if pick == "gemini":
            answer = self.gemini.ask(outside_ok, text, on_text) if self.gemini.available() else None
            by = "gemini"
        else:
            answer = self.free.ask(outside_ok, text, on_text, max_tiers=1, cut=self.cut, only=[pick],
                                   timeout=self.cfg.get("free", {}).get("chat_timeout", 10))
            by = self.free.last_by
        if answer and by:
            return self._done(text, answer, by)
        if not self.cut.is_set():
            self.pick_note = f"{name}が使えなかったので、いつもの振り分けで答えました"
        return None

    def warm(self, block: bool = False) -> None:
        if self.use_local:
            self.local.warm(block=block)

    def close(self) -> None:
        if self.use_local:
            self.local.unload()

    def _outside(self, history: list[tuple[str, str]], text: str, on_text: Callable[[str], None],
                 data: str = "") -> Result | None:
        """free.first の段（Groq）→ Gemini 無料枠 → ほかの無料枠。合わせて voice_max_tiers 段まで。だめなら None（Claude へ）"""
        budget = self.cfg.get("free", {}).get("voice_max_tiers", 2)
        timeout = None
        self.wants_search = False  # 無料枠が「@検索」と返したか（呼んだ側が検索の経路を試す）
        if chatting():  # チャットは少し待てるので、無料枠をぜんぶ試してから Claude へ（Claude を使う回数を減らす）
            budget = len(self.free.tiers()) + 1
            timeout = self.cfg.get("free", {}).get("chat_timeout", 10)
        first = list(self.free.c.get("first") or [])
        if first and budget > 0:
            # 速い段（Groq）を Gemini より先に。答えなければ、いつもの順（Gemini → 残りの段）
            answer = self.free.ask(self._first_history(history), text, on_text, max_tiers=1, data=data, cut=self.cut, only=first, timeout=timeout,
                                   **self._facts(text, data))
            if answer and self.free.last_by and invented_amount(text, answer):
                return None  # 聞かれていない金額を作って答えた：Claude へ
            if answer and self.free.last_by:
                return self._done(text, answer, self.free.last_by)
            if self.free.tried:
                budget -= 1
                if self.free.handed_off() and not self.free.c.get("after_handoff", False):
                    self.wants_search = self.free.wants_search
                    return None  # 自分では無理と返した：Gemini でも同じなので Claude へ
            if self.cut.is_set():
                return None
        if self.gemini.available() and budget > 0:
            budget -= 1
            answer = self.gemini.ask(history, text, on_text, data=data)
            if answer and invented_amount(text, answer):
                return None  # 聞かれていない金額を作って答えた：Claude へ
            if answer:
                return self._done(text, answer, "gemini")
            if getattr(self.gemini, "last", "") == "handoff" and not self.free.c.get("after_handoff", False):
                self.wants_search = getattr(self.gemini, "wants_search", False)
                return None  # 自分では無理（持ち主のデータ・作業がいる）と返した：ほかの無料枠でも同じなので Claude へ
        if self.cut.is_set() or budget <= 0:
            return None
        answer = self.free.ask(history, text, on_text, max_tiers=budget, data=data, cut=self.cut, skip=first, timeout=timeout)
        if answer and self.free.last_by and invented_amount(text, answer):
            return None  # 聞かれていない金額を作って答えた：Claude へ
        if answer and self.free.last_by:
            return self._done(text, answer, self.free.last_by)
        return None

    def _private_outside(self, history: list[tuple[str, str]], text: str, on_text: Callable[[str], None]) -> Result | None:
        """持ち主の話（データは要らないもの）を、学習しない段（no_training）にだけ聞く。だめなら None（Codex・Claude へ）
        Gemini（無料枠は学習に使う）と、学習しうる段・検索には渡さない。「@検索」と返しても検索には回さない"""
        safe = self.free.no_training()
        budget = len(safe) if chatting() else self.cfg.get("free", {}).get("voice_max_tiers", 2)
        timeout = self.cfg.get("free", {}).get("chat_timeout", 10) if chatting() else None
        answer = self.free.ask(history, text, on_text, max_tiers=budget, cut=self.cut, only=safe, timeout=timeout, screen=True)
        self.wants_search = False
        if answer and self.free.last_by and not invented_amount(text, answer):
            print(f"（持ち主の話なので、学習しない段（{self.free.last_by}）だけに聞きました）")
            return self._done(text, answer, self.free.last_by)
        return None

    def _search(self, text: str, history: list[tuple[str, str]], on_text: Callable[[str], None]) -> tuple[Result | None, dict]:
        """調べもの：検索 API → Gemini 無料枠で要約（止まっていれば Cloudflare）。要約できなければ Claude
        深い検索も検索 API から（Gemini の検索つきは無料枠で断られるようになった。2026-12-21）。
        検索 API が使えないときだけ Gemini の検索。だめなら Claude（WebSearch）"""
        deep = needs_deep_search(text)
        if (self.cfg.get("news") or {}).get("voice") and news.is_plain_news_ask(text):
            # 「ニュース教えて」：RSS から、重要な一般ニュース → 選んだ用語・別の出どころの知らせの順に話す（検索 API を使わない）
            try:
                parts = news.voice_scenes(Path(self.cfg["cmd_dir"]).expanduser())
            except Exception as e:  # noqa: BLE001 読めなければ、これまでどおり検索で答える
                print(f"RSS のニュースを読めませんでした：{e}")
                parts = []
            if parts:
                # 声：1文ごとに、話している見出しを光らせる。チャット：同じ表が何枚も並ばないように、最初の1枚だけ
                raw = []
                for n, (line, s) in enumerate(parts):
                    piece = f"{line}\n{s}" if n == 0 or not chatting() else s
                    on_text(piece)
                    raw.append(piece)
                plain = "".join(s for _, s in parts)
                self.history.append((text, plain, "news"))
                self.unseen.append((text, plain))
                res = Result(answer="\n".join(raw), session_id=self.conv, by="news", search={"route": "rss"})
                return res, {"route": "rss"}
        found = self.search.ask(text, history, on_text)
        search_log = found.log
        if deep:
            search_log["deep"] = True
        if found.answer:
            return self._done(text, found.answer, found.by, search=found.log), search_log
        if found.to_claude:
            deep = None  # Gemini の検索も飛ばして Claude へ
        if not self.cut.is_set() and deep is not None:
            answer = self.gemini.ask(history, text, on_text, search=True)
            if answer:
                search_log.update(route="gemini_search")
                return self._done(text, answer, "gemini", search=search_log), search_log
        search_log.setdefault("route", "")
        search_log["route"] = search_log["route"] or "claude"
        return None, search_log

    # ------------------------------------------------------------ 調べものを裏で（2026-12-21）
    # 検索 → 要約は10〜30秒かかり、その間ずっと待たされていた。声で頼まれた調べものは、すぐ「調べておきますね」と返し、
    # 裏で調べ終わったら知らせる（Assistant が、会話が途切れたときに効果音と声で読み、iPhone にも知らせる）。
    # 裏では、割り込み（キー・呼び名）で止まらないように、検索・Gemini・Claude を別に作って使う

    def _research(self, text: str) -> bool:
        """比べる・お得を探す調べものを、はじめから Claude（WebSearch）に頼むか（[search] research = false で切る）"""
        return self.cfg.get("search", {}).get("research", True) and needs_research(text)

    def _later_ok(self, text: str) -> bool:
        if self.on_report is None or chatting() or not self.cfg.get("search", {}).get("background", True):
            return False  # チャットは進み具合が見えるので、その場で調べる
        if (self.cfg.get("news") or {}).get("voice") and news.is_plain_news_ask(text):
            return False  # 「ニュース教えて」は RSS ですぐ読める
        return True

    def _search_later(self, t: "Turn") -> Result | None:
        """まず wait_sec だけ待つ。そのうちに調べ終われば、ふつうに答える（2026-12-21：たいてい2〜4秒で終わり、
        「調べておきますね」のすぐあとに知らせが来て回りくどかった）。間に合わなければ「調べておきますね」と返し、裏で続ける"""
        job = _Job()
        conv = self.conv
        threading.Thread(target=self._search_job, args=(t.text, list(t.outside_ok), conv, job), daemon=True).start()
        job.done.wait(self.cfg.get("search", {}).get("wait_sec", 8))
        with job.lock:
            if not job.done.is_set():
                job.late = True  # ここから先は、調べ終わったら知らせる
        if not job.late:
            answer, by, pieces, log = job.result
            t.search_log = log
            if not answer:
                return None  # 見つからなかった：いつもの流れ（Codex・Claude）へ
            for p in pieces:
                t.on_text(p)
            return self._done(t.text, answer, by, search=log)
        t.on_text(SEARCH_LATER)
        self.history.append((t.text, SEARCH_LATER, "search_later"))
        log = {"route": "later"}
        t.search_log = log
        return Result(answer=SEARCH_LATER, spoken=[SEARCH_LATER], session_id=self.conv, by="search_later", search=log)

    def _make_bg_brains(self) -> tuple:
        if self.bg_brains:
            return self.bg_brains()
        gemini = GeminiBrain(self.cfg, urlopen=getattr(self.gemini, "urlopen", urllib.request.urlopen),
                             store=getattr(self.gemini, "store", None))
        free = type(self.free)(self.cfg, urlopen=getattr(self.free, "urlopen", urllib.request.urlopen),
                               store=getattr(self.free, "store", None)) if isinstance(self.free, FreeTierBrain) else None
        search = SearchBrain(self.cfg, gemini, backup=free)
        for k in ("count_month", "count", "exhausted_month", "previous", "bad_key"):  # 月の回数と直前の検索の言葉を引き継ぐ
            if hasattr(self.search, k):
                setattr(search, k, getattr(self.search, k))
        claude = type(self.claude)(self.cfg) if type(self.claude).__name__ == "Brain" else None
        return search, gemini, claude

    def _search_job(self, text: str, history: list[tuple[str, str]], conv: str | None, job: "_Job | None" = None) -> None:
        pieces: list[str] = []
        answer, by = None, ""
        log: dict = {}
        progress.mute()  # 裏の進み具合を、いまの会話の画面に混ぜない
        try:
            with self.bg_lock:
                search, gemini, claude = self._make_bg_brains()
                go_gemini = True  # 深い検索も、まず検索 API から（2026-12-21）
                if self._research(text):
                    # 比べる・お得を探す調べもの：検索 API の1回では浅い。はじめから Claude（2026-12-22）
                    found, go_gemini, log = None, False, {"route": "claude", "research": True}
                else:
                    found = search.ask(text, history, pieces.append)
                    log = found.log
                if found is not None:
                    if found.answer:
                        answer, by = found.answer, found.by
                    elif found.to_claude:
                        go_gemini = False
                for k in ("count_month", "count", "exhausted_month", "previous", "bad_key"):
                    if hasattr(search, k) and hasattr(self.search, k):
                        setattr(self.search, k, getattr(search, k))
                if answer is None and go_gemini:
                    pieces.clear()
                    answer = gemini.ask(history, text, pieces.append, search=True)
                    by = "gemini" if answer else ""
                    if answer:
                        log["route"] = "gemini_search"
                if answer is None and claude is not None:
                    # 最後は Claude（WebSearch）。新しいセッションで、この頼みだけを渡す
                    pieces.clear()
                    res = claude.ask(text + (RESEARCH_NOTE if self._research(text) else "") + hours.note(text, _now(None)), pieces.append)
                    if not res.is_error and res.answer.strip():
                        answer, by = res.answer, "claude"
                        log["route"] = "claude"
        except Exception as e:  # noqa: BLE001 裏の失敗で Ray を止めない
            print(f"裏の調べもののエラー：{e}")
        finally:
            progress.mute(False)
        if job is not None:
            with job.lock:
                job.result = (answer, by, list(pieces), log)
                job.done.set()
                late = job.late
            if not late:
                return  # 待っているうちに終わった：その場の答えとして、呼んだ側が話す
        report = "\n".join(p for p in pieces if p.strip()) if answer else ""
        if answer and conv == self.conv:
            self.history.append((text, answer, by))  # 「詳しく」などの続きに使えるように
            if by != "claude":
                self.unseen.append((text, answer))
        print(f"（裏の調べものが終わりました：{text[:20]} → {by or '見つからず'}）")
        if self.on_report:
            self.on_report(text, report, answer or "", by)

    def _local_ready(self) -> bool:
        if not self.use_local:
            return False
        if self.local.loaded():
            return True
        self.local.warm()  # 次から使えるように読み込んでおく
        return False

    def correct_last(self, wrong: str, right: str) -> None:
        """直前の答えを直したとき、続きの話に使う記録も直す（「記録しました」を本当だと思い続けない）"""
        if self.history and self.history[-1][1] == wrong:
            self.history[-1] = (self.history[-1][0], right, *self.history[-1][2:])
        if self.unseen and self.unseen[-1][1] == wrong:
            self.unseen[-1] = (self.unseen[-1][0], right)

    def _done(self, text: str, answer: str, by: str, search: dict | None = None) -> Result:
        print(f"（{ {'local': 'ローカル', 'gemini': 'Gemini'}.get(by, by)}で答えました）")
        self.history.append((text, answer, by))
        self.unseen.append((text, answer))
        usage = None
        if by == "gemini":
            usage = getattr(self.gemini, "last_usage", None)
        elif by != "local":
            usage = getattr(self.free, "last_usage", None)
        return Result(answer=answer, session_id=self.conv, spoken=[answer], by=by, search=search, usage=usage)

    # ------------------------------------------------------------ 振り分け（段の表）
    # ask() は、下の STAGES を上から順に試すだけ。段は答え（Result）か None（次の段へ）を返す。
    # 段ごとに「受ける条件・渡してよいやり取り・だめなら次」を、その段の関数の先頭に書く（2026-12-12 に ask() を分けた）
    STAGES = ("_stage_sushida", "_stage_mail", "_stage_screen", "_stage_kabu", "_stage_browser", "_stage_photo", "_stage_pick", "_stage_money_report", "_stage_script", "_stage_replay", "_stage_explain", "_stage_code", "_stage_codex_continue", "_stage_light",
              "_stage_safe_cmd", "_stage_codex_cmd", "_stage_claude_resting")

    def ask(self, text: str, on_text: Callable[[str], None], session_id: str | None = None,
            confirmed: bool = False) -> Result:
        self.cut.clear()
        if not session_id or session_id != self.conv:
            self.conv = uuid.uuid4().hex
            self.claude_session, self.history, self.unseen = None, [], []
        self.pick_note = ""
        self.last_intent = {}
        if not confirmed and replay.redo(text) and self.replayed and self.history and self.history[-1][0] == self.replayed[0]:
            text = self._forget_deck()  # 「作り直して」：とっておいた分を消して、同じ質問に新しく答える
        self.replayed = None
        pieces: list[str] = []

        def keep(s: str) -> None:
            pieces.append(s)
            on_text(s)
        fresh = not self.history  # 前の話を受けた答えは、とっておかない
        t = self._turn(text, keep, confirmed)
        self.last_intent = t.pick_intent
        for name in self.STAGES:
            res = getattr(self, name)(t)
            if res is not None:
                return self._keep_deck(t, res, pieces, fresh)
            if self.cut.is_set():
                return self._cut(t.cut_by)
        return self._keep_deck(t, self._stage_claude(t), pieces, fresh)

    # --- 説明のプレゼンの使い回し（replay.py）
    def _deck_key(self, t: "Turn") -> str:
        if (t.confirmed or t.reply or t.screen_asked or chatting() or t.pick_intent.get("do") in ("mine", "private")
                or not self.cfg.get("ui", {}).get("enabled", True)):
            return ""
        return replay.topic(t.text, t.private)

    def _stage_replay(self, t: "Turn") -> Result | None:
        """前に作った説明のプレゼンがあれば、AI を呼ばずに同じものを出す"""
        got = self.decks.get(key) if (key := self._deck_key(t)) else None
        if not got:
            return None
        print("（前に作ったプレゼンを出しました。新しくするなら「作り直して」）")
        for p in got["pieces"]:
            if self.cut.is_set():
                break
            t.on_text(p)
        answer, by = got["answer"], got["by"]
        self.history.append((t.text, answer, by))
        self.unseen.append((t.text, answer))
        if by not in ("claude", "codex", "codex_cmd"):
            self.explained.add(t.text)
        self.replayed = (t.text, key)
        return Result(answer=answer, session_id=self.conv, spoken=[answer], by=by, usage={"why": "replay", "where": "ray"})

    def _keep_deck(self, t: "Turn", res: Result, pieces: list[str], fresh: bool) -> Result:
        """使い回してよい説明なら、とっておく。ファイルやウェブを読んだ答え・途中で止めた答えは残さない"""
        used = res.usage if isinstance(res.usage, dict) else {}
        by = res.by or ""
        plain = by == "gemini" or by in {x["name"] for x in self.free.tiers()} or (by == "claude" and used.get("tools") == [])
        if (not fresh or self.replayed or not plain or res.is_error or res.search or not res.answer or self.cut.is_set()
                or self.wants_search or not self._share_ok("", res.answer, by)):
            return res
        key = self._deck_key(t)
        if key and self.decks.put(key, res.answer, by, pieces):
            self.replayed = (t.text, key)
        return res

    def _forget_deck(self) -> str:
        text, key = self.replayed
        self.decks.drop(key)
        self.history.pop()
        if self.unseen and self.unseen[-1][0] == text:
            self.unseen.pop()
        if not self.history:
            self.claude_session = None
        return text

    def _turn(self, text: str, on_text: Callable[[str], None], confirmed: bool) -> "Turn":
        cmd_dir = self.cfg["cmd_dir"]
        t = Turn(text=text, on_text=on_text, confirmed=confirmed)
        t.everything = [(q, a) for q, a, _ in self.history]
        # 外（Gemini・無料枠）に渡すのは、Claude と Cmd の Codex が答えたもの（お金・予定などを含みうる）を除いたやり取りだけ
        # 持ち主の話かもしれない頼み（maybe_owner）も、だれが答えたかによらず渡さない（2026-12-12）
        t.outside_ok = [(q, a) for q, a, by in self.history if self._share_ok(q, a, by)]
        t.private = maybe_owner(text, cmd_dir)  # 持ち主の話かもしれない：外の段（無料枠・Gemini・検索）を飛ばす
        t.mine = personal(text)  # 自分・身近な人・体などの話：学習しない無料枠に回せるかを見るのにも使う
        t.pick = self.pick if chatting() else ""
        if confirmed:
            return t
        # 「さっき見てたやつ」「あのエラー」：画面のログから探した断片を、作業レーン（Codex → Claude）にだけ渡す
        t.screen_asked = screenlog.CURRENT is not None and screenlog.wants(text)
        t.screen_chat = t.screen_asked and screenlog.hinted(text)  # 画面の横の窓のチャットから書いた頼み
        t.screen = screenlog.snippets_for(text) if t.screen_asked else []
        t.screen_note = screenlog.now_note(text) if t.screen_asked else ""
        if t.screen_asked:
            t.private = t.mine = True  # 外の段（無料枠・Gemini・検索）には回さない
        # 「先ほどの話」：保存してある会話を読み直して、Claude にだけ渡す
        t.past = recall.recent(self.cfg) if recall.wants(text) and not t.screen_asked else []
        # Claude に回すもの：添付画像・Claude との話の続き・「Claudeに接続して」・レイ自身の話・チャットで Claude を選んだ・
        # VS Code やブラウザの操作（道具を持つ Claude）
        t.reply = bool(t.past or text.startswith("添付画像") or URL_RE.search(text) or continues_claude(self.history, text)
                       or is_followup(self.history, text, "claude")
                       or CLAUDE_CUE_RE.search(text) or RAY_SELF_RE.search(text) or t.pick == "claude"
                       or pcops.wanted(self.cfg, text))
        # 段階2（intent.pickup）：ルールで決まらない質問だけ、モデルの当てで「外に出さない」側に寄せる・検索を先に試す
        # 持ち主の話かどうか（maybe_owner・personal）はルールのまま。モデルは外に出す側へは変えない
        if not t.reply and not t.screen_asked:
            t.pick_intent = intent.pickup(self.cfg, text)
            do = t.pick_intent.get("do")
            if do in ("mine", "private"):
                t.private = True
            if do == "mine":
                t.mine = True
        return t

    def _share_ok(self, q: str, a: str, by: str) -> bool:
        """このやり取りを、外（Gemini・無料枠・Ray のフォルダの Codex）に渡してよいか。
        持ち主の話かもしれない問い（maybe_owner）は、だれが答えたかによらず渡さない（2026-12-12）。
        Claude と Cmd の Codex の答えは Cmd を読んでいるので、答えにも持ち主のデータらしいものがないときだけ渡す。
        頭が切り替わっても話が続くように（2026-12-14。share_answers = false で、前のように渡さない）"""
        cmd_dir = self.cfg["cmd_dir"]
        if maybe_owner(q, cmd_dir) or intent.kept_inside(self.cfg, q):  # 段階2でモデルがお金・予定などと当てた問いも
            return False
        if by in ("claude", "codex_cmd"):
            return bool(self.cfg.get("share_answers", True)) and not (maybe_owner(a, cmd_dir) or SENSITIVE_RE.search(a))
        return True

    def _cut(self, by: str) -> Result:
        return Result(answer="", session_id=self.conv, is_error=True, by=by)

    def _stage_sushida(self, t: "Turn") -> Result | None:
        """「寿司打をプレイして」：AI を使わず、お題を Mac の中で読んで打つ（sushida.py）。「止めて」で止まる。
        開けなかったときは、エラーを言って終わる（AI に回しても打てないため）"""
        if t.confirmed or not self.cfg.get("browser", {}).get("enabled", True) or not sushida.wants(t.text):
            return None
        t.on_text("寿司打を開いて、打ちます。")
        progress.step("寿司打を開いています")
        try:
            played, answer = sushida.run(self.cfg, t.text, self.cut)
        except Exception as e:  # noqa: BLE001
            print(f"寿司打を遊べませんでした：{type(e).__name__}：{e}")
            answer = "寿司打を開けませんでした。Chrome の拡張機能とつながっているか確かめてください。"
        else:
            print(f"（寿司打：{played.words}語・{played.keys}文字）")
        if self.cut.is_set():
            return self._cut("local")
        t.on_text(answer)
        return self._done(t.text, answer, "local")

    def _stage_mail(self, t: "Turn") -> Result | None:
        """メールの下書き（mail.py）：Codex（Cmd）が宛先を調べ、候補を見せて確かめてから、Gmail の新規作成の画面を開く。送らない
        直前がこの係の問いかけなら、その返事もここで受ける。だめなら次の段へ"""
        last = self.history[-1] if self.history else None
        going = bool(last and last[1] == getattr(self, "mail_asked", None) and mail.replies(t.text))
        if t.confirmed or not (mail.wants(t.text) or going) or not self._codex_cmd_ready():
            return None
        t.tried_cmd, t.cut_by = True, "codex"
        data = screenlog.context(t.screen, t.screen_note, t.screen_chat) if t.screen and re.search(r"この|その|これ|画面", t.text) else ""
        draft: list[dict] = []

        def say(s: str) -> None:
            s, d = mail.take(s)
            if d:
                draft[:] = [d]
            if s:
                t.on_text(s)
        res = self._ask_codex(t.text, say, t.everything, why="mail", where="cmd", data=data, ops={"mail"})
        self.mail_asked = None
        if not res:
            return None
        res.answer = mail.take(res.answer)[0] or "下書きを開きます。"
        res.spoken = [x for x in (mail.take(x)[0] for x in res.spoken or []) if x] or [res.answer]
        self.history[-1] = (t.text, res.answer + (f"\n（下書きの宛先：{draft[0]['to']}）" if draft else ""), "codex_cmd")
        if not draft:
            self.mail_asked = self.history[-1][1]  # 宛先の確かめ中：次の返事もこの係が受ける
        elif not self.cut.is_set() and not quickweb.open_url(self.cfg, mail.compose_url(draft[0])):
            t.on_text("ブラウザで下書きを開けませんでした。")
        return res

    def _stage_screen(self, t: "Turn") -> Result | None:
        """画面のことを聞いている（共同操作モード）：探した断片を付けて Codex（Cmd）へ。だめなら Claude（外の段には回さない）
        見つからなければ、外に聞かずに「見つかりません」と答える"""
        if not t.screen_asked or t.confirmed:
            return None
        if not t.screen and t.screen_chat:
            return None  # チャットから書いたが、画面を読めずログも無い：ふだんどおりに答える（作業レーンのまま）
        if not t.screen and t.screen_note:
            answer = t.screen_note + "最近の画面のログもありません。"
            t.on_text(answer)
            return self._done(t.text, answer, "local")
        if not t.screen:
            answer = "画面のログには、それらしいものが見つかりませんでした。いつごろ、何のアプリで見ていたかを足して聞いてください。"
            t.on_text(answer)
            return self._done(t.text, answer, "local")
        fresh = next((s for s in t.screen if s.get("now")), None)
        if fresh:
            progress.step(f"いまの画面を読みました：{fresh['app'] or '前面の窓'}")
        old = len(t.screen) - (1 if fresh else 0)
        if old:
            progress.step(f"画面のログから{old}か所を見つけました")
        t.reply = True  # Codex がだめなら Claude（軽い段には回さない）
        if self._codex_cmd_ready():
            t.tried_cmd, t.cut_by = True, "codex"
            res = self._ask_codex(t.text, t.on_text, t.everything, why="screen", where="cmd", data=screenlog.context(t.screen, t.screen_note, t.screen_chat))
            if res:
                return res
        return None

    def _stage_kabu(self, t: "Turn") -> Result | None:
        """株の予測（kabu.py）：公開されている株価を読んで Ray が計算し、場面を組む。聞かれた文は外へ出さない（AI も使わない）。
        「見せて」をウェブの頼みと取り違えないように、ブラウザの段より前に置く"""
        if t.confirmed or t.reply or t.pick not in ("", "auto") or not kabu.wants(t.text):
            return None
        progress.step("株価を読んでいます")
        try:
            scenes = kabu.scenes(t.text)
        except Exception as e:  # noqa: BLE001 計算できなければ、ふつうの経路で答える
            print(f"株の予測を組めませんでした：{type(e).__name__}：{e}")
            return None
        if not scenes:
            return None
        print("（Ray が計算して答えました：株の予測）")
        return self._play_scenes(t, scenes, "kabu")

    def _stage_browser(self, t: "Turn") -> Result | None:
        """ブラウザの頼み：まず Codex（Cmd）に道具を載せて試す。だめなら Claude（Claude の使用量を節約するため。2026-12-15 決定）
        その前に、サイトの名前を決め打ちせずに見分ける（quickweb.py）。「開いて・流して」などを含む頼みは、
        学習に使わない無料枠に「ウェブの頼みか・開くアドレス・操作が要るか」を聞き、開けば済むならふだんの Chrome で開くだけにする"""
        if t.confirmed:
            return None
        ops = pcops.wanted(self.cfg, t.text) & {"browser", "storage"}
        text = t.text
        login_url = bool(pcops.LOGIN_URL_RE.search(text))
        if login_url:
            text = f"{pcops.LOGIN_URL_NOTE}\n{text}{URL_NOTE}"  # ブラウザで開いて、中身を読んで答える（手順を先に。quickweb の「開きました」にしない）
            from . import reel
            heard = reel.transcript(self.cfg, reel.video_url(t.text))
            if heard:
                t.heard = reel.note(heard)
                text += "\n" + t.heard  # 動画の音声を先に文字にして渡す（画面を撮るより速く、全部わかる）
                print(f"（動画の音声を文字にして渡します：{len(heard['text'])}字）")
        elif quickweb.enabled(self.cfg) and not (t.private or t.mine) and (ops or quickweb.may_be_web(text)):
            p = quickweb.ask_plan(self.free, text)
            if p and p.web:
                if not p.act and p.url and quickweb.open_url(self.cfg, p.url):
                    answer = f"{quickweb.site_of(p.url)}を開きました。"
                    t.on_text(answer)
                    return self._done(text, answer, "local")
                if self.cfg.get("browser", {}).get("enabled", True):
                    ops = {"browser"}
                if p.url:
                    text = f"{text}\n（入り口のページの候補：{p.url}）"
        if t.tried_cmd or not self._codex_cmd_ready() or not pcops.codex_wanted(self.cfg, ops):
            return None
        if "browser" in ops:
            try:
                pcops.start_browser(self.cfg)
            except Exception as e:  # noqa: BLE001 開けなければ Claude に任せる
                print(f"Ray 専用の Chrome を開けませんでした：{e}")
                return None
        t.tried_cmd, t.cut_by = True, "codex"
        return self._ask_codex(text, t.on_text, t.everything, why="browser", where="cmd", ops=ops)

    def _stage_photo(self, t: "Turn") -> Result | None:
        """写真つきの頼み（iPhone・チャット）：まず Codex（Cmd・読むだけ）に写真を付けて渡す。だめなら Claude（2026-12-22 決定）
        前は Claude だけだった（18.8秒・約0.19ドル）。Cloudflare の Llama 4 Scout は 28秒で読み違いも多く、使わない"""
        if t.confirmed or not self.cfg.get("codex", {}).get("photo", True) or not self._codex_cmd_ready():
            return None
        photo = photo_ask(t.text)
        if not photo:
            return None
        images, question = photo
        t.tried_cmd, t.cut_by = True, "codex"
        from .codex import read_refs
        refs = ref_paths(tidy(question), self.cfg["cmd_dir"], self.rewriter.now())
        if PHOTO_BUY_RE.search(question):
            refs = [*PHOTO_BUY_REFS, *(r for r in refs if r not in PHOTO_BUY_REFS)]  # 買い物の写真：減量と貯金の目標を先に渡す
        files = read_refs(Path(self.cfg["cmd_dir"]).expanduser(), refs)
        ask = (PHOTO_PROMPT + f"\n質問：{question or '（写真について）'}")
        return self._ask_codex(ask, t.on_text, t.everything, why="photo", where="cmd", files=files, images=images)

    def _stage_pick(self, t: "Turn") -> Result | None:
        """チャットで選んだ頭（ChatGPT・無料枠・Gemini）。持ち主のデータの話は選んでも外に渡さない（_picked）"""
        if t.confirmed or not t.pick or t.pick in ("auto", "claude"):
            return None
        if t.pick != "chatgpt":
            t.cut_by = t.pick
            return self._picked(t.text, t.outside_ok, t.on_text)
        # ChatGPT：ほかの段を飛ばして、Cmd の Codex（ChatGPT のアカウント）へ。だめなら、いつもの振り分け
        t.cut_by = "codex"
        if t.text.startswith("添付画像"):
            self.pick_note = "画像つきの話なので、ChatGPTではなく、いつもの振り分けで答えました"
        elif self._codex_cmd_ready():
            t.tried_cmd = True
            res = self._ask_codex(t.text, t.on_text, t.everything, why="pick", where="cmd")
            if res:
                return res
            self.pick_note = "ChatGPTが答えられなかったので、いつもの振り分けで答えました"
        else:
            self.pick_note = "ChatGPTが使えなかったので、いつもの振り分けで答えました"
        return None

    def _stage_money_report(self, t: "Turn") -> Result | None:
        """収支の報告：Ray が数えて、画面4枚を自分で組む（外へは出さない。話はコードで作るのでトークンも使わない）"""
        if t.confirmed or t.reply or not MONEY_REPORT_RE.search(t.text) or EDIT_RE.search(t.text):
            return None
        try:
            scenes = money_scenes(Path(self.cfg["cmd_dir"]).expanduser(), t.text)
        except Exception as e:  # 数えられなければ、ふつうの経路で答える
            print(f"収支の報告を組めませんでした：{e}")
            return None
        if not scenes:
            return None
        print("（Ray が数えて答えました：収支）")
        return self._play_scenes(t, scenes, "money_report")

    def _stage_script(self, t: "Turn") -> Result | None:
        """ノートに台本のある解説（「cmdの仕組みについて解説して」）：そのまま話す（script.py。外へは出さない）"""
        if t.confirmed or t.screen_asked:
            return None
        try:
            scenes = script.find(Path(self.cfg["cmd_dir"]).expanduser(), t.text)
        except Exception as e:  # noqa: BLE001 読めなければ、ふつうの経路で答える
            print(f"台本を読めませんでした：{e}")
            return None
        if not scenes:
            return None
        print("（ノートの台本を話しました）")
        return self._play_scenes(t, scenes, "script")

    def _play_scenes(self, t: "Turn", scenes: list[tuple[str, list[str]]], why: str) -> Result:
        """Ray が自分で組んだ場面を話す。Cmd を読んだ答えの扱い（_share_ok）にする"""
        spoken, raw = [], []
        for line, sentences in scenes:
            emit = with_panel(t.on_text, line)
            for s in sentences:
                emit(s)
            spoken += sentences
            raw.append(line + "\n" + "".join(sentences))
        answer = "".join(spoken)
        self.history.append((t.text, answer, "codex_cmd"))
        self.unseen.append((t.text, answer))
        return Result(answer="\n".join(raw), session_id=self.conv, by="codex_cmd", usage={"why": why, "where": "ray"})

    def _stage_explain(self, t: "Turn") -> Result | None:
        """「kaggleとは」「ギットハブとは」：ノートの題や作業の言葉に当たって外の段を飛ばす、一般的な説明の質問を、速い段（free.first）に聞く
        （2026-12-31 決定）。渡すのは質問の文と、外に出してよいやり取りだけ。Gemini・検索には広げない。だめなら、いつもの振り分けへ"""
        first = list(self.free.c.get("first") or [])
        if (not first or t.confirmed or t.reply or t.screen_asked or t.pick_intent.get("do") in ("mine", "private")
                or not (explain_ask(t.text) or (explain_terms(t.text) and not t.private))):  # 「javascriptについて教えて」：ノートの話でなければ同じ
            return None
        if not (t.private or needs_claude(t.text) or is_code(t.text)):
            return None  # 何にも当たっていない：いつもの軽い段が、同じ段に聞く
        t.cut_by = "local"
        answer = self.free.ask(self._first_history(t.outside_ok), t.text, t.on_text, max_tiers=1, cut=self.cut, only=first,
                               timeout=self.cfg.get("free", {}).get("chat_timeout", 10) if chatting() else None,
                               **({} if t.private else self._facts(t.text)))
        self.wants_search = False
        if not (answer and self.free.last_by):
            return None
        self.explained.add(t.text)
        return self._done(t.text, answer, self.free.last_by)

    def _facts(self, text: str, data: str = "") -> dict:
        """「〇〇について」なら、名前だけをウィキペディアで引いた資料（facts.py）。持ち主の話かもしれない質問・ノートと同じ名前では引かない"""
        terms = explain_terms(text)
        if not terms or data or not self.cfg.get("free", {}).get("facts", False) or maybe_owner(text, self.cfg["cmd_dir"]):
            return {}
        progress.step("ウィキペディアを見ています")
        return {"facts": facts.lookup(terms) or facts.NONE}

    def _first_history(self, outside_ok: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """速い段に渡すやり取り：自分が答えた説明（_stage_explain）は、もう知っているので足す（「もっと詳しく」が通じるように）"""
        if not self.explained:
            return outside_ok
        first = self.free.c.get("first") or []
        return [(q, a) for q, a, by in self.history if (q, a) in outside_ok or (q in self.explained and by in first)]

    def _stage_code(self, t: "Turn") -> Result | None:
        """コードの話（と、Codex の問いかけへの返事）は、Claude より先に Codex（Ray のフォルダ）へ。
        渡すのは外に出してよいやり取りだけ（Ray のフォルダの Codex には持ち主のデータを渡さない）"""
        if not self.use_codex or t.confirmed or t.reply or not (
                is_code(t.text) or continues_claude(self.history, t.text, by="codex")):
            return None
        t.cut_by = "codex"
        return self._ask_codex(t.text, t.on_text, t.outside_ok, why="code")

    def _stage_codex_continue(self, t: "Turn") -> Result | None:
        """Cmd の Codex の問いかけへの返事（「はい」「それで」）は、続きとして Codex（Cmd）へ。だめなら Claude（軽い段には回さない）"""
        if not self._codex_cmd_ready() or t.confirmed or t.reply or not (
                continues_claude(self.history, t.text, by="codex_cmd") or is_followup(self.history, t.text, "codex_cmd")):
            return None
        t.tried_cmd, t.cut_by = True, "codex"
        ops = getattr(self, "codex_ops", set())
        if ops:
            try:
                pcops.start_browser(self.cfg)
            except Exception as e:  # noqa: BLE001
                print(f"Ray 専用の Chrome を開けませんでした：{e}")
        res = self._ask_codex(t.text, t.on_text, t.everything, why="continue", where="cmd", ops=ops or None)
        if not res:
            t.reply = True
        return res

    def _stage_light(self, t: "Turn") -> Result | None:
        """軽い段：天気・持ち主の話（学習しない段だけ）・体調（設定したときだけ）・調べもの・あいさつや一般知識
        持ち主の話かもしれないもの（t.private）は、学習しうる外の段（無料枠・Gemini・検索）に渡さない"""
        if t.reply or t.confirmed:
            return None
        text, on_text, cmd_dir = t.text, t.on_text, self.cfg["cmd_dir"]
        t.cut_by = "local"
        if is_weather(text):
            # 天気：Ray が先に取って画面を作り、同じ結果を話す側へ。話す側が無理なら Claude へ
            data = weather_text(self.cfg, text)
            panel = weather_panel(text)
            if self._local_ready():
                answer = self.local.ask(t.everything, text, with_panel(on_text, panel), data=data)
                if answer:
                    return self._done(text, answer, "local")
            if not self.cut.is_set() and not t.private:  # 「明日彼女と出かける」のような話は、天気でも外に出さない
                return self._outside(t.outside_ok, text, with_panel(on_text, panel), data=data)
            return None
        if needs_claude(text):
            return None
        kinds = health_kinds(text)
        if t.private and not kinds:
            # 悩み・身近な人などの話で、持ち主のデータが要らないもの：学習しない段（no_training）にだけ聞く
            if owner_talk_only(text, cmd_dir) and self.free.no_training():
                res = self._private_outside(t.outside_ok, text, on_text)
                t.talked, t.handed = True, res is None and self.free.handed_off()
                return res
            print("（持ち主の話かもしれないので、外の段には渡さず、Codex か Claude に回します）")
            return None
        if kinds:
            # 体調・健康の記録：学習利用のある無料枠には渡さない（2026-12-04 決定）
            # health_outside = true のときだけ、前の動き（Ray が読んで ローカル → Gemini → 無料枠）
            outside = self.cfg.get("free", {}).get("health_outside", False) and "face" not in kinds
            if self.use_local or outside:
                data = health_text(self.cfg, kinds, asked_days(text))
                panel = health_panel(kinds)
                if self._local_ready():
                    answer = self.local.ask(t.everything, text, with_panel(on_text, panel), data=data)
                    if answer:
                        return self._done(text, answer, "local")
                if not self.cut.is_set() and outside:
                    return self._outside(t.outside_ok, text, with_panel(on_text, panel), data=data)
            return None
        if needs_search(text) or t.pick_intent.get("do") == "search" or self._research(text):
            if self._research(text):
                if self._later_ok(text):
                    return self._search_later(t)  # 裏で Claude が調べる（_search_job）
                t.reply, t.search_log = True, {"route": "claude", "research": True}  # その場で Claude（Codex には回さない）
                return None
            if self._later_ok(text):
                return self._search_later(t)
            res, t.search_log = self._search(text, t.outside_ok, on_text)
            return res
        if is_chat(text) and self._local_ready():
            answer = self.local.ask(t.everything, text, on_text)
            if answer:
                return self._done(text, answer, "local")
        if self.cut.is_set():
            return None
        res = self._outside(t.outside_ok, text, on_text)
        # 無料枠が「持ち主のデータが要る」と返した（「今月ピンチ？」）：言葉では持ち主の話と分からなくても、下の段で記録を当たる
        t.handed = res is None and not self.wants_search and (self.free.handed_off() or getattr(self.gemini, "last", "") == "handoff")
        if res or self.cut.is_set() or not self.wants_search:
            return res
        # 無料枠が「@検索」（今の情報を調べないと答えられない）と返した：Codex・Claude の前に検索の経路へ
        # （2026-12-06：「万葉倶楽部 改装とかやってんの？」が「@クロード」で Codex に落ち、待たされた）
        if self._later_ok(text):
            return self._search_later(t)
        res, t.search_log = self._search(text, t.outside_ok, on_text)
        return res

    def _stage_codex_cmd(self, t: "Turn") -> Result | None:
        """Claude の前に Codex（Cmd で作業）。作業も、お金・予定・メモ・体調の話も、まず Codex（2026-12-04 決定）
        Claude との話の続き・「先ほどの話」・添付画像・確認への返事は Claude のまま"""
        if t.tried_cmd or t.confirmed or t.reply or not self._codex_cmd_ready():
            return None
        t.tried_cmd, t.cut_by = True, "codex"
        text = t.text
        data, files = self._cmd_reading(t)
        return self._ask_codex(text, t.on_text, t.everything, why="cmd", where="cmd", data=data, files=files)

    def _cmd_reading(self, t: "Turn") -> tuple[str, dict[str, str] | None]:
        """Cmd の記録の質問で、Ray が先に読んで渡すもの：(体の記録・買いたい物の値段, 先に見るファイル)。
        書き換えの頼みなら files は None（Codex が自分で探して書く）。1回の頼みで1回だけ読む"""
        if t.reading is not None:
            return t.reading
        text = t.text
        kinds = health_kinds(text)
        data = health_text(self.cfg, kinds, asked_days(text)) if kinds else ""
        price = self._item_price(text)
        if price:
            data += f"\n買いたい物の値段（レイがウェブで調べた公開の情報）：{price}\n家計の記録と貯金の目標（Projects/引越し貯金.md）を見て、買えるかと、買うと目標にどう響くかを答える。"
        files = None
        if not EDIT_RE.search(text) and not WRITE_ASK_RE.search(text):
            # 読むだけの質問：先に見るファイルを Ray が読んで渡す（Codex が探して読む往復を省く）
            from .codex import read_refs
            files = read_refs(Path(self.cfg["cmd_dir"]).expanduser(),
                              ref_paths(tidy(text), self.cfg["cmd_dir"], self.rewriter.now()))
            files.update(gathered(self.cfg, text))
            if any("数えた家計" in k for k in files):
                files.pop("Data/kakei.json", None)  # 先頭しか読めない生のデータより、数えた結果を渡す
        t.reading = (data, files)
        return t.reading

    def _stage_safe_cmd(self, t: "Turn") -> Result | None:
        """持ち主の記録（Cmd）を読むだけの質問は、Codex の前に、学習に使わない段（no_training）に聞く（2026-12-21 決定）。
        線引きは「無料か」ではなく「学習に使うか」。Cmd を見せるのは学習に使わない段（Cloudflare → Groq）だけで、Gemini などには見せない。
        無料枠はファイルを読めないので、Ray が先に読んだもの（_cmd_reading）を渡す。渡すものが無い・書き換えの頼み・
        画面のログの話は Codex へ。答えられない（「@クロード」）ときも Codex へ"""
        c = self.cfg.get("free", {})
        safe = self.free.no_training() if c.get("enabled", True) and c.get("cmd", True) else []
        safe = sorted(safe, key=lambda n: n != getattr(self, "pick", ""))  # チャットで選んだ頭には、先に聞く
        if (not safe or t.tried_cmd or t.confirmed or t.reply or t.screen_asked or getattr(t, "inside", False)
                or not (t.private or t.mine or getattr(t, "handed", False)) or self.cut.is_set()):
            return None
        if AFFORD_RE.search(tidy(t.text).strip()):
            return None  # 「〇〇を買う予算はある？」は値段・貯金・目標を合わせて計算する：Codex のほうが確か（無料枠は引き算を間違えた）
        if WRITE_CMD_RE.search(t.text):
            return None  # 無料枠は書けない：書いていないのに「記録しました」と答えた（2026-12-29）
        if facecheck.TOPIC_RE.search(t.text):
            return None  # 顔チェックの結果は、学習しない段でも無料枠には渡さない（2026-12-26）
        data, files = self._cmd_reading(t)
        if files is None:
            return None  # 書き換えの頼み：Codex へ
        parts = [data.strip()] if data.strip() else []
        parts += [f"（{rel}）\n{body}" for rel, body in files.items()]
        # Ray が数えた記録がもうある（言葉で当たった）なら、それで答えさせる。当たっていない・足りなかったら、要る記録を AI に選ばせる
        counted = bool(data.strip()) or any(rel.startswith("（レイが") for rel in files)
        if counted:
            res = self._safe_answer(t, safe, "\n\n".join(parts))
            if res or self.cut.is_set():
                return res
        root, today = Path(self.cfg["cmd_dir"]).expanduser(), visuals.today()
        # 番号・メールアドレスなどの入った文・調べもの・覚えておく頼みは、記録を選ぶためにも外へ出さない（2026-12-12 の線引きのまま）
        ok = not (PERSONAL_ID_RE.search(t.text) or needs_search(t.text) or re.search(r"覚え(?:て|と)|探して", t.text)
                  or (getattr(t, "talked", False) and not t.handed))
        if ok:
            progress.step("どの記録を見るか選んでいます")
        names, body = records.gather(self.cfg, records.choose(self.free, t.text, root, today, t.everything), today) if ok else ([], "")
        if body and not self.cut.is_set():
            print(f"（見る記録を選びました：{'、'.join(names)}）")
            progress.step("、".join(names) + "を見ています")
            res = self._safe_answer(t, safe, body, lead=f"{'と'.join(names)}を見ました。")
            if res:
                return res
        elif files and not counted and not self.cut.is_set():  # 選べなかった（AI が使えないなど）：言葉で当てたファイルで答える
            res = self._safe_answer(t, safe, "\n\n".join(parts))
            if res:
                return res
        if not (parts or body):
            return None  # 渡せる記録が無い：これまでどおり Codex へ
        # 見つからなかった：答えにせず、自分で探せる Codex へ。先に読んだものが外れていたので、探すところから任せる
        t.reading = ("\n\n".join(x for x in (data.strip(), body) if x)
                     + "\n（上に答えが無ければ、Cmd の中を探す。それでも無ければ、どこを探したかを短く添えて、見つからなかったと言う）", {})
        return None

    def _safe_answer(self, t: "Turn", safe: list[str], records_text: str, lead: str = "") -> Result | None:
        """記録を渡して、学習に使わない段に答えさせる。「見当たりません」だけの答え・答えられないときは None（まだ何も話していない）"""
        c = self.cfg.get("free", {})
        blob = ("下は、レイが Cmd（持ち主のノート）から読んだ記録です。持ち主のデータの話でも、これで答えられるなら「@クロード」と書かずに、"
                "これを元に答える。ここに無いことは作らず「記録には見当たりません」と言う。足りないときだけ「@クロード」とだけ書く。"
                "合計や差は、記録に書いてある数だけを使い、自分で計算しない。"
                "「画面に出しました」で済ませず、聞かれたことへの結論を、かならず話す文の1文目で言う。"
                "日付のある記録は、日付のいちばん新しいものを今の値とする（ノートの「今：」の行は古いことがある）。\n"
                + records_text[: c.get("cmd_chars", 9000)])
        t.cut_by = "local"
        budget = len(safe) if chatting() else c.get("voice_max_tiers", 2)
        timeout = c.get("chat_timeout", 10) if chatting() else max(c.get("timeout", 4), 6)
        gate = records.Gate(t.on_text, lead)
        answer = self.free.ask(t.everything, t.text, gate, max_tiers=budget, data=blob, cut=self.cut,
                               only=safe, timeout=timeout, screen=True)
        self.wants_search = False
        if gate.missing:
            print("（渡した記録では「見当たらない」と答えたので、ほかを当たります）")
            return None
        if answer and self.free.last_by:
            print(f"（Cmd の記録を、学習に使わない段（{self.free.last_by}）に渡して答えました）")
            if self.free.last_by == self.pick:
                self.pick_note = ""  # 選んだ頭が答えた
            return self._done(t.text, f"{lead}{answer}" if not answer.lstrip().startswith("@") else answer, self.free.last_by)
        return None

    def _item_price(self, text: str) -> str:
        """「〇〇を買う予算はある？」の〇〇の値段を調べる。外に出すのは物の名前だけ（持ち主の言葉は出さない）"""
        m = AFFORD_RE.search(tidy(text).strip())
        if not m or not self.search.available():
            return ""
        item = m.group("item").strip("、。 ")
        if not item or maybe_owner(item, self.cfg["cmd_dir"]) or personal(item):
            return ""
        progress.step(f"{item}の値段を調べています")
        try:
            found = self.search.ask(f"{item}の値段", [], lambda t: None)
        except Exception as e:  # noqa: BLE001 値段が分からなくても、家計の話はできる
            print(f"値段を調べられませんでした：{e}")
            return ""
        return (found.answer or "").strip()

    def _stage_claude_resting(self, t: "Turn") -> Result | None:
        """Claude が上限のあいだは、Codex が受ける（起こしても上限の返事が来るだけ）"""
        if t.tried_cmd or not self._claude_resting() or not self._may_fall_back(t.text, t.confirmed, t.reply):
            return None
        t.tried_cmd = True
        return self._ask_codex(t.text, t.on_text, t.everything, why="claude_limit", where=self._fallback_where())

    def _stage_claude(self, t: "Turn") -> Result:
        """最後の段：Claude。上限なら Codex（持ち主のデータの話は待ってもらう）"""
        text, on_text, confirmed, everything = t.text, t.on_text, t.confirmed, t.everything
        light = self._light_ok(t)
        deep = bool(DEEP_THINK_RE.search(text))
        prompt = text
        if t.past:
            prompt = recall.prompt(text, t.past)
        elif t.screen:
            prompt = f"{screenlog.context(t.screen, t.screen_note, t.screen_chat)}\n\n（今の質問）\n{text}"
        elif self.unseen and not confirmed:
            lines = "\n".join(f"持ち主：{q}\nレイ：{a}" for q, a in self.unseen)
            prompt = f"（ここまでのやり取り）\n{lines}\n（今の質問）\n{text}"
        # Claude の起動には数秒かかるので、先にひとこと言って待たせる
        if not self.cut.is_set():
            on_text(waiting.connecting(text, "claude"))  # 「明日の予定ですね。確認します。」など（AI の名前は、長く待たせたときだけ言う 2026-12-15）
        if light and not self.cut.is_set():
            res, why = self._ask_light(t)
            if res:
                return res
            if self.cut.is_set():
                return self._cut("claude")
            deep = deep or why == "think"
            print(f"（深い Claude に回します：{ {'tools': '道具か記録が要る', 'think': 'じっくり考える'}.get(why, '軽いほうが答えられなかった')}）")
        # Claude 行きと決まったあと：長い発話・長い履歴なら、ローカルで短い依頼に変換する（失敗したら原文のまま）
        # 問いかけへの短い返事（「はい」「許可する」）は変換しない。待ちが増え、「許可するって」が別の頼みに書き換わるため
        rw = None
        session = self.claude_session
        # 「はい」「許可する」のような返事だけを飛ばす（「それでお店はどこ？」のような続きの質問は変換する）
        yes_no = t.reply and len(text.strip()) <= REPLY_MAX and classify_reply(text) != "other"
        if not confirmed and not yes_no and not t.past and not t.screen:  # 読み直した会話・画面のログは、縮めずに渡す（変換役に画面の文字を渡さない）
            # 参照先はコードのルールで決める（今の発話に無ければ、直前の質問から）
            # 下ごしらえした文で見る（言い直して消した日付や、呼びかけの「レイ」を拾わないため）
            now = self.rewriter.now()  # 変換と同じ「今」で日付を決める
            refs = ref_paths(tidy(text), self.cfg["cmd_dir"], now) or (
                ref_paths(tidy(everything[-1][0]), self.cfg["cmd_dir"], now) if everything else [])
            rw = self.rewriter.convert(text, everything, self.unseen, refs=refs,
                                       ready=lambda: self.use_local and self.local.loaded())
            if self.cut.is_set():
                return self._cut("claude")
            if rw.prompt:
                prompt = rw.prompt
                if rw.fresh:
                    session = None  # 要約を渡して新しく始める（これまでの分を Claude に読み直させない）
                print(f"（ローカルで依頼を変換しました：{rw.log['before_chars']}→{rw.log['after_chars']}字）")
        if URL_RE.search(text) and not text.startswith("添付画像"):
            prompt += URL_NOTE  # URL：ページを開いて中身を読む（2026-12-22）
            if t.heard:
                prompt += "\n" + t.heard
        elif (t.search_log or {}).get("research"):
            prompt += RESEARCH_NOTE  # 比べる・お得を探す調べもの：何度も調べて公式で確かめる
        if t.search_log:
            prompt += hours.note(text, _now(None))  # 店探し：今の時刻からみて答える（2026-12-26）
        if chatting():
            prompt = chat_note() + prompt  # 変換のあとに添える（変換で消えないように）
        started = time.monotonic()
        res = self.claude.ask(prompt, on_text, session_id=session, confirmed=confirmed, **({"deep": True} if deep else {}))
        self.last_light = False
        if is_limit(res) and not self.cut.is_set():
            # 5時間の上限：コードや一般の話なら Codex が受ける。持ち主のデータの話は、待ってもらう
            self.claude_limited_at = self.clock()
            print(f"Claude が上限を返しました：{res.answer[:80]}")
            if not t.tried_cmd and self._may_fall_back(text, confirmed, t.reply):
                alt = self._ask_codex(text, on_text, everything, why="claude_limit", where=self._fallback_where())
                if alt:
                    return alt
            on_text(CLAUDE_LIMIT)
            res.answer, res.spoken = CLAUDE_LIMIT, [CLAUDE_LIMIT]
        elif res.answer and not res.is_error:
            self.claude_limited_at = None
        res.rewrite = rw.log if rw else None
        if isinstance(res.usage, dict):
            # 送った文の長さ・続きの会話か・Ray 側で測った時間（起動を含む）も残す
            res.usage.update(prompt_chars=len(prompt), resumed=bool(session), **({"deep": True} if deep else {}),
                             wall_ms=int((time.monotonic() - started) * 1000))
        res.search = t.search_log
        if res.session_id:
            self.claude_session = res.session_id
            self.unseen = []
        if res.answer and not res.is_error:
            self.history.append((text, res.answer, "claude"))
        res.session_id = self.conv
        res.by = "claude"
        return res

    def _light_ok(self, t: "Turn") -> bool:
        """軽い Claude（道具なし）に先に聞いてよいか。記録・作業・調べもの・道具が要ると分かっているものと、
        「じっくり考えて」は、はじめから深いほうへ（2回分使わないように）。迷うものは軽いほうに聞き、要れば「@深く」と返させる"""
        text = t.text
        if (not self.cfg.get("claude", {}).get("light", True) or not callable(getattr(self.claude, "ask_light", None))
                or t.confirmed or t.past or t.screen_asked or t.search_log or t.handed or text.startswith("添付画像")
                or URL_RE.search(text) or RAY_SELF_RE.search(text) or DEEP_THINK_RE.search(text) or needs_search(text)
                or t.pick_intent.get("do") in ("mine", "private") or pcops.wanted(self.cfg, text)):
            return False
        if self.history and not self.last_light and (continues_claude(self.history, text) or is_followup(self.history, text, "claude")):
            return False  # 深いほうがしていた話の続き
        return explain_ask(text) or not (needs_claude(text) or is_code(text) or EDIT_RE.search(text))

    def _ask_light(self, t: "Turn") -> tuple[Result | None, str]:
        talk = "\n".join(f"持ち主：{q[:LIGHT_CHARS]}\nレイ：{a[:LIGHT_CHARS]}" for q, a in t.everything[-LIGHT_TURNS:])
        prompt = (f"（ここまでのやり取り）\n{talk}\n（今の質問）\n" if talk else "") + t.text + now_line()
        if chatting():
            prompt = chat_note().split("持ち主の予定・やることが関わる話は")[0] + "）\n" + prompt  # ファイルを読む決まりは渡さない
        started = time.monotonic()
        res, why = self.claude.ask_light(prompt, t.on_text)
        if not res or self.cut.is_set():
            return None, why  # 上限のときも：深いほうが同じ返事を受けて、いつもの受け皿に回す
        if isinstance(res.usage, dict):
            res.usage.update(prompt_chars=len(prompt), resumed=False, wall_ms=int((time.monotonic() - started) * 1000))
        self.claude_limited_at, self.last_light = None, True
        self.history.append((t.text, res.answer, "claude"))
        self.unseen.append((t.text, res.answer))  # 深いほうは、このやり取りをまだ知らない
        res.session_id, res.by = self.conv, "claude"
        return res, ""

    def _claude_resting(self) -> bool:
        if self.claude_limited_at is None:
            return False
        rest = self.cfg.get("codex", {}).get("limit_rest_min", 30) * 60
        return self.clock() - self.claude_limited_at < rest

    def _codex_resting(self) -> bool:
        if self.codex_limited_at is None:
            return False
        rest = self.cfg.get("codex", {}).get("rest_min", 60) * 60
        return self.clock() - self.codex_limited_at < rest

    def _codex_cmd_ready(self) -> bool:
        return self.use_codex_cmd and not self._codex_resting()

    def _fallback_where(self) -> str:
        return "cmd" if self.use_codex_cmd else "self"

    def _may_fall_back(self, text: str, confirmed: bool, reply: bool) -> bool:
        """Claude の代わりに Codex に渡してよいか。確認への返事は渡さない
        持ち主のデータの話は、Cmd で作業する Codex が使えるとき（[codex] cmd・private）だけ渡す"""
        c = self.cfg.get("codex", {})
        if not ((self.use_codex or self.use_codex_cmd) and c.get("on_claude_limit", True) and not confirmed):
            return False
        if self._codex_resting():
            return False
        if self.use_codex_cmd and c.get("private", True):
            return True
        return (self.use_codex and not reply and not PRIVATE_RE.search(text)
                and not owns(text, self.cfg["cmd_dir"]))

    def _ask_codex(self, text: str, on_text: Callable[[str], None], history: list[tuple[str, str]],
                   why: str, where: str = "self", data: str = "", files: dict[str, str] | None = None,
                   ops: set[str] | None = None, images: list[str] | None = None) -> Result | None:
        """Codex に聞く。答えられなければ None（呼んだ側が Claude へ回す）
        Ray のフォルダ（self）で動くときは、Claude と Cmd の Codex が答えたもの（お金・予定などを含みうる）を渡さない"""
        if self.cut.is_set() or self._codex_resting():
            return None
        if NEEDS_PERMISSION_RE.search(text):
            print("（許可のいる操作なので、Codex ではなく Claude に回します）")
            return None
        if where == "self":
            history = [(q, a) for q, a, by in self.history if self._share_ok(q, a, by)]
        on_text(waiting.connecting(text, "codex"))
        n = self.cfg.get("codex", {}).get("history", 4)
        kw = {"files": files} if files is not None else {}
        if ops:
            kw["ops"] = ops
        if images:
            kw["images"] = images
        self.codex_ops = set(ops or ())  # 「はい」などの続きも、同じ道具で受ける
        # 長くかかるときの「まだ調べています」は、app の待ちの係が言う（waiting.py。どの AI でも同じ）
        # 「書き換えが必要な頼みでした」は次へ回す合図。読み上げない（2026-12-09：声に出ていた）
        say = lambda t: None if "書き換えが必要な頼みでした" in t else on_text(t.replace("؟", "？"))  # noqa: E731
        res = self.codex.ask(text, say, history=history[-n:] if n else [], where=where, data=data, **kw)
        if getattr(self.codex, "limited", False):
            self.codex_limited_at = self.clock()
            print("Codex が上限を返しました（しばらく Codex は起こさず、Claude に回します）")
        if res.is_error or not res.answer:
            return None
        res.answer = res.answer.replace("؟", "？")  # Codex がアラビア語の「？」を書くことがある（2026-12-26）
        res.spoken = [x.replace("؟", "？") for x in res.spoken or []]
        if res.answer.replace(" ", "").replace("　", "").lstrip().startswith((HANDOFF, HANDOFF.replace("@", "＠"))):
            print("（Codex が「@クロード」と返しました。Claude に回します）")
            return None  # 回す合図は答えではない：読み上げずに Claude へ（2026-12-07）
        if "書き換えが必要な頼みでした" in res.answer:
            return None  # 中身のない返事：次の担当（Claude）へ
        if CODEX_BLOCKED_RE.search(res.answer):
            print("（Codex が「許可がなくてできない」と返しました。Claude に回します）")
            return None
        self.codex_limited_at = None
        by = "codex_cmd" if where == "cmd" else "codex"
        print(f"（Codex{'（Cmd）' if where == 'cmd' else ''}で答えました）")
        if isinstance(res.usage, dict):
            res.usage.update(why=why, where=where)
        self.history.append((text, res.answer, by))
        self.unseen.append((text, res.answer))
        res.session_id, res.by = self.conv, by
        return res

    def cancel(self) -> None:
        self.cut.set()
        self.codex.cancel()
        self.local.cancel()
        self.gemini.cancel()
        self.free.cancel()
        self.rewriter.cancel()
        self.search.cancel()
        self.claude.cancel()
