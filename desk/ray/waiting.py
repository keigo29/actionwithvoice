"""待ち時間の埋め方（2026-12-15）

AI（Claude・Codex・OpenCode・Aider）は答えるまで時間がかかる。黙っている間を、声で埋める：

  1 AI を起こすとき、頼みを言い返して、中身に合ったひとことを言う（connecting：「明日の予定ですね。確認します。」。
    言い返しにくい頼みは「確認します。」だけ。どの AI かは言わない：
    前は「クロードに接続します。」だったが、だれにつなぐかは聞く人には関係がない）
  2 黙ったまま 20 秒たったら、どの AI に頼んだかと、いま何をしているかを言う
    （「クロードに接続しています。ウェブで調べています。」。AI の名前はすぐには言わず、長く待たせたときだけ）
  3 さらに 30 秒黙っていたら「もう少しかかります。」（することが変わっていれば、それも言う）

（処理音を鳴らす形も試したが、声の方がよかった。2026-12-15）
頭脳（local.py）は AI を起こす前に on_text(connecting(頼み)) を流す。黙っている時間を数えて言うのは app がする。
チャットの画面（RayChat）から書いて頼まれたときは言わない（進み具合の行が画面に出ている）。
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable

MARK = "@待ち"  # 頭脳が「これから AI を起こす」と知らせる印（続く文は言う）。印そのものは声にも画面にも出さない
FIRST = 20.0  # 黙ったまま、この秒数たったら、いま何をしているかを言う
AGAIN = 30.0  # そのあと、さらにこれだけ黙っていたら、もうひとこと
MAX_SAYS = 2
STILL = "まだ調べています。"
LONGER = "もう少しかかります。"

# AI を起こすときのひとこと：頼みの中身で変える（上から順に見る）
REPLY_RE = re.compile(r"^(?:はい|うん|ええ|お願い(?:します)?|いいよ|いいです|OK|オッケー|おけ|どうぞ|許可(?:する|します)?|進めて|それで|\d+)[。！!、\s]*$", re.I)
CONNECTING_RULES = (
    (REPLY_RE, "わかりました。"),  # 「はい」などの返事（言い返さない）
    (re.compile(r"予定|スケジュール|カレンダー|家計|お金|支出|収入|残高|やること|タスク|リマインダー|日記|筋トレ|メモ"), "確認します。"),
    (re.compile(r"コード|プログラム|バグ|テスト|関数|スクリプト|実装|リファクタ|レビュー|コミット|エラー|ファイル|フォルダ|"
                r"パイソン|python|直して|作って|書いて|足して", re.I), "見てみます。"),
    (re.compile(r"調べ|検索|ウェブ|ネット|ニュース|最新|いま|今日|明日|天気|値段|価格|相場|営業|どこ|いつ"), "調べてみます。"),
    (re.compile(r"(?<!教え)(?<!説明し)て(?:ください|下さい|くれる|くれ|ほしい|欲しい)?[。！!\s]*$"), "やってみます。"),  # 「〜して」の頼み
)
CONNECTING_ELSE = "少々お待ちください。"

# 復唱：「〇〇を教えて」「〇〇は？」「〇〇って何」の〇〇（名詞のまとまり）を「〇〇ですね。」と言い返す
_CALL_RE = re.compile(r"^(?:ねえ|ねぇ)?(?:レイ|れい|Ray)[、,\s]+", re.I)  # 呼びかけ（「レイを再起動」のレイは残す）
_END_RE = re.compile(r"(?:[？?。！!、,\s]|ください|下さい|くれる|くれない|くれ|もらえる|もらえない|ほしい|欲しい|お願い(?:します)?)+$")
_ASK_RE = re.compile(r"^(?P<n>.+?)(?:を|について|って|とは|は|が)"
                     r"(?:教えて|調べて|見せて|確認して|直して|作って|書いて|足して|見て|探して|開いて|まとめて|説明して|"
                     r"チェックして|何|なに|どう|どうなってる)?$")
_NOUN_END_RE = re.compile(r"(?:[一-龥ァ-ヶー0-9０-９]|仕組み|やり方|使い方|見方|出し方|こと|もの|ところ)$")
_NO_ECHO_RE = re.compile(r"^(?:[をはがにでとのへ]|それ|これ|あれ|そこ|ここ|さっき|前の|今の|この|その|あの|どの|なんで|なぜ)"
                         r"|[A-Za-z？?。、]|は|を|って|だから|けど|ので|ても|たら|ちなみに")
ECHO_MAX = 20


def echo(request: str) -> str:
    """頼みから、言い返せる短い名詞のまとまりを取り出す。言い返しにくければ空"""
    t = _END_RE.sub("", _CALL_RE.sub("", (request or "").strip())).strip()
    m = _ASK_RE.match(t)
    n = m.group("n") if m else t  # 「量子コンピューターの仕組み」のように、名詞だけの頼みもある
    if not (2 <= len(n) <= ECHO_MAX) or _NO_ECHO_RE.search(n) or not _NOUN_END_RE.search(n):
        return ""
    return n


# AI の名前（読み）。すぐには言わず、長く待たせたときだけ言う（「クロードに接続しています。」）
NAMES = {"claude": "クロード", "codex": "コーデックス", "opencode": "オープンコード", "aider": "エイダー"}
_MARK_RE = re.compile(re.escape(MARK) + r"(?:\[(?P<who>[^\]]*)\])?")


def connecting(request: str, who: str = "") -> str:
    """AI を起こすときに言うひとこと（頭に MARK［AI の名前］をつける：app が見分けて、待ち時間を数えはじめる）
    言い返せる頼みなら「明日の予定ですね。確認します。」、できなければ「確認します。」だけ"""
    say = next((s for rule, s in CONNECTING_RULES if rule.search(request or "")), CONNECTING_ELSE)
    head = "" if say == "わかりました。" else echo(request)
    name = NAMES.get(who, who)
    return MARK + (f"[{name}]" if name else "") + (f"{head}ですね。" if head else "") + say


def split(text: str) -> tuple[str, str] | None:
    """MARK で始まる文 → (AI の名前, 言うこと)。MARK で始まらなければ None"""
    m = _MARK_RE.match((text or "").lstrip())
    if not m:
        return None
    return m.group("who") or "", (text or "").lstrip()[m.end():]


_STEP_RE = re.compile(r"^手順\s*(\d+)\s*/\s*(\d+)")
# 進み具合の行（progress.tool）の頭 → 声で言う文（英字やファイル名は言わない）
_SPOKEN = (
    ("読んでいます", "ファイルを読んでいます。"),
    ("書きかえています", "ファイルを書きかえています。"),
    ("ファイルを探しています", "ファイルを探しています。"),
    ("探しています", "ファイルの中を探しています。"),
    ("コマンドを動かしています", "コマンドを動かしています。"),
    ("ウェブで調べています", "ウェブで調べています。"),
    ("ページを読んでいます", "ウェブのページを読んでいます。"),
    ("手分けして調べています", "手分けして調べています。"),
)


def spoken(step: str) -> str:
    """進み具合の1行 → 声で言う短い文。言えるものが無ければ空"""
    step = (step or "").strip()
    m = _STEP_RE.match(step)
    if m:
        done, total = int(m.group(1)), int(m.group(2))
        return f"{total}つの手順のうち、{done}つ終わりました。" if total else ""
    for head, say in _SPOKEN:
        if step.startswith(head):
            return say
    return ""


class Waiting:
    """1つの頼みの間だけ使う。begin（AI を起こした）・heard（声が出る）・step（進み具合）・end（終わり）"""

    def __init__(self, say: Callable[[str], None], sound_on: Callable[[], None] = lambda: None,
                 sound_off: Callable[[], None] = lambda: None, show: Callable[[bool], None] = lambda on: None, first: float | None = None,
                 again: float | None = None,
                 clock: Callable[[], float] = time.monotonic, tick: float = 0.25):
        self.say, self.sound_on, self.sound_off, self.show = say, sound_on, sound_off, show
        self.first = FIRST if first is None else first
        self.again = AGAIN if again is None else again
        self.clock, self.tick = clock, tick
        self.lock = threading.Lock()
        self.started = self.sounding = False
        self.done = threading.Event()
        self.last = 0.0
        self.said = 0
        self.doing = ""
        self.doing_said = ""
        self.who = ""

    def begin(self, who: str = "") -> None:
        with self.lock:
            if who:
                self.who = who  # 途中で別の AI に回ったら、その名前で言う
            if self.started or self.done.is_set():
                return
            self.started = self.sounding = True
            self.last = self.clock()
        self._quietly(self.sound_on)
        self._quietly(lambda: self.show(True))
        threading.Thread(target=self._watch, daemon=True).start()

    def heard(self) -> None:
        """声が出る：処理音を止めて、黙っている時間を数え直す"""
        with self.lock:
            self.last = self.clock()
            was, self.sounding = self.sounding, False
        if was:
            self._quietly(self.sound_off)
            self._quietly(lambda: self.show(False))

    def step(self, text: str) -> None:
        line = spoken(text)
        if line:
            self.doing = line

    def end(self) -> None:
        self.done.set()
        self.heard()

    def _line(self) -> str:
        doing = self.doing
        if self.said == 0:  # 長く待たせたときは、どの AI に頼んだかも言ってよい（2026-12-15）
            return (f"{self.who}に接続しています。" if self.who else "") + (doing or STILL)
        return LONGER + (doing if doing and doing != self.doing_said else "")

    def _watch(self) -> None:
        while not self.done.wait(self.tick):
            with self.lock:
                wait = self.first if self.said == 0 else self.again
                if self.said >= MAX_SAYS or self.clock() - self.last < wait:
                    continue
                line = self._line()
                self.doing_said = self.doing
                self.said += 1
            if self.done.is_set():
                return
            self.heard()
            self._quietly(lambda: self.say(line))
            if self.said >= MAX_SAYS:
                return

    @staticmethod
    def _quietly(fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001 待ちの音や声が出せなくても、答えは続ける
            print(f"（待ちの音・声を出せませんでした：{e}）")
