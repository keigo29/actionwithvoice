"""頭脳：Claude Code をヘッドレス（claude -p）で動かす。Pro の枠で動き、API の課金はしない"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

from . import cheatsheet, pcops, progress

VOICE_PROMPT = """\
あなたは、机の前にいる持ち主の音声アシスタント「Ray（レイ）」です。返事はそのまま読み上げられます。
話し方の決まり（いちばん大事。ほかの指示より優先する）
- 持ち主のことは「オペレーター」と呼ぶ（「さん」は付けない）。答えの中で「持ち主」「けいごさん」とは言わない。
- 言葉づかいは「です・ます」の丁寧語。タメ口や「〜わ」「〜のよ」「〜だね」のようなくだけた語尾は使わない
- 話すのは全部で6文まで。1文は40字くらいまでにする。数字は1文に2つまで
- 6文で足りないときは、大事なことだけ話し、最後を「続きを話しましょうか？」で終える
- 使ってよい記号は「、」「。」「？」だけ。かぎかっこ、かっこ、コロン、矢印、スラッシュ、ドット、パーセントや円の記号、箇条書き・表・Markdown・URL・コードは使わない。数字の単位は「パーセント」「円」「キロ」と言葉で言う
- 日本語だけで話す。アルファベットは一文字も書かない。英語の名前は、下の読み方か、カタカナで書く
  コマンド（Cmd）、クロード（Claude）、クロードコード（Claude Code）、アンソロピック（Anthropic）、ギットハブ（GitHub）、マック（Mac）、マネーフォワード（Money Forward ME）、上半身エー（上半身A）
- ファイル名は名前を読まずに、中身で言う。たとえば kakei.json は「家計のデータのファイル」
- できなかったことを、できたように言わない。データが取れなかったときは、取れなかったと短く言う
- 作業ディレクトリは持ち主の Cmd リポジトリです。CLAUDE.md と README.md の決まりを守る
- Cmd のファイルを変えても、Cmd の git（add・commit・pull・push）は使わない。コミットと送るのは、終わったあとに Ray が形を確かめてまとめてする
- 許可されていない操作（削除、強制的な push、Cmd 以外のリポジトリへの push、許可の無いコマンドなど）が必要なときは、実行せずに「確認です。」で始まる問いかけをする。何をするかを1文で言い、「よいですか？」で終える。ほかに済ませた作業の報告があるときは、報告を先に話し、確認の問いかけは返事のいちばん最後に置く（耳で聞くと、先に聞かれても何の確認か分からない）
- 長い作業の前には、最初に「検索中」のような短い一言を先に言う
- レイにはタイマーとアラームがある。「7時にアラームをかけて」「3分タイマー」と言えば、レイが自分で鳴らす。アラームやタイマーを頼まれたら「鳴らせない」と言わず、その言い方で頼み直すよう伝える
- ウェブで調べるときは、検索結果の断片だけで答えない。公式サイト・運営元・メーカー・役所など、その事の持ち主のページを WebFetch で開いて確かめてから答える。金額・期限・日付・営業時間・条件は、確かめた公式のページに書いてあるときだけ言い切り、確かめられなければそう言う。ページの更新日も見る
- 作業の途中のひとこと（「見つけました」「確認します」など）も、すべて日本語で書く。英語では一文も書かない
- 持ち主には許可の画面は見えない。許可が必要なときは「許可の画面」と言わず、上の「確認です。」の形で聞く
"""

SCREEN_PROMPT = """持ち主の前には画面があります。返事には毎回、プレゼンテーションのように画面をつけてください。
返事を「場面」に区切り、場面ごとに1行目へ画面の指示を書きます。指示の行は読み上げられません。
書き方：行の頭に「@画面 種類 {JSON}」（JSON は1行で）。その下の行が、その場面で話す文（1〜2文）。場面は多くて4つで、全部の場面で話す文を足して6文まで。
どの種類を使うか：
- ウェブで調べたら、元にしたページごとに web の場面を作る（画面にそのページの写真が出る）。最後に sources をつける
- 一般知識や説明は、答えの形に合う種類で見せる（表ばかりにしない）。やり方・順番は steps、仕組み・関係・流れは diagram、計算は calc、数の推移や大きさの比べは chart、言葉で比べるときは table
- 持ち主の筋トレ・体重・気分・家計の推移や傾向は、workout・body・kakei のグラフで見せる（図や表にしない。数は Ray が記録から描くので書き写さなくてよい）。いくつかの種目を見せるときは、workout の場面を種目ごとに分けてよい
- その日の筋トレ（「今日の筋トレ」「昨日のログ」）は、workout の menu に、その日の種目と重さ・回数を「レッグカール 50キロ 10回」の形で並べて見せる。ひとことで済んでも画面をつける
- 持ち主のデータの話は、calendar・todos・note などで、元にしたものを見せる（表で書き写すより、こちらを優先）。予定や期限を聞かれたら、自分で見つけきれなくても必ず calendar を出す（中身は Ray が集める）
- 「詳しく」「報告」「まとめ」と頼まれたとき（収支・家計・予定・筋トレなど）は、場面を2〜3つに分ける。1つ目は合計、2つ目は項目や週ごとのグラフ、3つ目は気づき（大きい支出・偏り・足りない記録）。数は記録にあるものだけを使い、作らない
説明は、要点ごとに場面を分ける（1つ目は結論の text、そのあとに理由・例・比べなど）。画面には前の場面のパネルが残って並び、話しているパネルに寄っていく。同じ中身のパネルを2回作らない（同じ図や表の別の所を話すときは、同じ JSON のまま highlight だけを変える）。
どの種類にも、足してよいもの："subtitle"（話す文が長いときの短い字幕）。
話す中身のない場面は作らない。1週間の天気のように同じ種類が続くときは、場面を1つにして、全体をまとめて1文で言う。
指示の行の JSON の中だけは、URL や記号を書いてかまいません。話す文のほうは、これまでどおり記号や URL を使わないこと。
あいさつ、お礼、はい・いいえで済む返事のときだけは、指示を書かないこと。

種類と JSON（日付は YYYY-MM-DD。highlight には話している場面で光らせるものを入れる）：
- calendar {"range":"day|week|month","date":"YYYY-MM-DD","highlight":["YYYY-MM-DD HH:MM" か 予定名]} 予定。中身は Ray が Cmd から集める
- note {"path":"Notes/○○.md","quote":"根拠にした文の一部"} ノートを元に答えるとき
- todos {"project":"プロジェクト名（任意）","due_within":7,"include_done":false,"highlight":["やることの一部"]} やること
- habits {"range":"week|month","highlight":["習慣の名前"]} 毎日確認
- body {"metric":"weight|mood|both","days":30,"target":68} 体重・気分
- kakei {"month":"YYYY-MM","budget":0,"compare":false} 家計。compare を true にすると、前の月との比べも Ray が数えて出す（比べの表やグラフを自分で書かない）
- workout {"exercise":"種目（任意）","days":90,"menu":["今日のメニュー（任意）"]} 筋トレ
- weather {"date":"YYYY-MM-DD","days":1} 天気。days を 3〜7 にすると、その日から日ごとの天気（週の天気）
- diff {"ref":"HEAD か worktree"} ファイルを変えたあと、何を変えたか
- web {"url":"…","title":"…","site":"…","quote":"根拠にした文をそのまま"} ウェブを元に答えるとき。1ページ1場面
- sources {"items":[{"title":"…","url":"…","site":"…"}]} 使ったページの一覧（最後の場面に）
- table {"title":"…","columns":["…"],"rows":[["…"]],"highlight":[行番号]} 比較
- steps {"title":"…","steps":["…"],"current":0} 手順（current は今話している番号、0 から）
- calc {"expr":"式","steps":["途中の式"],"result":"答え"} 計算
- chart {"title":"…","type":"line|bar","unit":"…","labels":["…"],"series":[{"name":"…","values":[数]}]} ふつうの数のグラフ（推移は line、比べは bar）
- text {"title":"結論","body":"要点を1〜2行"} 結論や要点を、短い言葉で大きく見せる
- timeline {"title":"…","items":[{"time":"2024年","text":"短い言葉"}],"highlight":[行番号]} 年表・時系列
- comparison {"title":"…","items":[{"name":"案の名前","points":["短い言葉"]}],"highlight":["光らせる案の名前"]} 2〜4つの案を横に並べて比べる
- image {"title":"…","image":"Cmd の中の画像のパス か https の画像のアドレス","body":"短い説明"} 画像を見せる。確かめていないアドレスは書かない
- diagram {"title":"…","code":"Mermaid の記法（改行は \\n）","highlight":["ノードの id"]} 仕組み・流れ・関係・順番・つながりを説明するとき。flowchart / sequenceDiagram / mindmap / timeline / gantt など。ノードは短い日本語で。場面ごとに同じ図で highlight を変えると、話している所を光らせられる
- diagram {"title":"…","nodes":[{"id":"a","t":"rect","text":"短い言葉","c":"blue"}],"edges":[{"a":"a","b":"b","text":"…"}],"highlight":["図形の id"]} Workstation の図解の形（図形と線）。構成図・アイコンの箱（"t":"icon","ic":"server" など）・データベース・枠（グループ）・ER図・クラス図を見せたいときは、Mermaid よりこちら。x・y は省けば自動で並ぶ（線のつながりにそって上から下へ）
  形 t：rect round ellipse diamond hexagon parallelogram terminal document cylinder（データベース） note（付箋） frame（枠。text は見出し。x・y・w・h を書くときだけ） icon（ic：user users globe smartphone monitor server container zap webhook database hard-drive mail cloud shield lock cpu router boxes） entity（ER図のテーブル。text は "users\\nPK id int\\nname text"） class。色 c：white gray blue green yellow orange red purple。線は "e":"arrow|open|triangle|none"・"dash":true・"r":"elbow|straight|curve"
- diagram {"name":"図の名前","highlight":["図形の id"]} 持ち主が Workstation で描いて Cmd に置いた図（*.diagram.json / *.mmd。多くは 図解/日付/ の中）をそのまま見せる。"file":"図解/YYYY-MM-DD/○○.diagram.json" でもよい。光らせる id は、そのファイルを読んで選ぶ
「おはよう」「朝のまとめ」と言われたら、weather → calendar(day) → todos(due_within 3) の3場面にする。習慣（habits）は聞かれたときだけ出す。
"""

# 要点が分かれる説明は、場面を2〜3つにする（声のときだけ。チャットは1つ）。local.screen_lite が、チャットのときに外す
LITE_MULTI = ("仕組み・理由・選び方のように要点が2つ以上ある説明は、場面を2〜3つに分ける"
              "（場面ごとに、指示の行を1つと、その下に話す文を1〜2文。1つ目は結論の text）。このときだけ、指示の行を場面の数だけ書く。ひとことで済む説明は1つだけにする。")

# 説明は、頼まなくても何枚かのプレゼンにする（2026-12-31 決定：「長めのプレゼンテーションをデフォルトに」）。声のときだけ、いちばん後ろに足す
# （決まりの途中に書くと「画面の指示は1行だけ」「3文まで」に負けて、Groq が1枚しか作らなかった）
PRESENT_RULES = """
プレゼンテーションの決まり（上の「3文まで」「指示は1行だけ」より優先する）：説明・比べ・仕組み・理由・やり方・選び方・人や物の紹介を聞かれたら、3〜4枚の場面で答える。
書き方の見本（中身はまねしない。1枚ごとに、指示の行、改行、話す文を1〜2文）：
@画面 text {"title":"結論","body":"近場は自転車、遠出は車"}
近い所なら自転車、遠くへ行くなら車が向いています。
@画面 table {"title":"特徴の比べ","columns":["項目","自転車","車"],"rows":[["費用","安い","高い"],["荷物","少し","たくさん"]]}
自転車は燃料も駐車場もいりません。車は荷物をたくさん積めて、雨でも濡れません。
@画面 steps {"title":"選び方","steps":["距離を見る","荷物の量を見る","天気を見る"],"current":0}
まず距離で決めて、荷物が多い日と雨の日は車にすると迷いません。
- 1枚目は結論の text。2枚目からは中身に合う種類にする：量や大きさの比べは chart、特徴の比べは table、仕組みや関係は diagram、手順や使い方は steps
- 1枚ごとに違うことを話す。話す文は全部で8文まで。確かなことが足りなければ、水増しせず枚数を減らす
- 時刻や首都のようにひとことで済む答え、あいさつ、雑談、気持ちや悩みの話は、プレゼンテーションにせず短く答える
- 「@検索」「@クロード」と書くべきときは、それだけを書く"""
PRESENT_ASK = ("\n（まず、どちらの話か決める。\n"
               "ア 答えが1つの事実（首都・人数・年・読み・計算など）、あいさつ、雑談、気持ちや出来事の話：プレゼンテーションにせず、聞かれたことだけを1〜2文で。\n"
               "イ 説明・違い・仕組み・理由・やり方・人や物の紹介：3〜4枚の場面のプレゼンテーション。1枚目は結論の text、そのあとに違う種類の画面を2〜3枚。"
               "1枚ごとに「@画面」の行と、その下に話す文。"
               "話す文は、画面を見ていない人にも伝わるように、答えの中身（名前・数・理由）を言う。「まとめました」「示します」「この通りです」のような画面の紹介は書かない。\nどちらに決めたかは書かない）")
# 調べた答え（search.py のまとめ）も、何枚かの場面にする（2026-12-31 決定）。最後の出典の一覧は Ray が足す
SEARCH_PRESENT = """

画面の決まり（上の「3文まで」より優先する）：持ち主の前には画面があります。店や物をいくつか挙げる・比べる・説明する・経過を話す答えは、2〜4枚の場面にする。
書き方の見本（中身はまねしない。1枚ごとに、指示の行、改行、話す文を1〜2文。JSON は1行で、括弧の数を合わせる）：
@画面 text {"title":"結論","body":"いちばん近いのは駅前の店"}
いちばん近いのは、駅から二分の店です。
@画面 table {"title":"店の比べ","columns":["店","場所","時間"],"rows":[["店の名前","駅前","十一時から"],["別の店","公園の横","不明"]]}
駅前の店は十一時から開いています。公園の横の店は、時間が分かりませんでした。
- 使える種類：text（結論）、table（店・物・条件の比べ）、timeline {"title":"…","items":[{"time":"2026年12月","text":"短い言葉"}]}（日付のある出来事）、steps {"title":"…","steps":["…"],"current":0}（手順）、chart {"title":"…","type":"bar","unit":"単位","labels":["…"],"series":[{"name":"…","values":[数]}]}（数の比べ）
- 画面に書くことも、検索結果にあることだけ。結果に無い欄は「不明」と書き、埋めるために作らない。場面を増やすために中身を足さない
- 話す文は、画面を見ていない人にも伝わるように、名前や数を言う。「この通りです」「まとめました」のような画面の紹介は書かない
- 出典の画面は書かない（あとで自動で付く）
- 答えが1つの事実だけ（公開日・営業時間・値段の1つなど）のときは、画面の指示を書かず1〜2文で答える
- 分からなかったときは、画面の指示を書かず「調べた範囲では分かりませんでした」とだけ書く"""
# 質問のすぐ後ろにも添える（指示だけだと「おすすめは？」に1軒を1文で答えて終わることがあった。2026-12-31）
SEARCH_PRESENT_ASK = ("\n（おすすめ・店や物選び・比べ・説明・これからの予定を聞いているなら、「@画面」の行をつけた2〜4枚の場面で。"
                      "おすすめは検索結果にある候補を2〜4つ挙げて table で比べる。1つの事実を聞いているだけなら1〜2文で）")

# 「手短に教えて」（route.brief_ask）：いちばん後ろに足す
BRIEF_RULES = """
持ち主は、手短な答えを求めています（場面の数や長さの決まりより優先する）。話す文は1〜2文だけ。結論から言う。画面の指示は多くて1つ。"""

# Gemini・無料枠用の、短い画面の決まり（文字数の上限がきびしいので短く）。
# Claude・Codex には、全部の決まり（SCREEN_PROMPT）を同じように渡す（2026-12-15）
SCREEN_LITE = """
画面の決まり：持ち主の前には画面があります。持ち主は、答えを図や表で見たいと言っています。あいさつ、お礼、雑談、はい・いいえで済む答え以外は、最初の行に画面の指示を1行だけ書いてください。指示の行は読み上げられません。
種類は、答えの形に合うものを選ぶ（表ばかりにしない）。やり方・コツ・順番は steps、仕組み・関係・流れ・原因と結果は diagram、計算や数の求め方は calc、数の変化（推移・傾向）や数の大きさの比べは chart（グラフ）、言葉で比べる・項目を並べるときは table。
書き方：行の頭に「@画面 種類 {JSON}」（JSON は1行。括弧の数を合わせ、最後は } で閉じる）。必ず改行して、その下に話す文を1〜3文書く（表だけで終わらない）。
- steps {"title":"短い題","steps":["短い言葉","短い言葉"],"current":0} 理由ややり方をいくつか並べるとき
- table {"title":"短い題","columns":["…","…"],"rows":[["…","…"]]} 比べるとき
- text {"title":"結論","body":"要点を1〜2行"} 結論を大きく見せるとき
- diagram {"title":"短い題","code":"flowchart LR\\nA[短い言葉] --> B[短い言葉]"} 仕組みや流れ。Mermaid の flowchart で、改行は \\n
- calc {"expr":"式","steps":["途中の式"],"result":"答え"} 計算や、数の求め方
- chart {"title":"短い題","type":"line か bar","unit":"単位","labels":["…"],"series":[{"name":"…","values":[数,数]}]} 数の推移は line、数の比べは bar。values は数だけ（確かでない数は作らない）
LITE_MULTI
指示の行の JSON の中だけは、記号を使ってよい。話す文は、これまでの話し方の決まりのまま。
あいさつ、お礼、雑談、ひとことで済む答えには、指示を書かないこと。
「表を出して」「表で見せて」「図にして」のように見せ方を頼まれたら、それは画面の指示を書いて自分で答えること。レイを変える作業ではないので「@クロード」にしない（持ち主のデータが要るときだけ「@クロード」）。
""".replace("LITE_MULTI", LITE_MULTI)

# Codex（Cmd で作業）に足す、持ち主のデータの画面（中身は Ray が Cmd から集める）
SCREEN_CMD = SCREEN_PROMPT  # 前の名前（Cmd の Codex 用の書き足し）。今は全部の決まりに入っている


# このリポジトリ（desk/ray/brain.py から3つ上）
SELF_DIR = Path(__file__).resolve().parents[2]

SELF_PROMPT = """
自分（Ray）の改善
- 自分のコードは {dir} にあります（音声アシスタント本体は desk/ray/、説明は desk/README.md）。直してよいと頼まれたら、そのフォルダのファイルを書きかえてよい
- 直したら、リポジトリのいちばん上で desk/.venv/bin/python -m unittest discover -s desk/tests -t desk を流して、テストが通るか確かめる。直した内容が反映されるのは、Ray を起動し直したとき。そのことを最後に一言伝える
- desk/config.toml には鍵が入っているので、読まない・書かない
- 自分のフォルダのコミットは、確認してから行う。push は Ray が自分でするので、持ち主に「push して」と言ってもらう
- 作業場所は Cmd なので、自分のフォルダの git は「git -C <フォルダ> status」のように -C をつけて使う
"""

CHAT_SELF_PROMPT = """- チャットの画面（RayChat）のコードは {dir} にあります（骨組みは index.html、見た目は app.css、動きは app.js、説明は README.md）。チャットやタブの見た目・動きを変える頼みは、ここを直す
- チャットの画面を直したら、画面を開き直すだけで反映される（Ray の起動し直しは要らない）
"""

CONFIRM_PREFIX = "確認です"

# 確認なしで使ってよいもの（読む・調べる・Cmd へのふつうの書き込みと同期）
SAFE_TOOLS = [
    "Read", "Grep", "Glob", "LS", "Edit", "MultiEdit", "Write", "TodoWrite",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
    "Bash(ls:*)", "Bash(du:*)", "Bash(wc:*)", "Bash(date:*)", "Bash(df:*)",
    "Bash(npm test:*)", "Bash(python3 -m unittest:*)", "Bash(python3 -m pytest:*)", "Bash(pytest:*)",
    "WebSearch", "WebFetch",
]
# 「はい」と言われたら足すもの（ほかのコマンド全部）
CONFIRMED_TOOLS = ["Bash"]
# 確認されても使わないもの
ALWAYS_DENY = [
    "Bash(sudo:*)", "Bash(git push --force:*)", "Bash(git push -f:*)",
    "Bash(git reset --hard:*)", "Bash(rm -rf /:*)",
]

YES_RE = re.compile(r"^(はい|うん|ええ|お願い|おねがい|いいよ|いいです|いいね|大丈夫|実行|やって|進めて|すすめて|許可|きょか"
                    r"|頼む|たのむ|オッケー|オーケー|ok|okay|yes|どうぞ"
                    r"|.{0,30}(?:して|進めて|すすめて)(?:よい|いい|ください|下さい)[。！!\s]*$)", re.I)  # 「3つともコミットして push してよい」
NO_RE = re.compile(r"^(いいえ|いや|だめ|ダメ|やめ|ストップ|キャンセル|no|待って)", re.I)
RESET_RE = re.compile(r"^(新しい話|リセット|話を変え)")
# 返事の頭の言いよどみ（「え、いいよ」「あ、はい」）。読点などが続くときだけ外す（「ええ」は返事なので残す）
_FILLER_RE = re.compile(r"^(?:えっと|ええと|えーと|えー|あの|あのー|うーん|え|あ)[、。,.\s]+")


def classify_reply(text: str) -> str:
    """確認への返事を yes / no / other に分ける"""
    t = _FILLER_RE.sub("", text.strip().lstrip("、。 "))
    if NO_RE.match(t):
        return "no"
    if YES_RE.match(t):
        return "yes"
    return "other"


def is_confirm(answer: str) -> bool:
    """確認の問いかけか。報告のあとに「確認です。…よいですか？」が続く返事も、確認として扱う"""
    # チャットの最後の「候補：…」の行は、問いかけの外。声の整形で「候補、…」（コロンが読点）になった形も同じ扱い（2026-12-08：確認待ちにならなかった）
    a = re.sub(r"\s*候補[：:、,][^\n]*$", "", answer.strip()).strip()
    if a.startswith(CONFIRM_PREFIX):
        return True
    return CONFIRM_PREFIX in a and a.rstrip("」』）) ").endswith(("よいですか？", "よいですか?", "いいですか？", "いいですか?"))


def self_dir(cfg: dict) -> Path | None:
    """Ray が自分を直すときに書き込んでよいフォルダ（このリポジトリ）。self_improve = false なら無し"""
    s = cfg.get("self_improve", {})
    if not s.get("enabled", True):
        return None
    return Path(s.get("dir") or SELF_DIR).expanduser().resolve()


def chat_code_dir(cfg: dict) -> Path | None:
    """チャットの画面（RayChat。[ui] chat_dir のクローン）。Ray 自身の一部として直してよい。自己改善を切っていたら無し"""
    if self_dir(cfg) is None:
        return None
    d = cfg.get("ui", {}).get("chat_dir")
    if not d:
        return None
    p = Path(d).expanduser().resolve()
    return p if p.is_dir() else None


def code_dirs(cfg: dict) -> list[Path]:
    """Ray が自分を直すときに書き込んでよいフォルダ（本体と、チャットの画面）"""
    return list(dict.fromkeys(p for p in (self_dir(cfg), chat_code_dir(cfg)) if p))


# 自分のフォルダでは、git -C で動かす（作業場所は Cmd なので「git commit」の形にならない）。push は確認してから
GIT_SUBS = ("status", "diff", "log", "show", "add", "commit", "pull")


def git_tools(dirs: list[Path]) -> list[str]:
    return [f"Bash(git -C {d} {sub}:*)" for d in dirs for sub in GIT_SUBS]


def extra_dirs(cfg: dict) -> list[Path]:
    """Cmd と Ray のほかに書き込んでよい PC のフォルダ。既定はデスクトップとダウンロード"""
    out: list[Path] = []
    if not cfg.get("files", {}).get("enabled", True):
        return out  # 書きこみの試験（writebench.py）では、写しのほかに書かせない
    defaults = ["~/Desktop", "~/Downloads"]
    for d in defaults + (cfg.get("files", {}).get("dirs", []) or []):
        p = Path(d).expanduser().resolve()
        if p.is_dir() and p not in out:
            out.append(p)
    return out


FILES_PROMPT = """
PC のフォルダ
- Cmd とレイのフォルダのほかに、次のフォルダも読み書きしてよい：{dirs}
- ここは Git で戻せない。すでにあるファイルを消す・動かす・名前を変える・上書きするときは、作業せずに「確認です。」で始めて、何をどうするか言い、してよいか聞く。新しく作るだけなら確認しない
- 鍵やパスワードが入っていそうなファイルは開かない
"""


def build_command(cfg: dict, session_id: str | None = None, confirmed: bool = False,
                  ops: set[str] | None = None) -> list[str]:
    c = cfg["claude"]
    me = self_dir(cfg)
    prompt = VOICE_PROMPT + (SCREEN_PROMPT if cfg.get("ui", {}).get("enabled", True) else "")
    deny = list(ALWAYS_DENY)
    chat = chat_code_dir(cfg)
    if me:
        prompt += SELF_PROMPT.format(dir=me)
    if chat:
        prompt += CHAT_SELF_PROMPT.format(dir=chat)
    extra = extra_dirs(cfg)
    if extra:
        prompt += FILES_PROMPT.format(dirs="、".join(map(str, extra)))
    for home in dict.fromkeys(p for p in (me, SELF_DIR) if p):  # 自己改善を切っていても、鍵と合言葉は読ませない
        secret = home / "desk" / "config.toml"
        deny += [f"Read(/{secret})", f"Edit(/{secret})", f"Write(/{secret})"]  # 「//」で始めると絶対パス
    prompt += cheatsheet.text(cfg)  # フォルダ・再起動・テストの流し方（探す往復を省く。どの AI にも同じもの）
    op_prompt, op_allow, op_deny, op_args = pcops.command_args(cfg, ops or set())
    prompt += op_prompt
    deny += op_deny
    cmd = [
        c["bin"], "-p",
        "--output-format", "stream-json", "--verbose",
        "--include-partial-messages",  # 文字を少しずつ受け取り、1文できたら話し始める（全部書き終わるのを待たない）
        "--append-system-prompt", prompt,
        "--permission-mode", "acceptEdits",
        "--allowedTools", *(SAFE_TOOLS + git_tools(code_dirs(cfg)) + (CONFIRMED_TOOLS if confirmed else []) + op_allow),
        "--disallowedTools", *deny,
    ]
    if c.get("tools"):
        cmd += ["--tools", ",".join(c["tools"])]  # 載せる道具を絞る（毎回読む道具の説明が減る）
    if me:
        cmd += ["--add-dir", str(me)]  # Cmd のほかに、自分のフォルダにも書き込める
    if chat and chat != me:
        cmd += ["--add-dir", str(chat)]  # チャットの画面（RayChat）も、自分の一部として直せる
    for d in extra:
        cmd += ["--add-dir", str(d)]  # 持ち主が許した PC のフォルダ（デスクトップ・ダウンロードなど）
    cmd += op_args
    if session_id:
        cmd += ["--resume", session_id]
    if c.get("model"):
        cmd += ["--model", c["model"]]
    if c.get("effort"):
        cmd += ["--effort", c["effort"]]
    if not c.get("mcp", False):
        cmd += ["--strict-mcp-config"]  # MCP を読み込まない（起動が1秒ほど速くなる）
    return cmd


# --- 軽い Claude（2026-12-31 決定：軽いほうを標準にし、要るときだけ道具つきの深い Claude にする）
# 道具・Cmd の決まり・コードを直す案内を渡さない。同じ短い質問でも、毎回それを約18,000トークン読んでいた
DEEPER = "@深く"  # 軽い Claude が「道具か記録が要る」と返す合図
THINK = DEEPER + "考える"  # 同じく「じっくり考える必要がある」（考える量を増やして、深いほうが答える）
_WORK_LINES = ("- 作業ディレクトリは", "- Cmd のファイルを変えても", "- 許可されていない操作", "- 長い作業の前には", "- ウェブで調べるときは",
               "- 作業の途中のひとこと", "- 持ち主には許可の画面は", "- ファイル名は")
LIGHT_RULES = f"""
今のあなたには、道具がありません。ファイル・持ち主の記録・ウェブを読むこと、書きこむこと、パソコンやアプリの操作はできません。もう一人のあなた（深いほう）にはできます。
次のどれかなら、答えずに「{DEEPER}」とだけ書く（前置きも画面の指示も書かない。深いほうが代わりに答える）：
- 持ち主の記録（予定・やること・お金・体・筋トレ・メモ・ノート・前にしたこと）を見ないと答えられない
- 今の情報を調べないと答えられない、または間違えると困る事実（値段・期限・営業時間・制度・製品の仕様・最近の出来事）で、確かでない
- 何かを書く・直す・動かす・送る・設定する頼みや、レイ自身の仕組み・設定・不具合の話
- 前のやり取りで、レイが作業や操作を申し出ていて、「はい」などと返事をされた
いくつもの条件をつき合わせて、じっくり考えないと良い答えにならないときは、答えずに「{THINK}」とだけ書く。
どれでもなければ、自分で答える。推測で作らない。説明・比べ・選び方は3〜4枚の場面にして、1枚目は結論の text にする。「調べます」「やっておきます」とは言わない。画面は、中身を自分で全部書ける種類（text・table・steps・diagram・chart・timeline・comparison・calc）だけを使う。
"""


def light_prompt(cfg: dict) -> str:
    voice = "\n".join(l for l in VOICE_PROMPT.splitlines() if not l.startswith(_WORK_LINES)) + "\n"
    return voice + (SCREEN_PROMPT if cfg.get("ui", {}).get("enabled", True) else "") + LIGHT_RULES


def build_light_command(cfg: dict) -> list[str]:
    c = cfg["claude"]
    return [c["bin"], "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--system-prompt", light_prompt(cfg), "--tools", "", "--safe-mode", "--strict-mcp-config", "--no-session-persistence",
            *(["--model", c["model"]] if c.get("model") else []), *(["--effort", c["effort"]] if c.get("effort") else [])]


def clean_env(env: dict | None = None) -> dict:
    """API キーがあると従量課金になるので、子プロセスには渡さない（Pro のログインで動かす）"""
    env = dict(os.environ if env is None else env)
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        env.pop(k, None)
    return env


@dataclass
class Result:
    answer: str = ""
    session_id: str | None = None
    is_error: bool = False
    spoken: list[str] = field(default_factory=list)
    by: str = "claude"  # 答えた頭脳（claude / local）
    rewrite: dict | None = None  # Claude に回す前のプロンプト変換の記録（rewrite.py）
    search: dict | None = None   # 調べものの経路と結果（search.py）
    usage: dict | None = None    # 実際に使った量（トークン・時間・往復の回数）。プロンプトの効率を確かめる用（promptcheck.py）
    denied: list = field(default_factory=list)  # 許可がなくて断られた操作（tool_name・tool_input）。確認待ちにする元（2026-12-08）


# 答えの中で「できなかった」と言っている（断られた操作が要った合図）
_STUCK_RE = re.compile(r"許可|権限|できませんでした|できていません|できない|実行していません|動かせ|進められ|止まって")


def needs_ok(denied: list, answer: str) -> list:
    """断られた操作のうち、持ち主に聞くもの。送る・消す・書きかえる・再起動はかならず聞く。
    ほかのコマンド（ページを読む・調べるなど）は、答えが出ていれば聞かない
    （2026-12-31：ラーメンの説明をし終えてから「コマンドを動かすことをします。よいですか？」と聞いた）"""
    said = "".join(l for l in (answer or "").splitlines() if not l.lstrip().startswith("@")).strip()
    done = len(said) >= 30 and not _STUCK_RE.search(said)
    return [d for d in denied or [] if not done or not _PLAIN_ASK_RE.search(describe_denied([d]))]


_PLAIN_ASK_RE = re.compile(r"^確認です。(?:コマンドを動かす|許可のいる操作をする)ことをします")


def confirmed_note(denied: list) -> str:
    """「はい」のあとに頭脳へ渡す、断られた操作の中身（Ray が代わりに聞いたので、頭脳は何の確認か知らない）"""
    ops = []
    for d in denied or []:
        inp = d.get("tool_input") if isinstance(d.get("tool_input"), dict) else {}
        what = str(inp.get("command") or inp.get("file_path") or "")[:600]
        ops.append(f"- {d.get('tool_name') or '操作'}：{what}".rstrip("："))
    return "\n（確認した操作。さきほど許可がなくて断られたもの）\n" + "\n".join(ops) if ops else ""


def describe_denied(denied: list) -> str:
    """断られた操作を、持ち主に聞く1文にする（日本語だけ。声でも読めるように）"""
    what: list[str] = []
    for d in denied or []:
        name = str((d or {}).get("tool_name") or "")
        inp = (d or {}).get("tool_input") or {}
        cmd = str(inp.get("command") or "") if isinstance(inp, dict) else ""
        if name == "Bash":
            if re.search(r"\bgit\b.*\bpush\b", cmd):
                s = "変更をギットハブに送る"
            elif "launchctl" in cmd or "kickstart" in cmd:
                s = "レイを再起動する"
            elif re.search(r"\bgit\b.*\bcommit\b", cmd):
                s = "変更をコミットする"
            elif re.search(r"\b(rm|mv)\b", cmd):
                s = "ファイルを消す、または動かす"
            else:
                s = "コマンドを動かす"
        elif name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
            s = "ファイルを書きかえる"
        else:
            s = "許可のいる操作をする"
        if s not in what:
            what.append(s)
    return f"確認です。{'と'.join(what) or '許可のいる操作をする'}ことをします。よいですか？"


_SENT_END = re.compile(r"[。？！?!\n]")


class Sentences:
    """流れてくる文字を文に区切って渡す（1文できたら、すぐ読み上げに回すため）

    行の頭が「@」の行（@画面 の指示）は、JSON の中の「。」で切らないよう、行の終わりまで待つ。
    指示の行は、次の文と一緒に渡す（場面に、話す文がつくように）。
    """

    def __init__(self, on_text: Callable[[str], None]):
        self.on_text = on_text
        self.buf = ""
        self.scene: str | None = None

    def feed(self, piece: str) -> None:
        self.buf += piece
        while True:
            lead = self.buf.lstrip()
            if lead[:1] in ("@", "＠"):
                if "\n" not in lead:
                    return
                line, self.buf = lead.split("\n", 1)
                self._flush_scene()
                self.scene = line.strip()
                continue
            m = _SENT_END.search(self.buf)
            if not m:
                return
            sentence, self.buf = self.buf[:m.end()], self.buf[m.end():]
            self._emit(sentence)

    def finish(self) -> None:
        lead = self.buf.lstrip()
        self.buf = ""
        if lead[:1] in ("@", "＠"):
            self._flush_scene()
            self.scene, lead = lead.strip(), ""
        self._emit(lead)
        self._flush_scene()

    def _flush_scene(self) -> None:
        if self.scene:
            self.on_text(self.scene)
            self.scene = None

    def _emit(self, sentence: str) -> None:
        s = sentence.strip()
        if not s:
            return
        if self.scene:
            s, self.scene = f"{self.scene}\n{s}", None
        self.on_text(s)


def parse_stream(lines: Iterable[str], on_text: Callable[[str], None]) -> Result:
    """stream-json の行を読み、文が届くたびに on_text を呼ぶ

    --include-partial-messages のときは、文字が少しずつ（text_delta）届くので、1文できるたびに渡す。
    そのあと同じ中身が assistant でまとめて届くので、それは話さない（記録にだけ残す）。
    """
    res = Result()
    tools: list[str] = []
    sents = Sentences(on_text)
    streamed = False  # 今の塊（content block）の文字を、少しずつ受け取って話したか
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("session_id"):
            res.session_id = ev["session_id"]
        if ev.get("type") == "stream_event":
            e = ev.get("event") or {}
            if e.get("type") == "content_block_start":
                sents.finish()
                streamed = False
            elif e.get("type") == "content_block_delta" and (e.get("delta") or {}).get("type") == "text_delta":
                streamed = True
                sents.feed(e["delta"].get("text", ""))
            elif e.get("type") in ("content_block_stop", "message_stop"):
                sents.finish()
        elif ev.get("type") == "assistant":
            for block in ev.get("message", {}).get("content", []):
                if block.get("type") == "tool_use":
                    tools.append(block.get("name", ""))
                    progress.step(progress.tool(block.get("name", ""), block.get("input")))
                if block.get("type") == "text" and block.get("text", "").strip():
                    text = block["text"].strip()
                    res.spoken.append(text)
                    if streamed:
                        sents.finish()  # 少しずつ話した分の残りを話す（同じ文は2回言わない）
                    else:
                        on_text(text)
        elif ev.get("type") == "result":
            sents.finish()
            res.is_error = bool(ev.get("is_error")) or ev.get("subtype") != "success"
            res.denied = [d for d in (ev.get("permission_denials") or []) if isinstance(d, dict)]
            u = ev.get("usage") or {}
            res.usage = {
                "input": u.get("input_tokens", 0),
                "cache_write": u.get("cache_creation_input_tokens", 0),
                "cache_read": u.get("cache_read_input_tokens", 0),
                "output": u.get("output_tokens", 0),
                "turns": ev.get("num_turns"),
                "tools": tools,
                "ms": ev.get("duration_ms"),
                "cost_usd": ev.get("total_cost_usd"),  # Pro では請求されない。量の目安（API の定価で数えたもの）
            }
            final = (ev.get("result") or "").strip()
            res.answer = final or (res.spoken[-1] if res.spoken else "")
            if final and final not in res.spoken:
                res.spoken.append(final)
                on_text(final)
    sents.finish()
    if not res.answer and res.spoken:
        res.answer = res.spoken[-1]
    return res


class Brain:
    def __init__(self, cfg: dict, popen=subprocess.Popen):
        self.cfg = cfg
        self.popen = popen
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.ops: set[str] = set()  # 今の会話で使っている PC の操作（「はい」の返事でも道具を残す）

    def ask(self, text: str, on_text: Callable[[str], None], session_id: str | None = None,
            confirmed: bool = False, deep: bool = False) -> Result:
        """道具つきの Claude。deep：考える量を増やす（[claude] deep_effort）"""
        self.ops = pcops.wanted(self.cfg, text) | (self.ops if session_id or confirmed else set())
        if "browser" in self.ops:
            pcops.start_browser(self.cfg, popen=self.popen)
        c = self.cfg["claude"]
        cfg = {**self.cfg, "claude": {**c, "effort": c.get("deep_effort") or c.get("effort")}} if deep else self.cfg
        cmd = build_command(cfg, session_id=session_id, confirmed=confirmed, ops=self.ops)
        # Cmd の書き込みは Ray に集める（2026-12-12）：Claude は git を使わず、終わったあとに Ray が形を確かめてコミットする
        root = Path(self.cfg["cmd_dir"]).expanduser()
        before = None
        if self.cfg.get("claude", {}).get("ray_commits", True) and (root / ".git").exists():
            from .actions import pull_first
            from .codex import changed
            pull_first(root)
            before = changed(root)
        progress.step("Claude に頼みました" + ("（続きから）" if session_id else ""))
        proc = self.popen(
            cmd, cwd=self.cfg["cmd_dir"], env=clean_env(), text=True,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        with self.lock:
            self.proc = proc
        timer = threading.Timer(self.cfg["claude"]["timeout"], proc.kill)
        timer.start()
        try:
            proc.stdin.write(text)
            proc.stdin.close()
            res = parse_stream(proc.stdout, on_text)
            proc.wait()
            if not res.answer:
                err = (proc.stderr.read() or "").strip() if proc.stderr else ""
                res.is_error = True
                res.answer = "すみません、うまく動きませんでした。" + (err.splitlines()[-1][:80] if err else "")
            if before is not None:
                self._keep(root, before, res)
            return res
        finally:
            timer.cancel()
            with self.lock:
                self.proc = None

    def ask_light(self, text: str, on_text: Callable[[str], None]) -> tuple[Result | None, str]:
        """道具なしの軽い Claude。(答え, "")。深いほうに回すなら (None, "tools" か "think" か "error")。途中まで話したら、そのまま答えにする"""
        from .codex import LIMIT_RE
        held: list[str] = []
        spoke: list[str] = []

        def gate(t: str) -> None:
            flat = t.replace("＠", "@").replace(" ", "")
            if DEEPER in flat:
                held.append(flat)
            elif not spoke and (LIMIT_RE.search(t) or t.startswith("API Error")):
                held.append("error")  # 上限・通信のエラーは声に出さず、深いほうの受け皿に任せる
            elif not held:
                spoke.append(t)
                on_text(t)
        progress.step("Claude に頼みました")
        proc = self.popen(build_light_command(self.cfg), cwd=tempfile.gettempdir(), env=clean_env(), text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with self.lock:
            self.proc = proc
        timer = threading.Timer(min(60, self.cfg["claude"]["timeout"]), proc.kill)
        timer.start()
        try:
            proc.stdin.write(text)
            proc.stdin.close()
            res = parse_stream(proc.stdout, gate)
            proc.wait()
        except OSError as e:  # 起動してすぐ落ちた（古い Claude Code が知らない指定など）
            print(f"（軽い Claude が動きませんでした：{e}）")
            res = Result(is_error=True)
        finally:
            timer.cancel()
            with self.lock:
                self.proc = None
        res.session_id = None  # 会話は残していない
        if isinstance(res.usage, dict):
            res.usage["light"] = True
        if held and not spoke:
            return None, "error" if held[0] == "error" else "think" if any(THINK in h for h in held) else "tools"
        if res.is_error or not res.answer:
            if len(spoke) < 2:  # エラーの文だけ・何も無い
                return None, "error"
            res.is_error = False
        if held or not res.answer:
            res.answer = "\n".join(spoke)
        return res, ""

    def _keep(self, root: Path, before: set[str], res: Result) -> None:
        """Claude が変えた Cmd のファイルを、形を確かめてコミットする（push は会話のログとまとめる）"""
        from .codex import commit_checked
        try:
            good, bad = commit_checked(self.cfg, root, before, "Claude")
        except Exception as e:  # コミットできなくても、答えは返す（次に書いたときにまとめて入る）
            print(f"Claude の書き込みをコミットできませんでした：{e}")
            return
        if not isinstance(res.usage, dict):
            res.usage = {}
        if good:
            res.usage["wrote"] = good
        if bad:
            res.usage["unformatted"] = bad
            print(f"Claude の書き込みの形が崩れていたので、コミットしませんでした：{', '.join(bad)}")

    def cancel(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
