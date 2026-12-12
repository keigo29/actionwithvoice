"""振り分け：Gemini 無料枠 → ほかの無料枠（freetier.py）→ Claude（ローカル LLM は 2026-12-04 から既定で使わない）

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
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import news, pcops, progress, recall, visuals
from .brain import SCREEN_LITE, Result, classify_reply
from .brain import self_dir
from .aider import AiderBrain
from .opencode import OpenCodeBrain
from .codex import CodexBrain, is_limit
from .freetier import FreeTierBrain
from .rewrite import Rewriter, tidy
from .search import SearchBrain

JST = timezone(timedelta(hours=9))
HANDOFF = "@クロード"
SEARCH_HANDOFF = "@検索"  # 無料枠が「ウェブで今の情報を調べないと答えられない」と返す合図（検索の経路へ回す）
CONNECTING = "クロードに接続します。"  # Claude を起動するあいだに言うひとこと
CONNECTING_CODEX = "コーデックスに接続します。"
# Codex が長くかかるときの、時間稼ぎの一言（かかった秒数, 言うこと）
# 許可がいる操作（送る・再起動・消すなど）は、Codex の囲いの中ではできない。Codex では受けず Claude へ回す。
# Claude は許可のない操作を断られると、Ray が「確認です。」を足して確認待ちにする（brain.describe_denied）。どの頭脳でも同じ確認になる（2026-12-08）
NEEDS_PERMISSION_RE = re.compile(r"プッシュ(?:して|を)|push\s*して|再起動|起動し直|kickstart|launchctl|コミットして|削除して|消して|rm\s|sudo")
# Codex 自身が「許可がなくてできなかった」と答えたとき（これも答えにせず Claude へ）
CODEX_BLOCKED_RE = re.compile(r"許可(?:が|を)?(?:ない|なく|され|必要|求め)|権限(?:が)?(?:ない|なく|足り)|拒否され|書き込めませ|実行できませんでした|ネットワーク(?:に|が)?(?:つなが|接続でき)")
CODEX_WAIT_WORDS =[(20, "まだ調べています。"), (50, "もう少しかかります。そのままお待ちください。")]
CLAUDE_LIMIT = "クロードが使える量の上限に達しました。お金や予定の話は、上限が戻ってから聞いてください。"
WEEKDAYS = "月火水木金土日"

SPEAK_RULES = "話し方：言葉づかいは「です・ます」の丁寧語。タメ口や「〜わ」「〜のよ」「〜だね」のようなくだけた語尾は使わない。日本語だけ。全部で3文まで。1文は40字くらいまで。記号は「、」「。」「？」だけ。アルファベット、箇条書き、Markdown は使わない。"

# チャットでは、図・表の下の本文は補足だけ（Groq が、手順のカードと同じ手順を本文にもう一度、しかも違う中身で書いていた）
CHAT_LITE_BODY = ("必ず改行して、その下に本文を書く。本文には、図や表に書いたことをくり返さない。"
                  "図や表で足りないこと（大事な注意・理由・まとめ）だけを、1〜3行で書く")
# SCREEN_LITE の「話す文は1〜3文」（チャットでは本文の長さを決めない）
LITE_SPEECH = "必ず改行して、その下に話す文を1〜3文書く（表だけで終わらない）"
assert LITE_SPEECH in SCREEN_LITE
# チャットでも、プレゼンテーションのように図・表・カードをつける（2026-12-06：前は「@画面」を書かせなかった）
CHAT_SCREEN = ("説明・手順・比較・計算・数の推移・持ち主のデータ（予定・やること・家計・筋トレ）の答えには、プレゼンテーションのように、本文の前に「@画面 種類 {JSON}」の行を1つ（多くて2つ）書いてよい（種類と JSON の形は画面の決まりと同じ）。指示の行はチャットに図・表・カードとして出て、文字には出ない。図や表と同じ中身（同じ手順・同じ表）を本文でくり返さない。本文は図や表にない補足だけにする。あいさつ・お礼・雑談・短い答えには書かない。")
# チャットの画面（RayChat）から書いて頼まれた間は、読み上げ用の決まりの代わりに、こちらを使う（2026-12-05 決定）
CHAT_RULES = ("書き方：言葉づかいは「です・ます」の丁寧語。日本語で、チャットの画面で読みやすく答える。"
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
    return SCREEN_LITE.replace(LITE_SPEECH, CHAT_LITE_BODY) if chatting() else SCREEN_LITE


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

GEMINI_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま日本語で読み上げられます。
今は{now}です。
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
「喋って」「話していい？」のように、持ち主が話し始める合図には「どうぞ、お話しください」と答える。
ただし「ブロッコリーの栄養を表にして」「カレーの作り方を図で」のように、答えを表や図で見せてほしいという頼みは、レイを変える頼みではありません。一般知識なら自分で答えてください。
{rules}{data}"""

GEMINI_SEARCH_PROMPT = """あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま日本語で読み上げられます。
今は{now}です。
グーグル検索で調べて、分かったことの要点だけを答えてください。出典の名前は言ってよいが、URL は書かない。
公式サイト・運営元・メーカー・役所など、その事の持ち主のページで確かめてから答えてください。金額・期限・日付・営業時間・条件は、公式のページにあるときだけ言い切り、無ければ「公式のページでは確かめられませんでした」と添えてください。ページどうしで食い違うときは、公式と日付の新しいほうを正とします。
持ち主の予定、メモ、ファイル、お金などのデータが必要なとき、ファイルの編集などの作業が必要なときは、答えずに「@クロード」とだけ書いてください。
{rules}"""

# 聞くまでもなく Claude に回すもの
# 持ち主のデータ（お金の詳細・仕事の機密・予定やメモ）：決めた線引きで、外（Gemini）には出さない
PRIVATE_RE = re.compile(
    r"予定|カレンダー|やること|タスク|家計|お金|残高|明細|給料|口座|カード|支払|収支|収入|支出|出費|黒字|赤字"
    r"|仕事|会社|職場|クライアント|顧客|機密"
    r"|デイリー|日記|メモ|ノート|インボックス|inbox",
    re.I,
)
# 機微な内容（お金・予定・体調・仕事）：学習や記録の扱いを確かめていない段（Aider＋Groq など）には渡さない
# PRIVATE_RE より狭い（やること・メモ・インボックスへの書き込みは、機微でない作業として Aider に任せる）
SENSITIVE_RE = re.compile(
    r"予定|カレンダー|家計|お金|残高|明細|給料|口座|カード|支払|資産|投資|貯金|収支|収入|支出|出費|黒字|赤字"
    r"|仕事|会社|職場|クライアント|顧客|機密"
    r"|体重|体調|気分|睡眠|寝た|起きた|筋トレ|習慣|病院|薬",
    re.I,
)
# 機微な内容を含みうるファイル（デイリーには予定や気分、Data/ と Finance/ にはお金の記録）
SENSITIVE_PATH_RE = re.compile(r"^(?:\d{4}/|Data/|Finance/)")


def is_sensitive(text: str, refs: list[str] | None = None) -> bool:
    return bool(SENSITIVE_RE.search(text) or health_kinds(text)
                or any(SENSITIVE_PATH_RE.match(r) for r in (refs or [])))


# 持ち主自身の話かもしれない言葉（2026-12-12 決定：迷ったら外へ出さない）
# 当たったら、学習に使われうる外の段（無料枠・Gemini・OpenCode・Aider・検索）には渡さず、Codex（Cmd）か Claude が答える。
# 広めに取る。外れて損をするのは「少し遅い・枠を使う」だけで、当たらずに外へ出したら取り消せないため
OWNER_RE = re.compile(
    # 自分のこと
    r"私|わたし|あたし|僕|ぼく|俺|おれ|自分|うち[のでにはがも]|我が家|(?<![a-z])(?:my|i'm|i am|i have)(?![a-z])"
    # 身近な人
    r"|家族|妻|夫|嫁|旦那|両親|母|父|親[がにとはの]|兄|姉|弟|妹|息子|娘|子ども|子供|彼女|彼氏|恋人|友達|友人"
    r"|上司|同僚|部下|先輩|後輩|知り合い|取引先"
    # 気持ち・悩み
    r"|悩|不安|心配|つらい|辛い|しんどい|落ち込|ストレス|眠れ|相談|イライラ|寂し|さみし|困って"
    # 体・病気（「〜が痛い」は持ち主の体のこと。フォームの一般論でも、外には出さない）。「頭痛予報アプリ」のような題があるので「頭痛」だけでは決めない
    r"|病気|病院|症状|診断|通院|頭が痛|発熱|熱が|咳|痛い|痛む|痛み|薬|治療|手術|けが|怪我"
    # お金・暮らし・仕事の事情
    r"|借金|ローン|税金|確定申告|保険|年金|給与|ボーナス|貯金|資産|投資|家賃|契約"
    r"|転職|退職|面接|就活|評価|昇進|残業"
    # 個人を特定できるもの
    r"|住所|電話番号|パスワード|暗証|口座番号|マイナンバー|メールアドレス",
    re.I,
)
# 文の中の、個人を特定できる形（メールアドレス・電話番号・長い数字）
PERSONAL_ID_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\d{2,4}-\d{2,4}-\d{3,4}|\d{7,}")


def personal(text: str) -> bool:
    """自分・身近な人・気持ち・体・暮らしの事情・個人を特定できるものの話（OpenCode・Aider にも渡さない）
    やることやメモへの書き込み（「インボックスに牛乳を追加して」）は、ここには入れない（機微でない Cmd の作業）"""
    return bool(OWNER_RE.search(text) or PERSONAL_ID_RE.search(text))


def owner_talk_only(text: str, cmd_dir: str | Path) -> bool:
    """持ち主の話だが、持ち主のデータ（お金・予定・メモ・体の記録・Cmd のノート）も、個人を特定できるものも、調べものも要らない話
    （悩み・身近な人・体の痛みの一般的な質問など）。学習しない段（no_training）にだけは渡してよい（2026-12-12 決定）"""
    return bool(OWNER_RE.search(text)) and not (
        PRIVATE_RE.search(text) or WORK_RE.search(text) or PERSONAL_ID_RE.search(text) or health_kinds(text)
        or OWNER_REPORT_RE.search(text) or needs_search(text) or owns(text, cmd_dir))


def maybe_owner(text: str, cmd_dir: str | Path) -> bool:
    """持ち主自身の話かもしれない。迷うものは True（外へ出さない側に倒す）"""
    return bool(PRIVATE_RE.search(text) or OWNER_RE.search(text) or PERSONAL_ID_RE.search(text)
                or health_kinds(text) or OWNER_REPORT_RE.search(text) or owns(text, cmd_dir))


# 作業（ファイル・コード・画面つきの返事）：道具を持っている Claude の仕事
WORK_RE = re.compile(
    r"追加|書いて|書き込|記載|記録して|つけて|消して|削除|直して|編集|変えて|保存|コミット|プッシュ|push|git|ギット"
    r"|ファイル|フォルダ|cmd|コマンド|リポジトリ|プロジェクト|テスト"
    r"|コード|ソース|プログラム|スクリプト|関数|バグ"
    # 変える頼み（「変える」「変えたら」「変更して」「直す」）と、Ray 自身の見た目の言葉。
    # 「ロゴを小文字にしよう」が Gemini に流れ「システムの設定上できません」と断られたので足した
    r"|変え[てるたよ]|変更|直[しすそ]|修正|書き換|小文字|大文字|ロゴ|表記|フォント|見た目|デザイン"
    r"|天気|おはよう|朝のまとめ|画面|見せて|表に|図に|図で"  # 天気・朝のまとめは画面つきで答える
    r"|表示|キャプチャ|スクショ|スクリーンショット"  # 「サイトのキャプチャーを表示できる？」は Ray 自身の話（調べものではない）
    # Gemini が「自分では無理」と返して回していた頼み（2026-12-05 にログから。Gemini を待つ数秒を省く）
    # 「今回のアップデート内容」「今日のレポート」「押せるように」「アプリアイコン設定して」「背景色」「効果音なくなってる」
    r"|アップデート|更新内容|レポート|(?:でき|押せ|見れ|出せ|選べ|開け|動け|使え)るように(?!な)|設定して|設定を|アイコン|背景|効果音"
    r"|ボタン|ダイアログ|ドラッグ|(?<![a-z])ui(?![a-z])",
    re.I,
)
# コードの生成・修正・レビュー：Claude より先に Codex へ（PRIVATE_RE に当たるものは除く。Codex にはコードだけを渡す）
CODE_RE = re.compile(
    # 「ソース」「レビュー」「テスト」「エラー」だけでは決めない（「ウェブサイトをソースに教えて」が Codex に回った）
    r"コード|プログラム|スクリプト|関数|メソッド|変数|バグ|リファクタ|デバッグ|実装|単体テスト|テストコード"
    r"|正規表現|コンパイル|ビルド|プルリク|ライブラリ|パイソン|python|javascript|ジャバスクリプト|typescript|swift",
    re.I,
)
# Claude の問いかけへの短い返事（「はい」「お願い」など）。前が Claude なら、続きとして Claude に回す
REPLY_RE = re.compile(r"^(はい|うん|ええ|いいよ|いいね|お願い|おねがい|頼む|たのむ|やって|そうして|それで|オッケー|OK|オーケー|許可|きょか|進めて"
                      r"|いいえ|いや|ううん|やめて|やめとく|いらない|大丈夫|だいじょうぶ|結構|けっこう)", re.I)
REPLY_MAX = 15
# 調べもの：Gemini に Google 検索で答えさせる（だめなら Claude の WebSearch）
SEARCH_RE = re.compile(r"調べ|検索|ググ|ニュース|最新|最近の|今年|値段|価格|いくら|店|レストラン|ウェブ|サイト|発売|営業時間"
                       # 施設の今のようす（「万葉倶楽部 改装とかやってんの？」が Gemini に回され、無理と返して Codex へ落ちた。2026-12-06）
                       r"|営業|改装|改修|リニューアル|閉店|開店|閉館|休館|休業|混雑|混んで"
                       # 場所探し（「ジムが使えるスパ施設を関東で見つけて」が Claude に回った。2026-12-06）
                       r"|見つけて|見つけ出|探して|さがして|探し出|おすすめの|オススメの|施設", re.I)
# AI の製品やサービスの話：新しく出るものが多く、覚えている知識で答えると作り話になる
# （「claude duet って何？」に無料枠が「対話に特化したモデル」と作って答えた。2026-12-11）
AI_NAME_RE = re.compile(r"claude|クロード|muse|ミューズ|duet|デュエット|gpt|gemini|ジェミニ|copilot|コパイロット|grok"
                        r"|(?<![a-z])ai(?![a-z])|エーアイ", re.I)
AI_ASK_RE = re.compile(r"って(?:何|なに|知って)|とは|何それ|似て|違う|違い|だよね|の[？?]$|使える|料金|無料|いつから")
# 場所の言葉：「近くの家系ラーメン教えて」のように「調べて」と言わない店探しも、調べものとして扱う（足したルール）
NEAR_RE = re.compile(r"近く|近所|この辺|このへん|周辺|駅前|駅の近く|最寄り")
# 深い検索：いくつもの情報源を比べる・まとめる。これだけは、これまでどおり Gemini の検索か Claude へ
# （ふだんの検索は、検索 API → 要約の受け皿（search.py）。Gemini の検索枠は温存する）
DEEP_SEARCH_RE = re.compile(
    r"比べ|比較|違い|どっちが|どちらが|どれが(?:いい|良い|おすすめ)|メリット|デメリット|長所|短所"
    r"|徹底|網羅|いろいろ調べ|色々調べ|詳しく調べ|くわしく調べ|まとめて調べ|総合的|複数の"
    # 条件に合う場所探しも、グーグル検索つきの Gemini へ（2026-12-06）
    r"|見つけて|見つけ出|探して|さがして|探し出|おすすめの|オススメの"
)
# 体調・健康の記録：Ray が Cmd から読んでローカルに渡す（外には出さない）
HEALTH_RES = {
    "body": re.compile(r"体重|気分|体調|健康|調子|太|痩|やせ|減量"),
    "habits": re.compile(r"習慣|毎日確認|続いて|サボ"),
    "workout": re.compile(r"筋トレ|トレーニング|運動|ベンチ|スクワット|デッド"),
}
# 天気：Ray が先に取って、画面と読み上げの両方に同じ結果を渡す（天気は公開の情報なので外に出してよい）
WEATHER_RE = re.compile(r"天気|気温|降水|傘")
MORNING_RE = re.compile(r"おはよう|朝のまとめ")
# ローカルに任せるのは、画面のいらない、あいさつ・お礼・ひとことの雑談・時刻だけ
# （説明は画面つきで答えるので Claude へ。7B は「@クロード」と返す決まりを守らないことがあるので、言葉で決める）
CHAT_RE = re.compile(
    r"^(こんにちは|こんばんは|おはよ|おやすみ|ありがと|おつかれ|お疲れ|よろしく|ただいま|元気|やあ|はじめまして"
    r"|今何時|いま何時|何時|今日は何日|今日何日|何日|何曜日|今日は何曜日)"
)
CHAT_MAX = 20  # これより長い文は、あいさつで始まっても質問とみなす

# 参照先の指定（プロンプト変換で Claude に添える、先に見る Cmd のファイル）
# 振り分けルールの延長：言葉とファイルの対応で決める（7B の推定には頼らない。Notes/音声連携.md「プロンプト変換はコードで支える」）
# {today} は今日のデイリー（YYYY/MM/DD/デイリー.md）。明日・来週の水曜・11月20日などの日付は said_dates でその日のデイリーにする
# ほかのファイルは Cmd にあるものだけ添える
REF_RULES: list[tuple[re.Pattern, list[str]]] = [
    (re.compile(r"体重|減量|ダイエット|痩|やせ|太"), ["Notes/体の記録.md", "Projects/減量.md"]),
    (re.compile(r"気分|体調|調子"), ["{today}", "Notes/体の記録.md"]),
    (re.compile(r"筋トレ|トレーニング|ベンチ|スクワット|デッド|ジム"),
     ["Notes/筋トレの記録.md", "Notes/筋トレの計画.md", "Data/kintore/sets.csv"]),
    (re.compile(r"習慣|毎日確認|続いて|サボ"), ["Notes/毎日確認.md", "{today}"]),
    (re.compile(r"家計|残高|明細|支払|口座|カード|お金|使った|出費|支出|収入|収支|給料"),
     ["Data/kakei.json", "Notes/家計の配分分析.md"]),
    (re.compile(r"貯金|貯め|引越|引っ越"), ["Projects/引越し貯金.md", "Notes/資産目標.md"]),
    (re.compile(r"資産|投資"), ["Notes/資産目標.md"]),
    (re.compile(r"副業|案件|クラウドワークス|ランサーズ"), ["Projects/副業.md"]),
    (re.compile(r"試験|応用情報|勉強"), ["Projects/応用情報技術者試験.md"]),
    (re.compile(r"服|クローゼット|コーデ"), ["Notes/クローゼット.md"]),
    (re.compile(r"レイ|Ray|音声|振り分け", re.I), ["Notes/音声連携.md"]),
    (re.compile(r"AIに頼|ＡＩに頼"), ["Notes/AIに頼むこと.md"]),
    (re.compile(r"インボックス|inbox", re.I), ["Inbox.md"]),
    (re.compile(r"やること|タスク|ToDo|todo", re.I), ["{today}", "Inbox.md"]),
    (re.compile(r"予定|カレンダー|今日|きょう|デイリー|日記|メモ"), ["{today}"]),
]
REF_MAX = 4  # 添えるファイルの数
_RELDAY_RE = re.compile(r"一昨日|おととい|明後日|あさって|今日|きょう|明日|あした|昨日|きのう")
_RELDAYS = {"一昨日": -2, "おととい": -2, "明後日": 2, "あさって": 2, "今日": 0, "きょう": 0,
            "明日": 1, "あした": 1, "昨日": -1, "きのう": -1}
_WEEKDAY_RE = re.compile(r"(今週|来週|再来週|先週)?の?([月火水木金土日])曜")
_MD_RE = re.compile(r"(?:(\d{4})[-/年])?(\d{1,2})[/月](\d{1,2})日?|(\d{4})-(\d{1,2})-(\d{1,2})")


def said_dates(text: str, now: datetime | None = None) -> list[str]:
    """発話の中の日付（明日、来週の水曜、11月20日、2026-11-20 など）を YYYY-MM-DD にする（出てきた順）"""
    t = unicodedata.normalize("NFKC", text)
    n = _now(now).date()
    out: list[tuple[int, str]] = []
    for m in _MD_RE.finditer(t):
        y, mo, da = (m.group(4), m.group(5), m.group(6)) if m.group(4) else (m.group(1), m.group(2), m.group(3))
        try:
            d = n.replace(year=int(y or n.year), month=int(mo), day=int(da))
        except ValueError:
            continue
        out.append((m.start(), d.isoformat()))
    for m in _RELDAY_RE.finditer(t):
        out.append((m.start(), (n + timedelta(days=_RELDAYS[m.group(0)])).isoformat()))
    for m in _WEEKDAY_RE.finditer(t):
        wd = WEEKDAYS.index(m.group(2))
        week = {"今週": 0, "来週": 1, "再来週": 2, "先週": -1}.get(m.group(1) or "")
        if week is None:  # 「水曜」だけ：今日から数えて次に来るその曜日
            d = n + timedelta(days=(wd - n.weekday()) % 7)
        else:
            d = n - timedelta(days=n.weekday()) + timedelta(days=7 * week + wd)
        out.append((m.start(), d.isoformat()))
    seen: list[str] = []
    for _, d in sorted(out):
        if d not in seen:
            seen.append(d)
    return seen


def ref_paths(text: str, cmd_dir: str | Path, now: datetime | None = None) -> list[str]:
    """発話の言葉から、Claude が先に見るとよい Cmd のファイルを決める（ルールの順。同じものは1回）"""
    root = Path(cmd_dir).expanduser()
    n = _now(now)
    days = {k: (n + timedelta(days=d)).strftime("%Y/%m/%d") + "/デイリー.md"
            for k, d in (("today", 0),)}
    found: list[str] = []

    def add(rel: str) -> None:
        if rel not in found and len(found) < REF_MAX:
            found.append(rel)

    dates = said_dates(text, n)
    for d in dates[:3]:  # 日付を言ったときは、その日のデイリー
        add(d.replace("-", "/") + "/デイリー.md")
    for rule, paths in REF_RULES:
        if rule.search(text):
            for p in paths:
                if p == "{today}" and dates:
                    continue  # 日付を言ったときは、その日のデイリーだけ（上で足した）
                if p.startswith("{"):
                    add(days[p.strip("{}")])  # デイリーは、まだ無くても添える（Claude が作る先）
                elif (root / p).exists():
                    add(p)
    # ノートやプロジェクトの名前をそのまま言ったときは、そのファイル
    for folder in ("Projects", "Notes"):
        d = root / folder
        if d.is_dir():
            for f in sorted(d.glob("*.md"), key=lambda f: -len(f.stem)):
                if len(f.stem) >= 2 and f.stem.lower() in text.lower():
                    add(f"{folder}/{f.name}")
    return found


def is_chat(text: str) -> bool:
    t = text.strip().lstrip("、。 ")
    return len(t) <= CHAT_MAX and bool(CHAT_RE.match(t))


# 詳しい説明は小さいモデルの苦手なので、ローカルを飛ばして Gemini へ
DEEP_RE = re.compile(r"詳しく|くわしく|詳細|しっかり説明")
_SENTENCE_END = re.compile(r"[。？！?!\n]")
SCENE_MARK = "@画面"
# Gemini はときどき「@画面 diagram」を「@diagram」と書く。これも画面の指示として受ける（「@クロード」と取り違えて答えを捨てていた）
# 「@note」のような短い書き方は、どの種類でも受ける（OpenCode＋Gemini が「@note」と書き、回す合図と取り違えていた）
_SHORT_SCENE = re.compile(r"^[@＠]\s*(steps|table|diagram|calc|web|sources|note|calendar|todos|habits|body|kakei"
                          r"|workout|weather|diff|text|chart)\b\s*")


# 体調の質問に出すパネル（先にあるほど優先。1つの返事に1枚）
HEALTH_PANELS = [
    ("workout", {"days": 90}),
    ("body", {"metric": "both", "days": 30}),
    ("habits", {"range": "week"}),
]


def panel_line(kind: str, params: dict) -> str:
    """画面の指示の行（app が読んでパネルを出す。読み上げはされない）"""
    return f"@画面 {kind} {json.dumps(params, ensure_ascii=False)}"


def health_panel(kinds: list[str]) -> str:
    for kind, params in HEALTH_PANELS:
        if kind in kinds:
            return panel_line(kind, params)
    return ""


def with_panel(on_text: Callable[[str], None], line: str) -> Callable[[str], None]:
    """最初の文を話すときに、パネルの指示を前につける（答えなかったときはパネルも出さない）"""
    state = {"first": bool(line)}

    def wrapped(sentence: str) -> None:
        if state["first"]:
            state["first"] = False
            on_text(f"{line}\n{sentence}")
        else:
            on_text(sentence)
    return wrapped


def is_weather(text: str) -> bool:
    """天気だけの質問か。予定や作業と混ざるとき、朝のまとめは、これまでどおり Claude"""
    return bool(WEATHER_RE.search(text) and not MORNING_RE.search(text) and not PRIVATE_RE.search(text)
                and not WORK_RE.search(text.replace("天気", "")))


def weather_date(text: str, now: datetime | None = None) -> str:
    dates = said_dates(text, now)
    return dates[0] if dates else _now(now).date().isoformat()


def weather_panel(text: str, now: datetime | None = None) -> str:
    return panel_line("weather", {"date": weather_date(text, now)})


def weather_text(cfg: dict, text: str, now: datetime | None = None) -> str:
    """画面と同じ天気の結果（同じ取得と使い回し）を、話す側に渡す短い文にする"""
    w = visuals.weather(cfg, {"date": weather_date(text, now), "every": 3})
    if w.get("error"):
        return f"{w['place']}の天気：取れませんでした。取れなかったと短く言う。天気の数字は作らない"
    hours = "、".join(f"{h['time'][:2]}時 {h['temp']}度 雨{h['pop']}パーセント {h['sky']}" for h in w["hours"])
    return (f"{w['place']}の{w['date']}の天気：いちばん高い気温 {w['max']}度、いちばん低い気温 {w['min']}度、"
            f"雨の確率は最大 {w['pop']}パーセント。3時間ごと：{hours}")


# 「11月の報告」「趣旨報告をして」：持ち主の記録のまとめを頼む言い方。無料枠は記録を持たず、数字を作ってしまう（2026-12-07）
OWNER_REPORT_RE = re.compile(r"\d{1,2}月.{0,6}(?:報告|まとめ|集計|振り返り)|(?:報告|集計)(?:して|を|お願い)|(?:報告|集計)$")
# 「Claudeに接続して」：Claude へ回してほしいという指定
# （2026-12-08：「クロードのソースコードに接続して」が、間に言葉が入って当たらず Codex に回った）
CLAUDE_CUE_RE = re.compile(r"(?:クロード|claude)[^。？?]{0,15}?(?:接続|つない|繋い|聞い|頼|回し|任せ|お願い)", re.I)
# レイ自身の仕組みを聞く・表示を変える頼み：無料枠は一般論を作ったり「以後そうします」と言ったりするので、Claude へ
# （2026-12-07：「アラームというカタカナいらない」に Groq が「以後省きます」と答えて何も変わらなかった）
RAY_SELF_RE = re.compile(r"(?:レイ|Ray)(?:の|って)[^。？?]{0,15}(?:仕組み|作り|コード|動き方|どうなって)"
                         r"|(?:表記|表示|文字|カタカナ|ボタン|ラベル)[^。？?]{0,8}(?:いらない|要らない|消して|けして|なくして|変えて|直して)", re.I)
# 金額を聞いていない質問に、金額つきで答えた無料枠の返事は、作り話のことが多い
AMOUNT_RE = re.compile(r"[0-9０-９一二三四五六七八九十百千万]+円")
ASKS_AMOUNT_RE = re.compile(r"円|いくら|値段|価格|料金|費用|相場|金額|ドル|為替|年収")


def needs_claude(text: str) -> bool:
    return bool(PRIVATE_RE.search(text) or WORK_RE.search(text) or OWNER_REPORT_RE.search(text))


def invented_amount(question: str, answer: str) -> bool:
    return bool(AMOUNT_RE.search(answer)) and not ASKS_AMOUNT_RE.search(question)


# 自分の計画・作ったものの話：Cmd に答えがあるので、Gemini の一般論にしない
# （「引っ越しの計画を話して」「頭痛予測アプリってどういう仕組みだっけ？」が、一般の説明になった）
OWN_TOPIC_RE = re.compile(r"引っ?越|貯金|副業|試験|応用情報|クローゼット|コーデ|資産|投資|欲しい物|欲しいもの|アプリ")
OWN_CUE_RE = re.compile(r"計画|設計|進捗|目標|残タスク|だっけ|でしたっけ|決めた|(?:私|わたし|僕|ぼく|俺|おれ|自分|うち)の")
OWN_TITLE_MIN = 5  # これより短い題（副業、減量など）は、ふつうの言葉と見分けられないので、題だけでは決めない


def owns(text: str, cmd_dir: str | Path) -> bool:
    """Cmd に書いてある、持ち主自身の計画や作ったものの話か"""
    if OWN_TOPIC_RE.search(text) and OWN_CUE_RE.search(text):
        return True
    root, t = Path(cmd_dir).expanduser(), text.lower()
    for pattern in ("Projects/*.md", "Notes/*.md", "Design/アプリ/*.md", "2*/*/*/*.md"):
        for f in root.glob(pattern):
            name = unicodedata.normalize("NFC", f.stem)  # Mac のファイル名は、濁点が分かれていることがある
            if len(name) >= OWN_TITLE_MIN and name != "デイリー" and name.lower() in t:
                return True
    return False


# Cmd に書いてあることを聞く言葉（読むだけの質問。OpenCode が受ける）
CMD_TOPIC_RE = re.compile(r"cmd|コマンド|プロジェクト|ノート|計画|設計|仕組み|アプリ|デザイン|決めた|だっけ|でしたっけ", re.I)
# 書き換え・作業の頼み（OpenCode は読むだけなので受けない。Aider・Codex へ）
EDIT_RE = re.compile(
    r"追加|書いて|書き込|記載|記録|つけて|消して|削除|直して|直す|編集|変え|変更|保存|コミット|プッシュ|push|修正|書き換"
    r"|作って|移して|まとめて書|足して|入れて|設定して|実装|ようにして|ようにしたい|るように(?!な)"
    # 2026-12-06：「筋トレアプリのメニューに反映して」が読むだけの質問になり、Codex が「更新できない」と断った
    r"|反映|更新して|アップデートして|適用|上書き|入れ替え|差し替え|置き換え|切り替えて|セットして|登録", re.I)


SCHEDULE_RE = re.compile(r"予定|カレンダー|スケジュール|今日|明日|今週|来週|週末|何日")
TODO_ASK_RE = re.compile(r"やること|タスク|期限|締め切り|しめきり|TODO", re.I)


MONEY_ASK_RE = re.compile(r"収支|家計|支出|収入|出費|内訳|黒字|赤字|使った")


def money_summary(root: Path, text: str) -> str:
    """家計を聞かれたら、月の合計・項目・週ごと・大きい支出を Ray が数えて渡す（データの先頭しか読めず、答えが浅かった。2026-12-07）"""
    import collections
    from . import visuals

    today = visuals.today()
    m = re.search(r"(\d{1,2})月", text)
    month = today.month if not m else int(m.group(1))
    year = today.year if month <= today.month else today.year - 1
    ym = f"{year}-{month:02d}"
    k = visuals.kakei(root, {"month": ym})
    if k.get("error"):
        return ""
    data = json.loads(visuals.read(root / "Data" / "kakei.json"))
    ex = [t for t in data.get("txs", []) if t.get("type") == "expense" and str(t.get("date", "")).startswith(ym)]
    weeks: collections.Counter = collections.Counter()
    for t in ex:
        weeks[(int(str(t["date"])[8:10]) - 1) // 7 + 1] += int(t.get("amount", 0))
    big = sorted(ex, key=lambda t: -int(t.get("amount", 0)))[:5]
    lines = [f"{ym} 収入 {k['income']}円、支出 {k['expense']}円、差し引き {k['income'] - k['expense']}円"]
    lines += [f"項目 {c['name']} {c['amount']}円" for c in k["categories"]]
    lines += [f"週 第{w}週（{(w - 1) * 7 + 1}日から） {a}円" for w, a in sorted(weeks.items())]
    lines += [f"大きい支出 {t['date']} {t['amount']}円 {str(t.get('memo', ''))[:20]}" for t in big]
    lines.append("注意：三菱UFJ・ゆうちょ側で払う家賃などは、この記録に入っていない")
    return "\n".join(lines)


# 「収支報告をして」「詳しく11月の家計」：Ray が数えて、画面4枚を自分で組む（Codex の気まぐれで1枚になっていた。2026-12-07）
MONEY_REPORT_RE = re.compile(
    r"(?:収支|家計|支出|収入|出費).{0,12}(?:報告|まとめ|教えて|詳し|くわし|どう)"
    r"|(?:報告|まとめ|詳し|くわし).{0,12}(?:収支|家計|支出|収入|出費)")


def _yen(n: int) -> str:
    n = abs(int(n))
    return f"{n // 10000}万{n % 10000:,}円" if n >= 10000 and n % 10000 else (f"{n // 10000}万円" if n >= 10000 else f"{n:,}円")


def money_scenes(root: Path, text: str) -> list[tuple[str, list[str]]]:
    """収支の報告：[(画面の指示の行, 話す文)] を最大4枚。数えられなければ []（ふつうの経路へ）"""
    import collections

    m = re.search(r"(\d{1,2})月", text)
    today = visuals.today()
    month = int(m.group(1)) if m else today.month
    ym = f"{today.year if month <= today.month else today.year - 1}-{month:02d}"
    k = visuals.kakei(root, {"month": ym})
    if k.get("error") or not k["expense"]:
        return []
    data = json.loads(visuals.read(root / "Data" / "kakei.json"))
    ex = [t for t in data.get("txs", []) if t.get("type") == "expense" and str(t.get("date", "")).startswith(ym)]
    weeks: collections.Counter = collections.Counter()
    for t in ex:
        weeks[(int(str(t["date"])[8:10]) - 1) // 7 + 1] += int(t.get("amount", 0))
    big = sorted(ex, key=lambda t: -int(t.get("amount", 0)))[:5]
    diff = k["income"] - k["expense"]
    top = k["categories"][0]
    top_week = max(weeks, key=weeks.get)
    labels = [f"{(w - 1) * 7 + 1}日〜" for w in sorted(weeks)]
    mm = f"{month}月"
    scenes = [
        (panel_line("kakei", {"month": ym}),
         [f"{mm}の収支は、{_yen(diff)}の{'赤字' if diff < 0 else '黒字'}です。",
          f"収入は{_yen(k['income'])}、支出は{_yen(k['expense'])}です。"]),
        (panel_line("chart", {"title": f"{mm}の支出（週ごと）", "type": "bar", "unit": "円", "labels": labels,
                              "series": [{"name": "支出", "values": [weeks[w] for w in sorted(weeks)]}]}),
         [f"いちばん多かったのは、{(top_week - 1) * 7 + 1}日からの週の{_yen(weeks[top_week])}です。"]),
    ]
    if len(big) >= 2:
        scenes.append((panel_line("table", {
            "title": f"{mm}の大きい支出", "columns": ["日付", "金額", "内容"],
            "rows": [[t["date"], _yen(t["amount"]), str(t.get("memo", ""))[:20]] for t in big], "highlight": [0, 1]}),
            [f"大きい支出の上位は、{big[0]['date'][5:].replace('-', '月')}日の{_yen(big[0]['amount'])}と、"
             f"{big[1]['date'][5:].replace('-', '月')}日の{_yen(big[1]['amount'])}です。"]))
    scenes.append((panel_line("chart", {
        "title": f"{mm}の支出（項目別）", "type": "bar", "unit": "円",
        "labels": [c["name"] for c in k["categories"][:6]],
        "series": [{"name": "支出", "values": [c["amount"] for c in k["categories"][:6]]}]}),
        [f"支出の{round(top['amount'] * 100 / k['expense'])}パーセントは、{top['name']}に分類されています。",
         "家賃など、別の口座で払う分は、この記録に入っていません。"]))
    return scenes


def gathered(cfg: dict, text: str) -> dict[str, str]:
    """予定・やることを聞かれたら、Ray が画面用に集めたもの（デイリーの予定・📅 の期限・やること）を先に渡す
    （先に見るファイルが決まらず、Codex が Cmd を探して18秒かかっていた）"""
    from . import visuals

    root = Path(cfg["cmd_dir"]).expanduser()
    out: dict[str, str] = {}
    try:
        if SCHEDULE_RE.search(text):
            today = visuals.today()
            start, end = today - timedelta(days=today.weekday()), today + timedelta(days=13)
            ev = [e for e in visuals.collect_events(root) if start.isoformat() <= e["date"] <= end.isoformat()]
            ev.sort(key=lambda e: (e["date"], e.get("start") or "99:99"))
            out["（レイが集めた予定と期限。今週の月曜から2週間）"] = "\n".join(
                f"{e['date']} {e.get('start') or ''} {e['title']}{'（済み）' if e.get('done') else ''}" for e in ev) or "なし"
        if MONEY_ASK_RE.search(text):
            s = money_summary(root, text)
            if s:
                out["（レイが数えた家計。この数をそのまま使う）"] = s
        if TODO_ASK_RE.search(text):
            d = visuals.todos(root, {"limit": 20})
            out["（レイが集めたやること。期限の近い順）"] = "\n".join(
                f"{i['due'] or '期限なし'} {i['title']}{'（' + i['project'] + '）' if i.get('project') else ''}"
                for i in d["items"]) or "なし"
    except Exception as e:  # 集められなくても、Codex が自分で探す
        print(f"予定・やることを先に集められませんでした：{e}")
    return out


# 書き換えにつながる言い方（記録・メモ・やることの追加など。EDIT_RE に無いもの）。これがあれば読むだけの質問にしない
WRITE_ASK_RE = re.compile(r"メモして|メモに|入れといて|しておいて|やっといて|登録|チェックして|済みにして|完了|終わった|やった")


def asks_cmd(text: str, cmd_dir: str | Path) -> bool:
    """機微でない、Cmd に書いてあることを聞く質問か（書き換え・コード・朝のまとめ・天気・機微な話は除く）"""
    if EDIT_RE.search(text) or is_sensitive(text) or MORNING_RE.search(text) or is_code(text) or is_weather(text):
        return False
    return bool(CMD_TOPIC_RE.search(text) or owns(text, cmd_dir))


def is_code(text: str) -> bool:
    """コードの話で、持ち主のデータ（お金・仕事・予定・メモ）を含まないもの"""
    return bool(CODE_RE.search(text)) and not PRIVATE_RE.search(text)


# Claude の問いかけの種類を見分ける（最後の一文で見る）
# 聞き返し：場所・機種・名前などを尋ねている。答えは何でも続きとして Claude へ（「ツープロ」「桜木町か港未来」）
ASKS_RE = re.compile(r"教えて|聞かせて|言って|ですか[？?]|ますか[？?]|でしょうか[？?]|どちら|どっち|どれ|どの|何|なに|いつ|どこ|誰|だれ|いくら")
# 申し出：「続きを話しましょうか？」「直してよいですか？」。こちらは「はい」などの返事か、続きとわかる発話だけ Claude へ
OFFER_RE = re.compile(r"(?:ましょう|しょう)か[？?]$|(?:よい|いい|よろしい)(?:です|でしょう)か[？?]$")
# 続きとわかる出だし（「で、どうなった」「いや、1400円で済んだから」「そして」）
FOLLOW_RE = re.compile(r"^(?:それ|その|そこ|そっち|じゃあ|じゃ、|では|で、|そして|あと|続き|つづき|さっき|先ほど|ごめん"
                       r"|はい|うん|ええ|いや|いいえ|ううん|お願い|おねがい)")
# 前の答えを指す言葉（「どうやってその制限を解除できる?」「この仕組みにした時のデメリット」）。どこにあっても続き
POINT_RE = re.compile(r"これ|この|それ|その|そこ|あれ|あの")
# 申し出に条件をつける答え（「ラーメン屋の写真だけでいい」「別の方法がいいな」「明日にして」）
TERMS_RE = re.compile(r"(?:で|が|に)(?:いい|良い|お願い)[よねな]?$|(?:に|で)して[よね]?$|だけ$")
# 申し出への短い受け答え（「始めよう」「出して」「進めてください」）。？で終わる新しい質問は除く
OFFER_REPLY_MAX = 10


def _last_sentence(answer: str) -> str:
    a = answer.strip().rstrip("」』）)")
    parts = [p for p in re.split(r"(?<=[。！!\n])", a) if p.strip()]
    return parts[-1].strip() if parts else a


def continues_claude(history: list[tuple[str, str, str]], text: str, by: str = "claude") -> bool:
    """直前に Claude が答えていて、今の発話がその続きなら、Claude に回す
    （「調べて直しましょうか？」→「はい」を Gemini が受けると、話の流れを知らずに噛み合わない）
    - 短い返事（「はい」「許可する」）は、いつでも続き
    - 聞き返し（「機種はスリープロですか？」）への答えは、何でも続き
    - 申し出（「続きを話しましょうか？」）のあとは、続きとわかる発話と短い受け答えだけ。
      ほかは新しい話としてふつうに振り分ける（何でも Claude に回すと、一度 Claude に行くと抜けにくかった）"""
    if not history or history[-1][2] != by:
        return False
    t = text.strip().lstrip("、。 ")
    if len(t) <= REPLY_MAX and REPLY_RE.match(t):
        return True
    last = _last_sentence(history[-1][1])
    if not last.endswith(("？", "?")):
        return False
    if OFFER_RE.search(last) and not ASKS_RE.search(OFFER_RE.sub("", last)):
        return bool(FOLLOW_RE.match(t) or POINT_RE.search(t) or TERMS_RE.search(t.rstrip("。！!"))) or (len(t) <= OFFER_REPLY_MAX and not t.endswith(("？", "?")))
    return True


# 前の答えを広げてほしい言い方（「詳しく教えて」「もっと」「具体的には」）。主語がなく、前の話を知らないと答えられない
MORE_RE = re.compile(r"詳しく|くわしく|もっと|具体|続き|つづき|他には|ほかには|ほかに|他に|内訳|何に使|やり方|方法|なぜ|どうして|理由|例えば|たとえば")
FOLLOWUP_MAX = 20


def is_followup(history: list[tuple[str, str, str]], text: str, by: str) -> bool:
    """直前を by（claude・codex_cmd）が答えていて、今の発話が主語のない短い続きなら True
    外の無料枠には、その答えを渡さない決まりなので、渡すと「何について？」と聞き返してしまう（2026-12-06）。同じ担当に回す"""
    if not history or history[-1][2] != by:
        return False
    t = text.strip().lstrip("、。 ")
    if len(t) > FOLLOWUP_MAX:
        return False
    return bool(FOLLOW_RE.match(t) or POINT_RE.search(t) or MORE_RE.search(t))


def needs_search(text: str) -> bool:
    return bool(SEARCH_RE.search(text) or NEAR_RE.search(text)
                or (AI_NAME_RE.search(text) and AI_ASK_RE.search(text)))


def needs_deep_search(text: str) -> bool:
    return bool(DEEP_SEARCH_RE.search(text))


# 筋トレの一般的なフォームの質問（持ち主の記録が要らない）：無料枠（Groq など）に任せてよい（2026-12-06 決定）
# 「記録・重さ・最近・メニュー」など持ち主のデータを匂わせる言葉が1つでもあれば、これまでどおり体調の話として扱う
EXERCISE_FORM_RE = re.compile(
    r"(?=.*(?:スクワット|デッド|ベンチ|カーフ|レイズ|ローイング|ランジ|懸垂|腕立て|腹筋|筋トレ|フォーム))"
    r".*(?:効[くいか]|フォーム|やり方|正しい|コツ|鍛え|痛|間違|なぜ|なんで|どこに)"
)
PERSONAL_RE = re.compile(
    r"私|わたし|自分の|俺|僕|記録|推移|最近|今日|昨日|先週|今週|前回|メニュー|計画|目標|何回|何キロ|重さ|伸び|体重|気分|体調|習慣|減量"
)


def is_exercise_form_question(text: str) -> bool:
    return bool(EXERCISE_FORM_RE.search(text)) and not PERSONAL_RE.search(text)


def health_kinds(text: str) -> list[str]:
    if is_exercise_form_question(text):
        return []
    return [k for k, r in HEALTH_RES.items() if r.search(text)]


def _now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(JST)).astimezone(JST)


def _now_text(now: datetime | None = None) -> str:
    n = _now(now)
    return f"{n.year}年{n.month}月{n.day}日（{WEEKDAYS[n.weekday()]}）{n.hour}時{n.minute}分"


# ---------------------------------------------------------------- 持ち主の記録を文にする

def asked_days(text: str) -> int:
    """聞かれた期間の日数。言っていなければ30日"""
    t = unicodedata.normalize("NFKC", text)
    m = re.search(r"(\d{1,2}|[一二三四])\s*(日間|週間|周間|か月|ヶ月|カ月|ヵ月|箇月)", t)
    if m:
        n = int(m.group(1)) if m.group(1).isdigit() else "一二三四".index(m.group(1)) + 1
        return max(1, min(90, n * {"日間": 1, "週間": 7, "周間": 7}.get(m.group(2), 30)))
    return 7 if re.search(r"今週|先週|週間|周間", t) else 30


def workout_days_text(rows: list[dict], days: int, today) -> str:
    """その期間にした筋トレ（日付の数・週あたりの回数。14日以内なら、セットも1つずつ）"""
    since = (today - timedelta(days=days - 1)).isoformat()
    rows = [r for r in rows if since <= r.get("date", "") <= today.isoformat()]
    dates = sorted({r["date"] for r in rows})
    rate = f"、週あたり{len(dates) * 7 / days:.1f}回" if days > 7 else ""
    out = [f"筋トレをした日（今日までの{days}日間で{len(dates)}日{rate}）：" + ("、".join(d[5:] for d in dates) or "なし")]
    if days <= 14:
        for d in dates:
            sets: dict[str, list[str]] = {}
            for r in rows:
                if r["date"] == d:
                    weight = f"{r['weight_kg']}キロ" if r.get("weight_kg") else "自重"
                    sets.setdefault(r.get("exercise", ""), []).append(
                        f"{weight}{r.get('reps', '')}回" + ("補助あり" if r.get("assisted") == "1" else ""))
            out.append(f"{d[5:]}のセット：" + "。".join(f"{ex} {'、'.join(v)}" for ex, v in sets.items()))
    return "\n".join(out)


def health_text(cfg: dict, kinds: list[str], days: int = 30) -> str:
    """体重・気分・習慣・筋トレの記録を、ローカルに渡す短い文にする（画面用の読み取りを使い回す）"""
    root = Path(cfg["cmd_dir"]).expanduser()
    out = []
    if "body" in kinds:
        b = visuals.body(root, {"days": 30})
        for s in b["series"]:
            pts = s["points"]
            if not pts:
                out.append(f"{s['name']}：この30日の記録なし")
                continue
            vals = "、".join(f"{p['date'][5:]} {p['value']}" for p in pts[-14:])
            change = f"（30日の変化 {s['change']:+}）" if "change" in s else ""
            out.append(f"{s['name']}（{s['unit']}）{change}：{vals}")
    if "habits" in kinds:
        h = visuals.habits(root, {"range": "week"})
        for r in h["habits"]:
            marks = "".join({"done": "○", "miss": "×", "none": "－", "off": "休"}[c["state"]] for c in r["cells"])
            out.append(f"習慣「{r['name']}」：この7日 {r['done']}／{r['due']}回、連続 {r['streak']}日、古い順に {marks}")
    if "workout" in kinds:
        w = visuals.workout(root, {"days": 90})
        if w.get("error"):
            out.append("筋トレ：記録なし")
        else:
            with (root / "Data" / "kintore" / "sets.csv").open(encoding="utf-8") as f:
                out.append(workout_days_text(list(csv.DictReader(f)), days, visuals.today()))
        for s in w.get("series", []) if days > 14 else []:  # 短い期間は、上のセットだけで足りる（期間の外の話をしない）
            pts = "、".join(f"{p['date'][5:]} {p['weight']}キロ" for p in s["points"][-5:])
            out.append(f"筋トレ「{s['name']}」の最近の重さ：{pts}")
    return "\n".join(out)


# ---------------------------------------------------------------- 文ごとに読み上げる

def scene_line(directive: str) -> str:
    """「@画面 table {"title":"ブロッコリーの栄養"…}」→「ブロッコリーの栄養を画面に出しました。」"""
    from .scenes import DIRECTIVE_RE, loads_loose

    m = DIRECTIVE_RE.match(directive)
    params = loads_loose(m[2]) if m and m[2] else {}
    result = re.sub(r"[^\w\u3000-\u30ff\u4e00-\u9fff、・ー.]", "", str(params.get("result") or ""))[:20]
    if m and m[1] == "calc" and result:
        return f"答えは{result}です。"  # 計算は、答えを言う
    title = str(params.get("title") or "").strip()
    title = re.sub(r"[^\w\u3000-\u30ff\u4e00-\u9fff、・ー]", "", title)[:30]
    return f"{title}を画面に出しました。" if title else "画面に出しました。"


class _Sentences:
    """流れてくる文字を文に区切って話す。最初の文の前に「@クロード」が来たら、他に回す合図"""

    def __init__(self, on_text: Callable[[str], None]):
        self.on_text = on_text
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
                line, self.buf = lead.split("\n", 1)
                self._flush_scene()
                self.scene = line.strip()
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
            self._flush_scene()
            self.scene, lead = lead.strip(), ""
        r = self._emit(lead)
        self.buf = ""
        if r == "go" and not self.spoken and self.scene:
            # 画面の指示だけで、話す文が無い（Groq に多い）：題から一言つけて、答えたことにする
            r = self._emit(scene_line(self.scene))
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
            system = GEMINI_PROMPT.format(now=_now_text(self.now()), rules=speak_rules(), data=(
                f"\n持ち主の体調・健康の記録（これを元に答える。聞かれた期間だけの話をする。数は書いてあるものをそのまま使い、自分で計算しない。無いことは無いと言う）：\n{data}" if data else ""))
            system += screen_lite(self.cfg, data)  # 説明や手順には、画面（手順・表・図）をつける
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
                "generationConfig": {"temperature": self.c["temperature"], "maxOutputTokens": 1024}}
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

class HybridBrain:
    """Brain と同じ形（ask / cancel）。会話の番号は自分で持ち、Claude のセッションは中で対応づける"""

    def __init__(self, cfg: dict, claude, local: LocalBrain | None = None, gemini: GeminiBrain | None = None,
                 rewriter: Rewriter | None = None, search: SearchBrain | None = None, codex=None,
                 free: FreeTierBrain | None = None, aider: AiderBrain | None = None, clock=time.monotonic,
                 opencode=None):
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
        # 作業の主役（aider.py）：機微でない Cmd の作業は Aider＋Groq → Codex → Claude
        self.aider = aider or AiderBrain(cfg)
        self.aider_limited_at: float | None = None
        # 調べ役（opencode.py）：機微でない Cmd についての質問は OpenCode＋Gemini 無料枠が読んで答える
        self.opencode = opencode or OpenCodeBrain(cfg)
        self.opencode_limited_at: float | None = None
        self.use_local = cfg["local"]["enabled"]
        self.local = local or LocalBrain(cfg)
        self.gemini = gemini or GeminiBrain(cfg)
        # 無料枠の多段（freetier.py）：Gemini のあとに Groq などを順に試す。声の即答は合わせて voice_max_tiers 段まで
        self.free = free or FreeTierBrain(cfg)
        # Claude に回す前の、ローカルでのプロンプト変換（rewrite.py。長い発話・長い履歴のときだけ）
        self.rewriter = rewriter or Rewriter(cfg, urlopen=self.local.urlopen)
        # 検索の受け皿（search.py）：検索 API → Gemini 無料枠で要約 → だめなら Claude
        self.search = search or SearchBrain(cfg, self.gemini)
        self.conv: str | None = None
        self.claude_session: str | None = None
        self.history: list[tuple[str, str, str]] = []  # (質問, 答え, 答えた頭脳)
        self.unseen: list[tuple[str, str]] = []         # Claude がまだ知らない、ほかで答えたやり取り
        self.cut = threading.Event()
        self.pick = ""       # チャットで選んだ頭（auto・groq などの無料枠の名前・gemini・claude）。Assistant.chatting が入れる
        self.pick_note = ""  # 選んだ頭で答えなかった理由（チャットの吹き出しの下に出す）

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
            answer = self.free.ask(history, text, on_text, max_tiers=1, data=data, cut=self.cut, only=first, timeout=timeout)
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
        answer = self.free.ask(history, text, on_text, max_tiers=budget, cut=self.cut, only=safe, timeout=timeout)
        self.wants_search = False
        if answer and self.free.last_by and not invented_amount(text, answer):
            print(f"（持ち主の話なので、学習しない段（{self.free.last_by}）だけに聞きました）")
            return self._done(text, answer, self.free.last_by)
        return None

    def _search(self, text: str, history: list[tuple[str, str]], on_text: Callable[[str], None]) -> tuple[Result | None, dict]:
        """調べもの：ふだんは検索 API → Gemini 無料枠で要約。要約できなければ Claude
        深い検索と、検索 API が使えないときは、これまでどおり Gemini の検索。だめなら Claude（WebSearch）"""
        deep = needs_deep_search(text)
        if (self.cfg.get("news") or {}).get("voice") and news.is_plain_news_ask(text):
            # 「ニュース教えて」：RSS から、重要な一般ニュース → 選んだ用語・別の出どころの知らせの順に話す（検索 API を使わない）
            try:
                lines = news.voice_digest(Path(self.cfg["cmd_dir"]).expanduser())
            except Exception as e:  # noqa: BLE001 読めなければ、これまでどおり検索で答える
                print(f"RSS のニュースを読めませんでした：{e}")
                lines = []
            if lines:
                for s in lines:
                    on_text(s)
                return self._done(text, "".join(lines), "news", search={"route": "rss"}), {"route": "rss"}
        if not deep:
            found = self.search.ask(text, history, on_text)
            search_log = found.log
            if found.answer:
                return self._done(text, found.answer, found.by, search=found.log), search_log
            if found.to_claude:
                deep = None  # Gemini の検索も飛ばして Claude へ
        else:
            search_log = {"route": "", "deep": True}
        if not self.cut.is_set() and deep is not None:
            answer = self.gemini.ask(history, text, on_text, search=True)
            if answer:
                search_log.update(route="gemini_search")
                return self._done(text, answer, "gemini", search=search_log), search_log
        search_log.setdefault("route", "")
        search_log["route"] = search_log["route"] or "claude"
        return None, search_log

    def _local_ready(self) -> bool:
        if not self.use_local:
            return False
        if self.local.loaded():
            return True
        self.local.warm()  # 次から使えるように読み込んでおく
        return False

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

    def ask(self, text: str, on_text: Callable[[str], None], session_id: str | None = None,
            confirmed: bool = False) -> Result:
        self.cut.clear()
        search_log = None  # 調べものなら、使った検索の経路（ログ用）
        if not session_id or session_id != self.conv:
            self.conv = uuid.uuid4().hex
            self.claude_session, self.history, self.unseen = None, [], []
        everything = [(q, a) for q, a, _ in self.history]
        # 外（Gemini・無料枠）に渡すのは、Claude と Cmd の Codex が答えたもの（お金・予定などを含みうる）を除いたやり取りだけ
        # 持ち主の話かもしれない頼み（maybe_owner）も、だれが答えたかによらず渡さない（2026-12-12）
        cmd_dir = self.cfg["cmd_dir"]
        outside_ok = [(q, a) for q, a, by in self.history
                      if by not in ("claude", "codex_cmd") and not maybe_owner(q, cmd_dir)]
        private = maybe_owner(text, cmd_dir)  # 持ち主の話かもしれない：外の段（無料枠・Gemini・検索）を飛ばす
        mine = personal(text)  # 自分・身近な人・体などの話：Cmd を読む外の段（OpenCode・Aider）も飛ばす
        tried_cmd = False  # Codex（Cmd）をもう試したか
        self.pick_note = ""
        pick = self.pick if chatting() else ""
        if pick == "chatgpt" and not confirmed:
            # チャットで ChatGPT を選んだ：ほかの段を飛ばして、Cmd の Codex（ChatGPT のアカウント）へ。だめなら、いつもの振り分け
            if text.startswith("添付画像"):
                self.pick_note = "画像つきの話なので、ChatGPTではなく、いつもの振り分けで答えました"
            elif self._codex_cmd_ready():
                tried_cmd = True
                res = self._ask_codex(text, on_text, everything, why="pick", where="cmd")
                if res:
                    return res
                if self.cut.is_set():
                    return Result(answer="", session_id=self.conv, is_error=True, by="codex")
                self.pick_note = "ChatGPTが答えられなかったので、いつもの振り分けで答えました"
            else:
                self.pick_note = "ChatGPTが使えなかったので、いつもの振り分けで答えました"
        elif pick and pick not in ("auto", "claude") and not confirmed:
            res = self._picked(text, outside_ok, on_text)
            if res:
                return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by=pick)

        # 「先ほどの話」：保存してある会話を読み直して、Claude にだけ渡す
        past = recall.recent(self.cfg) if not confirmed and recall.wants(text) else []
        # 添付画像は、画像を読める Claude に回す
        reply = not confirmed and (bool(past) or text.startswith("添付画像") or continues_claude(self.history, text)
                                   or is_followup(self.history, text, "claude"))
        reply = reply or (not confirmed and bool(CLAUDE_CUE_RE.search(text) or RAY_SELF_RE.search(text)))  # 「Claudeに接続して」・レイ自身の話：Claude へ
        reply = reply or (pick == "claude" and not confirmed)  # チャットで Claude を選んだ：ほかの段を飛ばして Claude へ
        # VS Code・ブラウザの操作：道具を持つ Claude へ
        reply = reply or (not confirmed and bool(pcops.wanted(self.cfg, text)))
        # 収支の報告：Ray が数えて、画面4枚を自分で組む（外へは出さない。話はコードで作るのでトークンも使わない）
        if not confirmed and not reply and MONEY_REPORT_RE.search(text) and not EDIT_RE.search(text):
            try:
                scenes = money_scenes(Path(self.cfg["cmd_dir"]).expanduser(), text)
            except Exception as e:  # 数えられなければ、ふつうの経路で答える
                print(f"収支の報告を組めませんでした：{e}")
                scenes = []
            if scenes:
                spoken, raw = [], []
                for line, sentences in scenes:
                    emit = with_panel(on_text, line)
                    for s in sentences:
                        emit(s)
                    spoken += sentences
                    raw.append(line + "\n" + "".join(sentences))
                answer = "".join(spoken)
                print("（Ray が数えて答えました：収支）")
                self.history.append((text, answer, "codex_cmd"))  # お金の話：外の無料枠に渡さない扱い
                self.unseen.append((text, answer))
                return Result(answer="\n".join(raw), session_id=self.conv, by="codex_cmd",
                              usage={"why": "money_report", "where": "ray"})
        # コードの話（と、Codex の問いかけへの返事）は、Claude より先に Codex へ。だめなら下で Claude
        if self.use_codex and not confirmed and not reply and (
                is_code(text) or continues_claude(self.history, text, by="codex")):
            res = self._ask_codex(text, on_text, outside_ok, why="code")
            if res:
                return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="codex")
        # Cmd の Codex の問いかけへの返事（「はい」「それで」）は、続きとして Codex（Cmd）へ
        if (self._codex_cmd_ready() and not confirmed and not reply
                and (continues_claude(self.history, text, by="codex_cmd") or is_followup(self.history, text, "codex_cmd"))):
            tried_cmd = True
            res = self._ask_codex(text, on_text, everything, why="continue", where="cmd")
            if res:
                return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="codex")
            reply = True  # 続きの話なので、軽い質問の段には回さず Claude へ
        reply = reply or (not confirmed and bool(CLAUDE_CUE_RE.search(text)))  # 「Claudeに接続して」：Claude へ
        if reply:
            pass  # Claude との話の続き（問いかけへの返事）：下で Claude へ
        elif not confirmed and is_weather(text):
            # 天気：Ray が先に取って画面を作り、同じ結果を話す側へ。話す側が無理なら Claude へ
            data = weather_text(self.cfg, text)
            panel = weather_panel(text)
            if self._local_ready():
                answer = self.local.ask(everything, text, with_panel(on_text, panel), data=data)
                if answer:
                    return self._done(text, answer, "local")
            if not self.cut.is_set() and not private:  # 「明日彼女と出かける」のような話は、天気でも外に出さない
                res = self._outside(outside_ok, text, with_panel(on_text, panel), data=data)
                if res:
                    return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="local")
        elif not confirmed and private and not needs_claude(text) and not health_kinds(text):
            # 悩み・身近な人などの話で、持ち主のデータが要らないもの：学習しない段（no_training）にだけ聞く
            if owner_talk_only(text, cmd_dir) and self.free.no_training():
                res = self._private_outside(outside_ok, text, on_text)
                if res:
                    return res
                if self.cut.is_set():
                    return Result(answer="", session_id=self.conv, is_error=True, by="local")
            else:
                print("（持ち主の話かもしれないので、外の段には渡さず、Codex か Claude に回します）")
        elif not confirmed and not needs_claude(text):
            kinds = health_kinds(text)
            if not kinds and owns(text, self.cfg["cmd_dir"]):
                pass  # 自分の計画・作ったものの話：Cmd を読める Claude へ
            elif kinds:
                # 体調・健康の記録：機微な内容なので、学習利用のある無料枠には渡さない（2026-12-04 決定）。Claude が答える
                # health_outside = true のときだけ、前の動き（Ray が読んで ローカル → Gemini → 無料枠）
                if self.use_local or self.cfg.get("free", {}).get("health_outside", False):
                    data = health_text(self.cfg, kinds, asked_days(text))
                    panel = health_panel(kinds)
                    if self._local_ready():
                        answer = self.local.ask(everything, text, with_panel(on_text, panel), data=data)
                        if answer:
                            return self._done(text, answer, "local")
                    if not self.cut.is_set() and self.cfg.get("free", {}).get("health_outside", False):
                        res = self._outside(outside_ok, text, with_panel(on_text, panel), data=data)
                        if res:
                            return res
            elif needs_search(text):
                res, search_log = self._search(text, outside_ok, on_text)
                if res:
                    return res
            else:
                if is_chat(text) and self._local_ready():
                    answer = self.local.ask(everything, text, on_text)
                    if answer:
                        return self._done(text, answer, "local")
                if not self.cut.is_set():
                    res = self._outside(outside_ok, text, on_text)
                    if res:
                        return res
                if not self.cut.is_set() and self.wants_search:
                    # 無料枠が「@検索」（今の情報を調べないと答えられない）と返した：Codex・Claude の前に検索の経路へ
                    # （2026-12-06：「万葉倶楽部 改装とかやってんの？」が「@クロード」で Codex に落ち、待たされた）
                    res, search_log = self._search(text, outside_ok, on_text)
                    if res:
                        return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="local")

        # 機微でない Cmd についての質問（読むだけ）は、まず OpenCode＋Gemini 無料枠（自分で Cmd を探して読む）
        if (not confirmed and not reply and not mine and self._opencode_ready() and asks_cmd(text, self.cfg["cmd_dir"])
                and not self.opencode.denied(ref_paths(tidy(text), self.cfg["cmd_dir"], self.rewriter.now()))):
            # 話から決まる「先に見るファイル」が読ませないもの（お金のタグなど）なら、OpenCode は飛ばす（読めずに回すだけ）
            res = self._ask_opencode(text, on_text, outside_ok)
            if res:
                return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="opencode")
        # 機微でない Cmd の作業は、まず Aider＋Groq（先に見るファイルが決まるときだけ。送る量を小さくするため）
        # 質問は受けない（OpenCode・Codex へ）。お金・仕事・体のタグのノートも渡さない（2026-12-05 に引越し貯金.md を
        # Groq に送り、しかも1分8,000トークンを超えて60秒待った）
        if not confirmed and not reply and not mine and self._aider_ready() and EDIT_RE.search(text):
            refs = ref_paths(tidy(text), self.cfg["cmd_dir"], self.rewriter.now())
            if refs and not is_sensitive(text, refs) and not self.opencode.denied(refs):
                res = self._ask_aider(text, on_text, refs, outside_ok)
                if res:
                    return res
                if self.cut.is_set():
                    return Result(answer="", session_id=self.conv, is_error=True, by="aider")
        # Claude の前に Codex（Cmd で作業）。作業も、お金・予定・メモ・体調の話も、まず Codex（2026-12-04 決定）
        # Claude との話の続き・「先ほどの話」・添付画像・確認への返事は Claude のまま
        if not tried_cmd and not confirmed and not reply and self._codex_cmd_ready():
            tried_cmd = True
            kinds = health_kinds(text)
            data = health_text(self.cfg, kinds, asked_days(text)) if kinds else ""
            files = None
            if not EDIT_RE.search(text) and not WRITE_ASK_RE.search(text):
                # 読むだけの質問：先に見るファイルを Ray が読んで渡す（Codex が探して読む往復を省く）
                from .codex import read_refs
                files = read_refs(Path(self.cfg["cmd_dir"]).expanduser(),
                                  ref_paths(tidy(text), self.cfg["cmd_dir"], self.rewriter.now()))
                files.update(gathered(self.cfg, text))
                if any("数えた家計" in k for k in files):
                    files.pop("Data/kakei.json", None)  # 先頭しか読めない生のデータより、数えた結果を渡す
            res = self._ask_codex(text, on_text, everything, why="cmd", where="cmd", data=data, files=files)
            if res:
                return res
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="codex")
        # Claude が上限のあいだは、Codex が受ける（起こしても上限の返事が来るだけ）
        if not tried_cmd and self._claude_resting() and self._may_fall_back(text, confirmed, reply):
            tried_cmd = True
            res = self._ask_codex(text, on_text, everything, why="claude_limit", where=self._fallback_where())
            if res:
                return res
        prompt = text
        if past:
            prompt = recall.prompt(text, past)
        elif self.unseen and not confirmed:
            lines = "\n".join(f"持ち主：{q}\nレイ：{a}" for q, a in self.unseen)
            prompt = f"（ここまでのやり取り）\n{lines}\n（今の質問）\n{text}"
        # Claude の起動には数秒かかるので、先にひとこと言って待たせる
        if not self.cut.is_set():
            on_text(CONNECTING)
        # Claude 行きと決まったあと：長い発話・長い履歴なら、ローカルで短い依頼に変換する（失敗したら原文のまま）
        # 問いかけへの短い返事（「はい」「許可する」）は変換しない。待ちが増え、「許可するって」が別の頼みに書き換わったことがある
        rw = None
        session = self.claude_session
        # 「はい」「許可する」のような返事だけを飛ばす（「それでお店はどこ？」のような続きの質問は変換する）
        yes_no = reply and len(text.strip()) <= REPLY_MAX and classify_reply(text) != "other"
        if not confirmed and not yes_no and not past:  # 読み直した会話は、縮めずに渡す
            # 参照先はコードのルールで決める（今の発話に無ければ、直前の質問から）
            # 下ごしらえした文で見る（言い直して消した日付や、呼びかけの「レイ」を拾わないため）
            now = self.rewriter.now()  # 変換と同じ「今」で日付を決める
            refs = ref_paths(tidy(text), self.cfg["cmd_dir"], now) or (
                ref_paths(tidy(everything[-1][0]), self.cfg["cmd_dir"], now) if everything else [])
            rw = self.rewriter.convert(text, everything, self.unseen, refs=refs,
                                       ready=lambda: self.use_local and self.local.loaded())
            if self.cut.is_set():
                return Result(answer="", session_id=self.conv, is_error=True, by="claude")
            if rw.prompt:
                prompt = rw.prompt
                if rw.fresh:
                    session = None  # 要約を渡して新しく始める（これまでの分を Claude に読み直させない）
                print(f"（ローカルで依頼を変換しました：{rw.log['before_chars']}→{rw.log['after_chars']}字）")
        if chatting():
            prompt = chat_note() + prompt  # 変換のあとに添える（変換で消えないように）
        started = time.monotonic()
        res = self.claude.ask(prompt, on_text, session_id=session, confirmed=confirmed)
        if is_limit(res) and not self.cut.is_set():
            # 5時間の上限：コードや一般の話なら Codex が受ける。持ち主のデータの話は、待ってもらう
            self.claude_limited_at = self.clock()
            print(f"Claude が上限を返しました：{res.answer[:80]}")
            if not tried_cmd and self._may_fall_back(text, confirmed, reply):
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
            res.usage.update(prompt_chars=len(prompt), resumed=bool(session),
                             wall_ms=int((time.monotonic() - started) * 1000))
        res.search = search_log
        if res.session_id:
            self.claude_session = res.session_id
            self.unseen = []
        if res.answer and not res.is_error:
            self.history.append((text, res.answer, "claude"))
        res.session_id = self.conv
        res.by = "claude"
        return res

    def _claude_resting(self) -> bool:
        if self.claude_limited_at is None:
            return False
        rest = self.cfg.get("codex", {}).get("limit_rest_min", 30) * 60
        return self.clock() - self.claude_limited_at < rest

    def _opencode_ready(self) -> bool:
        if not self.opencode.ready():
            return False
        rest = self.cfg.get("opencode", {}).get("rest_min", 30) * 60
        return self.opencode_limited_at is None or self.clock() - self.opencode_limited_at >= rest

    def _ask_opencode(self, text: str, on_text: Callable[[str], None],
                      history: list[tuple[str, str]]) -> Result | None:
        """OpenCode＋Gemini 無料枠で、Cmd を読んで答える。だめなら None（Aider・Codex・Claude へ）
        渡すやり取りは、Claude と Cmd の Codex が答えたもの（持ち主のデータを含みうる）を除いた分だけ"""
        if self.cut.is_set():
            return None
        n = self.cfg.get("opencode", {}).get("history", 4)
        res = self.opencode.ask(text, on_text, history=history[-n:] if n else [],
                                today=self.rewriter.now().strftime("%Y-%m-%d"))
        if getattr(self.opencode, "limited", False):
            self.opencode_limited_at = self.clock()
            print("OpenCode（Gemini）が上限を返しました（しばらく OpenCode は起こしません）")
        if res.is_error or not res.answer:
            return None
        self.opencode_limited_at = None
        print("（OpenCode で答えました）")
        if isinstance(res.usage, dict):
            res.usage["why"] = "cmd_question"
        self.history.append((text, res.answer, "opencode"))
        self.unseen.append((text, res.answer))
        res.session_id, res.by = self.conv, "opencode"
        return res

    def _aider_ready(self) -> bool:
        if not self.aider.ready():
            return False
        rest = self.cfg.get("aider", {}).get("rest_min", 60) * 60
        return self.aider_limited_at is None or self.clock() - self.aider_limited_at >= rest

    def _ask_aider(self, text: str, on_text: Callable[[str], None], refs: list[str],
                   history: list[tuple[str, str]]) -> Result | None:
        """Aider＋Groq に Cmd の作業をさせる。だめなら None（Codex・Claude へ）
        渡すやり取りは、Claude と Cmd の Codex が答えたもの（持ち主のデータを含みうる）を除いた分だけ"""
        if self.cut.is_set():
            return None
        n = self.cfg.get("aider", {}).get("history", 4)
        res = self.aider.ask(text, on_text, files=refs, history=history[-n:] if n else [],
                             today=self.rewriter.now().strftime("%Y-%m-%d"))
        if getattr(self.aider, "limited", False):
            self.aider_limited_at = self.clock()
            print("Aider（Groq）が上限を返しました（しばらく Aider は起こさず、Codex に回します）")
        if res.is_error or not res.answer:
            return None
        self.aider_limited_at = None
        print("（Aider で答えました）")
        if isinstance(res.usage, dict):
            res.usage["why"] = "cmd"
        self.history.append((text, res.answer, "aider"))
        self.unseen.append((text, res.answer))
        res.session_id, res.by = self.conv, "aider"
        return res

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
                   why: str, where: str = "self", data: str = "", files: dict[str, str] | None = None) -> Result | None:
        """Codex に聞く。答えられなければ None（呼んだ側が Claude へ回す）
        Ray のフォルダ（self）で動くときは、Claude と Cmd の Codex が答えたもの（お金・予定などを含みうる）を渡さない"""
        if self.cut.is_set() or self._codex_resting():
            return None
        if NEEDS_PERMISSION_RE.search(text):
            print("（許可のいる操作なので、Codex ではなく Claude に回します）")
            return None
        if where == "self":
            history = [(q, a) for q, a, by in self.history if by not in ("claude", "codex_cmd")]
        on_text(CONNECTING_CODEX)
        n = self.cfg.get("codex", {}).get("history", 4)
        kw = {"files": files} if files is not None else {}
        # 時間稼ぎ：Codex は終わるまで途中が見えない。長くかかるときだけ、声と画面で待ってもらう（2026-12-07）
        fillers = [threading.Timer(sec, lambda m=msg: None if self.cut.is_set() else on_text(m))
                   for sec, msg in CODEX_WAIT_WORDS]
        for t in fillers:
            t.daemon = True
            t.start()
        try:
            # 「書き換えが必要な頼みでした」は次へ回す合図。読み上げない（2026-12-09：声に出ていた）
            say = lambda t: None if "書き換えが必要な頼みでした" in t else on_text(t)  # noqa: E731
            res = self.codex.ask(text, say, history=history[-n:] if n else [], where=where, data=data, **kw)
        finally:
            for t in fillers:
                t.cancel()
        if getattr(self.codex, "limited", False):
            self.codex_limited_at = self.clock()
            print("Codex が上限を返しました（しばらく Codex は起こさず、Claude に回します）")
        if res.is_error or not res.answer:
            return None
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
        self.aider.cancel()
        self.rewriter.cancel()
        self.search.cancel()
        self.claude.cancel()
