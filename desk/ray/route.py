"""振り分けの見分け：言葉のルールで、頼みの種類を決める（local.py から分けた。2026-12-12）

- ここには、文を見て種類を決める関数と、Ray が Cmd から読んで渡すデータ（天気・体調・家計）の下ごしらえを置く
- 「どの段に回すか」の順番は local.py の HybridBrain.STAGES。ここは「何の話か」だけを決める
- 持ち主の話かどうか（外に出してよいか）：maybe_owner・personal・owner_talk_only・is_sensitive
"""

from __future__ import annotations

import csv
import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import facecheck, hours, visuals

JST = timezone(timedelta(hours=9))
WEEKDAYS = "月火水木金土日"

# 聞くまでもなく Claude に回すもの
# 持ち主のデータ（お金の詳細・仕事の機密・予定やメモ）：決めた線引きで、外（Gemini）には出さない
PRIVATE_RE = re.compile(
    r"予定|カレンダー|やること|タスク|家計|お金|残高|明細|給料|口座|カード|支払|収支|収入|支出|出費|黒字|赤字"
    r"|仕事|会社|職場|クライアント|顧客|機密"
    r"|デイリー|日記|メモ|ノート|インボックス|inbox"
    # 「〇〇を買う予算はある？」：持ち主のお金の話（2026-12-21：検索だけで値段を答え、Cmd の家計を見なかった）
    r"|予算|買える|買って(?:も)?(?:いい|大丈夫)|買う余裕|余裕(?:が|は)?ある|手が届く|お小遣い"
    # 家計の項目（「今月の食費は？」が Gemini とウェブ検索に出ていた。2026-12-21）
    r"|食費|外食費|日用品費|光熱費|水道代|電気代|ガス代|通信費|家賃|生活費|固定費|交際費|小遣い|サブスク",
    re.I,
)
# 機微な内容（お金・予定・体調・仕事）：学習や記録の扱いを確かめていない段には渡さない
# PRIVATE_RE より狭い（やること・メモ・インボックスへの書き込みは、機微でない Cmd の作業なので入れない）
SENSITIVE_RE = re.compile(
    r"予定|カレンダー|家計|お金|残高|明細|給料|口座|カード|支払|資産|投資|貯金|収支|収入|支出|出費|黒字|赤字|予算|買える|余裕"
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
# 当たったら、学習に使われうる外の段（無料枠・Gemini・検索）には渡さず、Codex（Cmd）か Claude が答える。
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
    """自分・身近な人・気持ち・体・暮らしの事情・個人を特定できるものの話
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
    # 天気・朝のまとめは画面つきで答える。「おはよう」は、それだけの文（朝のまとめ）のときだけ（BRIEF_RE）。
    # 「お、起きたじゃん。おはようれ。」のような雑談まで Codex に回り7秒待たせていた（2026-12-21）
    r"|天気|朝のまとめ|画面|見せて|表に|図に|図で"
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
    "face": facecheck.TOPIC_RE,  # 顔チェックの心拍（健康の記録。学習しない段も含めて、無料枠には渡さない）
    "workout": re.compile(r"筋トレ|トレーニング|運動|ベンチ|スクワット|デッド"),
}
# 天気：Ray が先に取って、画面と読み上げの両方に同じ結果を渡す（天気は公開の情報なので外に出してよい）
# 「今横浜は雪降ってる？」が検索に回り「分かりませんでした」になった（2026-12-21）。降る・晴れる・曇るも天気
WEATHER_RE = re.compile(r"天気|気温|降水|傘|雪(?:が|は|って)?(?:降|積も)|雨(?:が|は|って)?(?:降|やむ|止む|上が)|降って(?:る|い|き)|降りそう|降るかな"
                        r"|晴れ(?:る|て|そう)|曇(?:り|る|って)")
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
    (re.compile(r"カロリー|kcal|食事|食べ|栄養|たんぱく|タンパク|PFC|脂質|炭水化物", re.I), ["Notes/食事ログ.md"]),
    (re.compile(r"筋トレ|トレーニング|ベンチ|スクワット|デッド|ジム"),
     ["Notes/筋トレの記録.md", "Notes/筋トレの計画.md", "Data/kintore/sets.csv"]),
    (re.compile(r"習慣|毎日確認|続いて|サボ"), ["Notes/毎日確認.md", "{today}"]),
    (re.compile(r"家計|残高|明細|支払|口座|カード|お金|使った|出費|支出|収入|収支|給料|食費|光熱費|通信費|生活費|固定費|交際費|サブスク"),
     ["Data/kakei.json", "Notes/家計の配分分析.md"]),
    (re.compile(r"貯金|貯め|引越|引っ越"), ["Projects/引越し貯金.md", "Notes/資産目標.md"]),
    (re.compile(r"予算|買える|買う余裕|余裕(?:が|は)?ある|買って(?:も)?(?:いい|大丈夫)"),
     ["Data/kakei.json", "Projects/引越し貯金.md", "Notes/家計の配分分析.md"]),
    (re.compile(r"資産|投資"), ["Notes/資産目標.md"]),
    (re.compile(r"副業|案件|クラウドワークス|ランサーズ"), ["Projects/副業.md"]),
    (re.compile(r"試験|応用情報|勉強"), ["Projects/応用情報技術者試験.md"]),
    (re.compile(r"服|クローゼット|コーデ"), ["Notes/クローゼット.md"]),
    (re.compile(r"レイ|Ray|音声|振り分け", re.I), ["Notes/音声連携.md"]),
    (re.compile(r"AIに頼|ＡＩに頼"), ["Notes/AIに頼むこと.md"]),
    (re.compile(r"インボックス|inbox", re.I), ["Inbox.md"]),
    # 「cmdのしくみについて教えて」に「まだ確認できていません」と答えた（2026-12-31）
    (re.compile(r"(?:cmd|コマンド)(?:の|って|とは|について).{0,8}(?:しくみ|仕組み|構成|使い方|ルール|決まり|何|なに|$)", re.I), ["README.md", "Notes/はじめに.md", "CLAUDE.md"]),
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
# 「@note」のような短い書き方は、どの種類でも受ける（「@note」を、回す合図と取り違えたことがある）
_SHORT_SCENE = re.compile(r"^[@＠]\s*(steps|table|diagram|calc|web|sources|note|calendar|todos|habits|body|kakei"
                          r"|workout|weather|diff|text|chart|image|link|timeline|comparison)\b\s*")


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
                         # 「あなたの頭脳は？」に、Groq が「OpenAI が開発した」と、検索がゲームの能力値を答えた（2026-12-31）
                         r"|(?:(?<![ァ-ヶー])レイ|(?<![A-Za-z-])Ray|あなた|きみ|君|お前)(?:の|って|は)?(?:頭脳|脳みそ|AI|エーアイ|モデル|中身|エンジン)"
                         r"|(?:(?<![ァ-ヶー])レイ|(?<![A-Za-z-])Ray|あなた|きみ|君|お前)(?:は|って)[^。？?]{0,6}(?:何の|なんの|どの|どんな)(?:AI|エーアイ|モデル)"
                         r"|(?:表記|表示|文字|カタカナ|ボタン|ラベル)[^。？?]{0,8}(?:いらない|要らない|消して|けして|なくして|変えて|直して)", re.I)
# 金額を聞いていない質問に、金額つきで答えた無料枠の返事は、作り話のことが多い
AMOUNT_RE = re.compile(r"[0-9０-９一二三四五六七八九十百千万]+円")
ASKS_AMOUNT_RE = re.compile(r"円|いくら|値段|価格|料金|費用|相場|金額|ドル|為替|年収")


# 「おはよう」だけの文：朝のまとめ（画面つき）。雑談の中の「おはよう」は含めない
BRIEF_RE = re.compile(r"^(?:おはよう(?:ございます)?)[。.!！]?$")


def needs_claude(text: str) -> bool:
    return bool(PRIVATE_RE.search(text) or WORK_RE.search(text) or OWNER_REPORT_RE.search(text)
                or BRIEF_RE.match(text.strip()))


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


# Cmd に書いてあることを聞く言葉（読むだけの質問）
CMD_TOPIC_RE = re.compile(r"cmd|コマンド|プロジェクト|ノート|計画|設計|仕組み|アプリ|デザイン|決めた|だっけ|でしたっけ", re.I)
# 書き換え・作業の頼み
EDIT_RE = re.compile(
    r"追加|書いて|書き込|記載|記録|つけて|消して|削除|直して|直す|編集|変え|変更|保存|コミット|プッシュ|push|修正|書き換"
    r"|作って|作りたい|作成|移して|まとめて書|足して|入れて|設定して|実装|ようにして|ようにしたい|るように(?!な)"
    # 2026-12-06：「筋トレアプリのメニューに反映して」が読むだけの質問になり、Codex が「更新できない」と断った
    r"|反映|更新して|アップデートして|適用|上書き|入れ替え|差し替え|置き換え|切り替えて|セットして|登録", re.I)


# 書きこむ頼みだと、はっきり分かる言い方。EDIT_RE は「筋トレの記録を見せて」の「記録」にも当たるので、分けておく
WRITE_CMD_RE = re.compile(
    r"記録(?:して|しと|を?(?:つけ|付け|残し))|メモ(?:して|しと|っと|っといて|に(?:書|残|足|入れ))|書いて|書いと|書き込|書き換"
    r"|(?:追加|登録|保存|変更|修正|更新|削除)(?:して|しと|を?お願い)|(?:つけ|付け|消し|直し|変え|足し|移し)(?:て|と(?:いて|く))")


SCHEDULE_RE = re.compile(r"予定|カレンダー|スケジュール|今日|明日|今週|来週|週末|何日")
TODO_ASK_RE = re.compile(r"やること|タスク|期限|締め切り|しめきり|TODO", re.I)


MONEY_ASK_RE = re.compile(r"収支|家計|支出|収入|出費|内訳|黒字|赤字|使った|予算|買える|買う余裕|余裕(?:が|は)?ある"
                          r"|食費|外食費|日用品費|光熱費|通信費|生活費|固定費|交際費|小遣い|サブスク")
# 「〇〇を買う予算はある？」「〇〇買える？」：〇〇（物の名前）だけを外で調べて値段を知る（持ち主の言葉は外に出さない）
AFFORD_RE = re.compile(r"^(?P<item>.{2,30}?)(?:を|って|は)?(?:買う(?:予算|余裕|お金)|買える|買って(?:も)?(?:いい|大丈夫))")


def money_summary(root: Path, text: str) -> str:
    """家計を聞かれたら、言われた月（なければ今月）を Ray が数えて渡す"""
    from . import visuals

    today = visuals.today()
    m = re.search(r"(\d{1,2})月", text)
    month = today.month if not m else int(m.group(1))
    year = today.year if month <= today.month else today.year - 1
    return money_month(root, f"{year}-{month:02d}")


def money_month(root: Path, ym: str) -> str:
    """月の合計・項目・週ごと・大きい支出（データの先頭しか読めず、答えが浅かった。2026-12-07）"""
    import collections
    from . import visuals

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
MORE_RE = re.compile(r"詳しく|くわしく|もっと|具体|続き|つづき|他には|ほかには|ほかに|他に|他の|ほかの|内訳|何に使|やり方|方法|なぜ|どうして|理由|例えば|たとえば")
FOLLOWUP_MAX = 20


def is_followup(history: list[tuple[str, str, str]], text: str, by: str) -> bool:
    """直前を by（claude・codex_cmd）が答えていて、今の発話が主語のない短い続きなら True
    外の無料枠には、その答えを渡さない決まりなので、渡すと「何について？」と聞き返してしまう（2026-12-06）。同じ担当に回す"""
    if not history or history[-1][2] != by:
        return False
    t = text.strip().lstrip("、。 ")
    if len(t) > FOLLOWUP_MAX:
        return False
    if FOLLOW_RE.match(t) or POINT_RE.search(t) or MORE_RE.search(t):
        return True
    asked, answer = history[-1][0], history[-1][1]
    # URL を送ったあとの「投稿の返信は？」「コメントは何て？」：送ったページの続き（2026-12-24：groq に回って噛み合わなかった）
    if URL_RE.search(asked) and PAGE_RE.search(t):
        return True
    # 前の答えに出てきた言葉を、主語にしている（「投稿の返信は？」「ブレンダーは何個？」）
    return any(w in answer for w in _words(t))


# 送ったページ（投稿・記事・動画）の中身を指す言葉
PAGE_RE = re.compile(r"投稿|動画|リール|記事|ページ|サイト|コメント|返信|リプ|字幕|説明|キャプション|ハッシュタグ|いいね|再生"
                     r"|作者|投稿者|この人|その人|書いた人")
# 前の答えと同じ言葉か見るときに、数えない言葉（どの話にも出る）
_COMMON = {"今日", "明日", "昨日", "今週", "来週", "時間", "天気", "予定", "記録", "持ち主", "自分", "ください", "ありますか",
           "します", "ます", "です", "でした", "どんな", "なに", "何", "教え", "どう", "いくら", "いくつ"}


def _words(text: str) -> list[str]:
    """漢字・カタカナ・英字の2文字以上のかたまり（よくある言葉は除く）"""
    return [w for w in re.findall(r"[\u4e00-\u9fff々]{2,}|[\u30a0-\u30ffー]{2,}|[A-Za-z]{3,}", text) if w not in _COMMON]


def needs_search(text: str) -> bool:
    return bool(SEARCH_RE.search(text) or NEAR_RE.search(text) or hours.asks_open(text)
                or (AI_NAME_RE.search(text) and AI_ASK_RE.search(text)))


# だれが聞いても答えが同じ、言葉の説明・違いの質問（「〇〇とは」「〇〇って何」「〇〇と〇〇の違い」）。文の全体がこの形のときだけ
# （2026-12-31：「kaggleとは」が同じ名前のノートのため、「ギットハブとは」が「ギット」のため、Codex に回って1文で終わった）
EXPLAIN_RE = re.compile(
    r"^(?:(?:ねえ|ねぇ|えっと|ちなみに|あと|で)[、,\s]*)?(?:"
    r"(?P<term>[^、。？?]{2,30}?)(?:とは(?:何|なに|なん)?(?:ですか|でしょうか)?|って(?:何|なに|なん)(?:ですか|でしょうか|なの|だっけ)?|とは何か(?:を)?(?:教えて|説明して))"
    r"|(?P<a>[^、。？?]{1,20}?)と(?P<b>[^、。？?]{1,20}?)の(?:違い|ちがい)(?:は|って|とは|を)?(?:何|なに|なん)?(?:ですか|でしょうか)?(?:比べて|教えて|説明して)?"
    r")(?:ください)?[。？?！!\s]*$", re.I)
# 名前ではなく、目の前のもの・前の話・自分のしたことを指している（説明の質問ではない）
EXPLAIN_NOT_RE = re.compile(r"これ|それ|あれ|この|その|あの|ここ|そこ|さっき|先ほど|前の|前に|今|昨日|明日|先週|来週|先月|来月|去年"
                            r"|[っいしん][ただ](?!い)|てる|ている|画面|(?<![a-z])(?:ray|cmd)(?![a-z])|レイ(?![ア-ンー])", re.I)


# 「〇〇について」：画面の付け方だけに使う（ノートと同じ名前なら、ノートの話かもしれないので、振り分けは変えない）
ABOUT_RE = re.compile(r"^(?P<term>[^、。？?]{2,30}?)(?:について|のこと)(?:を)?(?:教えて|説明して)?(?:ください)?[。？?！!\s]*$")


# 「手短に」：短い答えを求めている（それ以外の説明は、何枚かのプレゼンにする）。「簡単に作れる料理」「短く切る」は含めない
BRIEF_ASK_RE = re.compile(r"手短に?|簡潔に?|(?:ひとこと|一言)(?:で|だけ)|ざっくり(?:と)?|(?:さくっと|サクッと)|要点だけ|結論だけ"
                          r"|(?:簡単|かんたん|短め|軽く|短く)に?(?=(?:教え|説明|言って|言うと|答え|まとめ|話し))")


def brief_ask(text: str) -> bool:
    return bool(BRIEF_ASK_RE.search(text))


def _explains(t: str, m) -> bool:
    return bool(m) and not (EXPLAIN_NOT_RE.search(t) or PRIVATE_RE.search(t) or personal(t) or health_kinds(t)
                            or OWNER_REPORT_RE.search(t) or needs_search(t)
                            or EDIT_RE.search(re.sub(r"コミット|プッシュ|push", "", t, flags=re.I))  # 「コミットとは」は言葉の説明
                            or is_weather(t) or (OWN_TOPIC_RE.search(t) and OWN_CUE_RE.search(t)))


def explain_ask(text: str) -> bool:
    """一般的な説明の質問か。ノートの題や作業の言葉（ギット・コードなど）と同じ名前が入っていても、Groq に聞いてよい（2026-12-31 決定）。
    お金・予定・自分・体・番号の話、書きかえの頼み、調べものは、これまでどおり（ここでは False）"""
    t = BRIEF_ASK_RE.sub("", text).strip("、, 　")
    return _explains(t, EXPLAIN_RE.match(t))


def explain_terms(text: str) -> list[str]:
    """説明の質問なら、説明する名前（「〇〇と〇〇の違い」は2つ）。そうでなければ空"""
    t = BRIEF_ASK_RE.sub("", text).strip("、, 　")
    m = EXPLAIN_RE.match(t) or ABOUT_RE.match(t)
    if not _explains(t, m):
        return []
    d = m.groupdict()
    return [x.strip() for x in ([d["term"]] if d.get("term") else [d.get("a"), d.get("b")]) if x]


def explain_title(text: str) -> str:
    """説明の質問なら、画面の題（「kaggle」「〇〇と〇〇の違い」）。そうでなければ空"""
    terms = explain_terms(text)
    return f"{terms[0]}と{terms[1]}の違い" if len(terms) > 1 else "".join(terms)


# URL を送られた（リール・記事など）：検索の言葉にしても見つからない（2026-12-22：Instagram の URL を Tavily に投げて
# 「分かりませんでした」）。ページを開ける Claude に回し、中身を読んで、持ち主の記録に照らして答えさせる
URL_RE = re.compile(r"https?://[^\s　）)」]+")
URL_NOTE = ("\n（送られた URL のページを WebFetch かブラウザで開き、本文・説明文・字幕や書き起こしまで読む。"
            "だれの何という投稿・記事かと、言っている中身をまとめ、筋が通っている所と弱い所に分けて、"
            "持ち主の記録（Cmd のノート・課題・読んだ本など）に照らした使い方を答える。必要なら Cmd に残すかたずねる。"
            "開けない・読めないときは、そう言う）")

# 比べる・お得を探す調べもの：1回の検索では、まとめサイトしか拾えなかった（2026-12-22：横浜のワンデイジム）。
# 何度も言い換えて調べ、公式で確かめられる Claude（WebSearch）に回す
RESEARCH_RE = re.compile(r"比べ|比較|徹底|網羅|いろいろ調べ|色々調べ|詳しく調べ|くわしく調べ|まとめて調べ|総合的"
                         r"|お得|安い順|割引|割安|キャンペーン|クーポン|ランキング|一覧")
RESEARCH_NOTE = ("\n（調べ方：言い換えた検索を何回か行い、公式のページで料金・条件・期限を確かめる。安い順など比べやすく並べ、"
                 "期限が過ぎたものは入れない。持ち主の記録（今使っているもの・会員・会社の福利厚生など）に照らして、"
                 "いちばんのおすすめを1つ言う）")


def needs_research(text: str) -> bool:
    return bool(RESEARCH_RE.search(text)) and not URL_RE.search(text)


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
    if "face" in kinds:
        out.append(facecheck.history_text(root, days, _now().date()))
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
    body = re.sub(r"[*`#]", "", str(params.get("body") or "")).strip()
    if m and m[1] == "text" and body:  # 結論の画面：書いてあることを話す（「画面に出しました」だけだと中身が無い。2026-12-31）
        return "".join(x if re.search(r"[。？！?!]$", x) else x + "。" for x in (b.strip(" ・-") for b in body.split("\n")) if x)
    title = str(params.get("title") or "").strip()
    title = re.sub(r"[^\w\u3000-\u30ff\u4e00-\u9fff、・ー]", "", title)[:30]
    return f"{title}を画面に出しました。" if title else "画面に出しました。"
