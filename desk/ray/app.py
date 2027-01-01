"""会話の流れ：聞き取り → 文字にする → Claude Code → 読み上げ → Cmd にログ"""

from __future__ import annotations

import contextlib
import json
import queue
import tempfile
import threading
import datetime as dt
import time
from pathlib import Path

import re

from . import alarm as alarm_mod
from . import actions, deck as decks, facecheck, intent, progress, cmdlog, guard, live, routine, scenes, screenlog, shots, speech, stt, visuals, waiting
from .audio import MIN_SEC, duration, save_wav
from . import bodylog, brain as brain_mod, jot, route, templates
from .rewrite import tidy
from .brain import RESET_RE, Result, classify_reply, confirmed_note, describe_denied, is_confirm, needs_ok

SOURCE_SHOTS = 3  # 調べたページの一覧で写真を撮る数（1件 数秒かかるので上位だけ）

CONFIRMED_PROMPT = "はい、さきほど確認した操作を実行してください。終わったら結果を短く教えてください。"
WORK_BY = {"claude", "codex", "codex_cmd"}  # 作業や記録の話を受ける頭
MORE_SCENES = "続きは、次と言ってください。"
PARTIAL_END = "説明を作っている途中で止めたので、ここまでです。"
SPEAK_MAX = 600  # 話し終わるのを待つ上限の秒数。短いと、長いプレゼンの途中で聞き取りに戻り、自分の声を拾って止まる（2026-12-31、120秒で起きた）
MORE_TEXT = "続きを聞くときは、続きと言ってください。"
EMPTY_ANSWER = "うまく答えを作れませんでした。言い方を少し変えて、もう一度聞いてください。"
NOTICE_POLL = 0.3  # 知らせを待たせているとき、会話が終わったかを見る間隔（秒）
# 「再起動」とだけ言われたら、Ray を起動し直す（「マックを再起動して」などは、ここでは受けない）

# 画面を見せながら話しているとき（話し終えたあとも）、Claude を呼ばずに扱う言葉
_END = r"[。.!！]?$"
NEXT_RE = re.compile(r"^(次|つぎ|次へ|次の|進んで|続けて|続き)" + _END)
RESUME_RE = re.compile(r"^(?:続きから|途中から|続けて|続き)(?:話して|はなして|話す|説明して|再開して|再開|お願い|どうぞ)?(?:ください)?" + _END)  # 目次を押して止めた説明の続き
BACK_RE = re.compile(r"^(戻って|もどって|前|まえ|前の|一つ前|ひとつ前)" + _END)
AGAIN_RE = re.compile(r"^(もう一回|もう一度|もういっかい|最初から)" + _END)
BIG_RE = re.compile(r"^(大きく|おおきく|拡大)" + _END)
SMALL_RE = re.compile(r"^(小さく|ちいさく|戻して|元に戻して)" + _END)
CLOSE_RE = re.compile(r"^(閉じて|画面を閉じて|画面を消して)" + _END)
# 手で操作するモード（ジェスチャー）。カメラは Mac の中だけで使い、映像は外に送らない
GESTURE_ON_RE = re.compile(r"^(?:手で(?:操作|動かす|動かし)|ジェスチャー(?:モード)?|ハンドモード)(?:を|に)?(?:して|する|で|開始|オン|使う|使って)?(?:ください)?" + _END)
GESTURE_OFF_RE = re.compile(r"^(?:手の操作|手で操作|ジェスチャー(?:モード)?|ハンドモード)(?:を|は)?(?:やめて|やめる|終わり|終了|オフ|止めて|切って)" + _END)
# 聞き取りモード（listen）：キーもウェイクワードも使わずに、話すたびに聞き取って答える（2026-12-14）。声は Mac の中で文字にする
_LISTEN_NAME = r"(?:ずっと聞(?:いて|く)(?:て)?|聞きっぱなし(?:モード)?|聞き取りモード|会話モード|音声(?:の)?ライブ(?:モード)?|ライブモード)"
LISTEN_ON_RE = re.compile(r"^(?:レイ[、。,\s]*)?" + _LISTEN_NAME + r"(?:に|を|で)?(?:して|する|入って|オン|開始|始めて|お願い)?(?:ください|くれる|ほしい|よ|ね)?" + _END)
LISTEN_OFF_RE = re.compile(r"^(?:レイ[、。,\s]*)?(?:(?:聞き取り(?:モード)?|聞きっぱなし(?:モード)?|会話モード|音声(?:の)?ライブ(?:モード)?|ライブモード)(?:を|は)?"
                           r"(?:終わり|終了|おわり|やめて|やめる|オフ|止めて|切って|終わって|終わる)|もう聞かなくて(?:いい|大丈夫)(?:よ|です)?)(?:ください)?" + _END)
# 聞き取りモードで、答えずに聞き流す言葉（あいづち・物音の聞き違い）
LISTEN_NOISE_RE = re.compile(r"^(?:[うんーえあおはいへぇふむ、。.!！?？…\s]{0,6}|ん+|うーん|えっと|あのー?|そっか|なるほど|ありがとう(?:ございます)?)[。.!！?？]?$")
LISTEN_IDLE_TEXT = "聞き取りモード・話しかけてください"
# おやすみモード：画面を真っ暗にして、今の時刻だけを出す（2026-12-07）。
# 「おやすみなさい」だけは聞き取りの空耳（stt.py）と同じ言葉なので、「おやすみモード」と言ったときだけ入る
NIGHT_ON_RE = re.compile(r"^(?:レイ[、。,\s]*)?おやすみモード(?:に|を)?(?:して|する|入って|オン|開始|始めて)?(?:ください)?" + _END)
# 解除は空耳にも当てる（2026-12-07：「こやすいモードオフ」が当たらず、無料枠が「通常モードでお答えします」と話を合わせた）
NIGHT_OFF_RE = re.compile(r"^(?:(?:[おこよ]?やす[みい]|お休み)モード(?:を|は)?[、\s]*(?:終わり|終了|解除|オフ|おふ|やめて|止めて|切って)|画面をつけて|画面を戻して)(?:ください)?" + _END)
GESTURE_HELP = "手で操作できるようにしました。親指を上げるとはい、下げるといいえ、手のひらで話を止めて、左右に払うと次と前です"


def asks_more(answer: str) -> bool:
    """返事が「続きを話しましょうか？」で終わっているか"""
    return bool(re.search(r"続き[をは].{0,6}[？?]\s*$", answer.strip()))


MARK_GAP = 8.0  # 光らせる所の音は、この秒数に1回まで


class _NoSfx:
    def play(self, name: str, wait: float = 0.0, side: str = "") -> None:
        pass



class _Mute:
    """チャットの画面からの頼み：声に出さない（画面の状態は変える）。止めるのは、いつもの声にも届ける"""

    def __init__(self, speaker):
        self.speaker = speaker

    def say(self, text: str, on_start=None) -> None:
        if on_start:
            on_start()

    def stop(self) -> None:
        self.speaker.stop()

    def wait(self, timeout=None) -> bool:
        return True



STEP_MAX = 30  # 進み具合は、新しいほうから30行まで

# チャットの画面（RayChat）にも、プレゼンテーションのように図・表・カードを出す（2026-12-06）
CHAT_SCENE_MAX = 4


def next_step(sc, speech: str | None = None):
    """手順の画面で、まだ先の手順があれば、次の手順を光らせた場面（speech が None なら、あるかどうかだけ）"""
    v = getattr(sc, "visual", None) or {}
    data = v.get("data") or {}
    steps = data.get("steps") if v.get("kind") == "steps" else None
    cur = data.get("current")
    cur = cur if isinstance(cur, int) else 0
    if not isinstance(steps, list) or cur + 1 >= len(steps):
        return None
    if speech is None:
        return True
    return scenes.Scene(speech=speech, kind=sc.kind, params=sc.params,
                        visual=dict(v, data=dict(data, current=cur + 1)))


def spread_steps(deck: list) -> list:
    """手順の画面の場面に文がいくつも入っていたら、2文目から1文ずつ次の手順を光らせた場面に分ける
    文が手順より少ないとき（手順を1文でまとめて話す自己紹介など）は、どの文がどの手順か分からないので分けない"""
    out = []
    for sc in deck:
        parts = [x for x in re.split(r"(?<=[。？！?!])", sc.speech or "") if x.strip()]
        steps = ((getattr(sc, "visual", None) or {}).get("data") or {}).get("steps") or []
        if len(parts) < 2 or len(parts) < len(steps) or not next_step(sc):
            out.append(sc)
            continue
        sc.speech = parts.pop(0)
        out.append(sc)
        while parts:
            if next_step(out[-1]):
                out.append(next_step(out[-1], parts.pop(0)))
            else:
                out[-1].speech = guard.join([out[-1].speech, *parts])
                parts = []
    return out


def chat_scenes(deck: list) -> list[dict]:
    """場面の絵（visuals.build の結果）のうち、チャットに出せるもの。確認・作れなかった絵・写真の場所は渡さない"""
    out = []
    for sc in deck:
        v = getattr(sc, "visual", None)
        if not v or v.get("kind") in ("confirm", "text") or not isinstance(v.get("data"), dict) or v["data"].get("error"):
            continue
        data = {k: x for k, x in v["data"].items() if k not in ("shot", "shot_pending")}
        if v["kind"] == "sources":
            data["items"] = [{k: x for k, x in it.items() if k not in ("shot", "shot_pending")} for it in data.get("items") or []]
        if (v["kind"] == "steps" and out and out[-1]["kind"] == "steps" and out[-1]["data"].get("steps") == data.get("steps")
                and out[-1]["data"].get("current") != data.get("current")):
            continue  # 手順を進めただけの場面（next_step）は、チャットでは1つにまとめる
        out.append({"kind": v["kind"], "data": data})
    return out[:CHAT_SCENE_MAX]

# 答えの頭が「分からなかった」のときだけ（「公式のページでは確かめられませんでした」は添え書きなので数えない）
NOT_FOUND_RE = re.compile(r"^(?:調べた範囲では)?(?:分かりませんでした|わかりませんでした|見つかりませんでした)|お伝えできません")
TOPIC_MAX = 14  # これより長い話題は言わずに「さっきの調べもの」と言う（言いよどみごと読み上げていた）
_ASK_TAIL_RE = re.compile(r"(?:を|について|のこと)?(?:調べ(?:て(?:おいて|ください|くれる)?)?|教えて(?:ください)?|検索して|探して)?[。？?！!]*$")


def report_topic(question: str) -> str:
    """知らせの頭に言う話題：「近くの家系ラーメンを調べて」→「近くの家系ラーメン」"""
    from .rewrite import tidy
    q = tidy(question.strip())
    q = (_ASK_TAIL_RE.sub("", q) or q).strip("、。 ")
    q = re.sub(r"の$", "", q)
    return q if 0 < len(q) <= TOPIC_MAX else "さっきの調べもの"


class Assistant:
    def __init__(self, cfg, brain, speaker, hub, log=cmdlog.log_async, transcribe=stt.transcribe,
                 clock=time.monotonic, sfx=None):
        self.cfg = cfg
        self.sfx = sfx or _NoSfx()
        self.cued = (None, None, None)  # 前に音を考えた場面（台本・パネル・光らせる所）
        self.marked = -1e9  # 光らせる所の音を、最後に鳴らした時刻
        self.on_screen: str | None = None    # 今出している画面の種類（効果音を鳴らすか決める）
        self.brain = brain
        self.speaker = speaker
        self.hub = hub
        self.log = log
        self.transcribe = transcribe
        self.clock = clock
        self.session_id: str | None = None
        self.last = -1e9
        self.last_by = ""  # 直前に答えた頭（Claude・Codex のあとは、続きとみなす時間を長くする）
        self.awaiting_confirm = False
        self.denied: list = []  # 確認待ちの、断られた操作（「はい」のときに中身を頭脳へ渡す）
        self.worker: threading.Thread | None = None
        self.busy = threading.Event()
        self.deck: list[scenes.Scene] = []  # 今の返事の場面
        self.pos = -1                        # 今見せている場面
        # 台本（deck.py）と再生の状態。パネルを並べて残す画面に使う。サーバーの Ray（iPhone）では出さない
        self.board = bool(cfg.get("present", {}).get("enabled", True))
        self.board_of: list | None = None    # 今の台本にした場面の列（入れ替わったら番号を増やす）
        self.board_id = 0
        self.seen = -1                       # いちばん先まで見せた場面
        self.picked: str | None = None       # 画面で押して選んだパネル
        self.resume: tuple | None = None     # 話の途中で目次を押して止めたとき：（場面の列, 続きの場面, 頭が答えを作っている途中だったか）
        self.told = False                    # 場面のあとの、絵のない文（途中で終わった知らせなど）を話している
        self.answering = False               # 頭が答えを作っている途中
        self.asking = ""                     # いま答えている頼み（外の画像を読みこんでよいかを決める）
        self.upto = -1                       # 読み上げの順番待ちに入れた、いちばん後の場面
        self.cut = threading.Event()         # 割り込まれた（キーを押した）
        self.gen = 0                         # キーを押すたびに増やす。聞き取りの途中で次が来たら、前の分は捨てる
        self.rest: list[str] = []            # 決まった文の数を超えて、まだ話していない文
        self.shot = shots.capture
        self.notices: queue.Queue = queue.Queue()  # Ray からの知らせ。会話が終わってから話す
        self.notice_thread: threading.Thread | None = None
        self.follow = None  # ボタンなしで聞く関数（should_stop を受けて、録った音を返す）。None なら使わない
        self.actions = actions.Actions(cfg)  # 決まった頼みごとを、Claude を呼ばずに片づける
        self.actions.kaggle.notify = lambda text: self.notify(text, "Kaggle", source="ray")
        self.routine = None                  # Ray から声をかける係（routine.Routine）。「今日は静かに」に使う
        self.restart = None                  # Ray を起動し直す関数。None なら使わない（サーバーの Ray など）
        self.expect: tuple[str, float] | None = None  # Ray から聞いたことへの答えを待っている（mood / sleep, 締め切り）
        self.mood_retry = False  # 気分を、もう1回聞き直したか
        self.guess: dict | None = None  # 「気分は4でよいですか？」と聞いている、体の記録の読み取り（bodylog.py）
        self.jotting: dict | None = None  # 予定・メモの頼みで、聞き返している途中（jot.py）{"text", "asked", "items", "asks"}
        self.driver = None    # 操作モードの係（drive.Driver）。机の Ray だけ
        self.dictator = None  # 声で書く係（dictate.Dictator）。机の Ray だけ
        self.live = None  # カメラモードの係（live.LiveDesk）。画面があるときだけ
        self.vision = None  # 見つける枠の準備（vision.Vision）。手で操作するモードにも使う
        self.gesture_id = 0
        self.face_id = 0  # 顔チェックの番号（終わった回の返事を、あとから受けないため）
        self.face_next: dt.datetime | None = None  # 自動の顔チェックは、この時刻まで休む
        self.face_on = False
        self.face_lock = threading.Lock()
        self.face_timer = None
        self.listen_fn = None  # 聞き取りモードで、1回分の声を待って録る関数（wait_sec, should_stop → 音）。None なら使えない
        self.listen_on = False
        self.listen_id = 0
        self.listen_last = 0.0
        self.announce_lock = threading.Lock()  # 知らせと声かけが重ならないように
        self.last_reply: dict | None = None  # 直前の答えの全文と、答えた頭（RayChat のチャットに残す）
        self.thread_state: dict | None = None  # RayChat のチャットで答え終わった時の、会話の続き
        self.quiet = 0  # チャットの画面からの頼みを、文字だけで答えている数（quietly）
        self.quiet_lock = threading.Lock()
        self.loud = None
        cmdlog.SYNC.busy = lambda: self.busy.is_set() or self.hub.state.get("state") not in ("idle", "confirm")
        if hasattr(brain, "on_report"):
            brain.on_report = self.report  # 裏の調べものが終わったら知らせる（2026-12-21）

    @contextlib.contextmanager
    def quietly(self):
        """チャットの画面から書いて頼んだとき：声・効果音・ボタンなしで聞くのを止めて、文字だけで答える"""
        # 前の頼みの片づけが終わる前に、次の頼みが来ることがある：いちばん外側だけが入れ替えて、戻す
        with self.quiet_lock:
            if not self.quiet:
                self.loud = (self.speaker, self.sfx, self.follow)
                self.speaker, self.sfx, self.follow = _Mute(self.speaker), _NoSfx(), None
            self.quiet += 1
        try:
            yield
        finally:
            with self.quiet_lock:
                self.quiet -= 1
                if not self.quiet:
                    self.speaker, self.sfx, self.follow = self.loud

    @contextlib.contextmanager
    def chatting(self, quiet: bool = True, pick: str = ""):
        """チャットの画面（RayChat）からの頼み：チャット用の書き方・振り分けにする。quiet なら声にもしない
        pick：選んだ頭（auto・groq など・gemini・claude）。持ち主のデータの話は、選んでも外に渡さない（local.HybridBrain）"""
        from . import local
        with contextlib.ExitStack() as stack:
            if quiet:
                stack.enter_context(self.quietly())
            local.STYLE.chat = True  # この作業の糸だけ（声の頼みは、別の糸で動く）
            if hasattr(self.brain, "pick"):
                self.brain.pick = pick
            try:
                yield
            finally:
                local.STYLE.chat = False
                if hasattr(self.brain, "pick"):
                    self.brain.pick = ""

    def conv_state(self) -> dict:
        """会話の続き（チャットごとに入れかえる）：Claude などのセッションと、頭が持っているやり取り"""
        d = {"session_id": self.session_id, "awaiting_confirm": self.awaiting_confirm}
        if hasattr(self.brain, "conv_state"):
            d["brain"] = self.brain.conv_state()
        return d

    def set_conv_state(self, d: dict) -> None:
        self.session_id = d.get("session_id")
        self.awaiting_confirm = bool(d.get("awaiting_confirm"))
        if hasattr(self.brain, "set_conv_state"):
            self.brain.set_conv_state(d.get("brain") or {})

    @contextlib.contextmanager
    def thread(self, state: dict):
        """RayChat のチャット1つの中で答える。終わったら、声の Ray の会話の続きに戻す
        チャットは時間がたっても続きとして扱う（声は conversation_timeout で新しい話になる）。終わった時の続きは thread_state に残す"""
        saved, last, last_by = self.conv_state(), self.last, self.last_by
        self.set_conv_state(state or {})
        self.last = self.clock() if (state or {}).get("session_id") else -1e9
        self.thread_state = None
        try:
            yield
        finally:
            self.thread_state = self.conv_state()
            self.set_conv_state(saved)
            self.last, self.last_by = last, last_by

    # --- 割り込み（キーを押した・呼ばれた） ---
    def wake_off(self) -> bool:
        """呼び名を聞かないとき：答えている間と、カメラモードの間（周りの声を「レイ」と聞き間違えて、10秒で終わった。2026-12-26）"""
        return self.busy.is_set() or bool(self.live and self.live.active) or bool(getattr(self, "driver", None) and self.driver.on)

    def wake_cue(self) -> None:
        """ウェイクワードの合図（「ポン」と「聞いています」）。止めるのは、呼び名と確かめてから（interrupt(sound=False)）"""
        self.sfx.play("listen")
        self.hub.set(state="listening", text="聞いています…")

    def wake_hint(self) -> None:
        """呼び名らしい声がした：まだ確かめていないので、音は鳴らさず画面だけ出す（空耳で何度も鳴った。2026-12-27）"""
        self.hub.set(state="listening", text="聞いています…")

    def wake_cancel(self) -> None:
        """聞き直すと呼び名ではなかった：合図を取り消して待ちに戻る（もう答え始めていれば何もしない）"""
        if not self.busy.is_set() and self.hub.state.get("state") == "listening":
            self.hub.set(state="idle", text="")

    def interrupt(self, sound: bool = True) -> None:
        """話している途中・考えている途中でも、すぐ止めて次を聞く。sound=False は合図を鳴らし済みのとき"""
        if self.live and self.live.active:
            self.live.stop("key")  # カメラモードの途中なら、終えてからいつもの Ray で聞く
        self.gen += 1
        self.cut.set()
        self.speaker.stop()
        self.stop_alarm()  # 話しかけたら、鳴っているアラームは止める（聞き取りに音が入らないように）
        if sound:
            self.sfx.play("listen")
        self.brain.cancel()
        self.hub.set(state="listening", text="聞いています…")

    def submit_audio(self, frames: bytes) -> None:
        if self.worker and self.worker.is_alive():
            self.worker.join(timeout=5)
        self.worker = threading.Thread(target=self.handle_audio, args=(frames, self.gen), daemon=True)
        self.worker.start()

    # --- Ray からの知らせ（調べもの・Kaggle など） ---
    def notify(self, text: str, title: str = "", source: str = "ray", cue: str = "ask") -> int:
        """知らせを順番待ちに入れる。待っている数を返す。cue：話す前に鳴らす音（sfx.py）"""
        self.notices.put((guard.call_name(text), title, self.clock(), source, cue))
        if not (self.notice_thread and self.notice_thread.is_alive()):
            self.notice_thread = threading.Thread(target=self._notice_loop, daemon=True)
            self.notice_thread.start()
        return self.notices.qsize()

    def report(self, question: str, report: str, answer: str, by: str = "") -> None:
        """裏の調べものの結果：会話が途切れたら、効果音のあと声で読む（調べたページの一覧も画面に出す）。iPhone にも知らせる"""
        topic = report_topic(question)
        missed = bool(answer) and NOT_FOUND_RE.search(scenes.strip_directives(answer) or answer) is not None
        if missed:
            # 「調べた範囲では分かりませんでした」に「調べがつきました」をつけない（2026-12-21）
            panels = "\n".join(l for l in (report or "").splitlines() if scenes.has_directive(l))
            text = f"{topic}は、調べた範囲では分かりませんでした。" + (f"\n{panels}" if panels else "")
        elif answer:
            text = f"{topic}について、見つけました。\n{report or answer}"
        else:
            text = f"{topic}は、調べきれませんでした。もう一度、言い方を変えて頼んでください。"
        self.notify(text, "調べもの", source="ray", cue="done" if answer and not missed else "error")
        push = getattr(self, "push", None)
        if push is not None:
            body = (scenes.strip_directives(answer) or answer) if answer else text
            push.notify_later("調べがつきました" if answer and not missed else "調べきれませんでした", f"{topic}：{body}", tag="search")

    def idle(self) -> bool:
        """話しかけられていない・答えていない（確認を待っているだけなら、知らせてよい）"""
        working = self.worker is not None and self.worker.is_alive()
        return not self.busy.is_set() and not working and self.hub.state.get("state") in ("idle", "confirm")

    def _notice_loop(self) -> None:
        limit = self.cfg.get("notify", {}).get("wait_sec", 600)
        while True:
            try:
                text, title, at, source, cue = self.notices.get(timeout=5)
            except queue.Empty:
                return
            while not self.idle() and self.clock() - at < limit:
                time.sleep(NOTICE_POLL)
            if not self.idle():
                print(f"（知らせを捨てました。会話が{limit}秒より長く続いたため：{title or text[:20]}）")
                continue
            try:
                self.announce(text, title, source, cue)
            except Exception as e:  # 知らせ1件の失敗で、受け口ごと止めない
                print(f"知らせのエラー：{e}")

    # --- タイマーのアラーム（routine.py が鳴らす） ---
    def alarm_ringing(self) -> bool:
        al = getattr(self.routine, "alarm", None) if self.routine else None
        return bool(al and al.active)

    def stop_alarm(self) -> bool:
        al = getattr(self.routine, "alarm", None) if self.routine else None
        return bool(al and al.stop())

    def timer_command(self, d: dict) -> dict:
        """大きいタイマーのボタン。op：alarm（id・on で入り切り）／pause・resume（一時停止・再開）／stop（id を1つ消す）／silence（鳴っているアラームを止める）"""
        r = self.routine
        if r is None:
            return {"ok": False}
        op, tid = str(d.get("op") or ""), str(d.get("id") or "")
        if op == "silence":
            return {"ok": self.stop_alarm() or True}
        if op == "alarm":
            ok = r.rem.set_alarm(tid, bool(d.get("on")))
        elif op == "pause":
            ok = r.rem.pause(tid, self.actions.now())
        elif op == "resume":
            ok = r.rem.resume(tid, self.actions.now())
        elif op == "stop":
            ringing = r.alarm.ringing
            if ringing and ringing.get("id") == tid:
                r.alarm.stop()
                print("（画面の「消去」で、鳴っているアラームを止めました）")
                return {"ok": True}
            ok = r.rem.cancel_one(tid)
            if ok:  # 声を使わずにタイマーが消えるのはここだけ。あとで「消えた」と分かるように残す（2026-12-08）
                print(f"（画面の「消去」で、タイマーを消しました：{tid}）")
        else:
            return {"ok": False}
        r._timer_sig = None  # 画面のタイマーを送り直す
        r._sync_timers(self.actions.now())
        return {"ok": ok}

    def announce(self, text: str, title: str = "", source: str = "ray", cue: str = "ask") -> None:
        """知らせを話す。「@画面」の行があれば画面も出す。Claude も Gemini も呼ばない
        source：会話の記録に残す名前"""
        with self.announce_lock:
            self._announce(text, title, source, cue)

    def _announce(self, text: str, title: str, source: str, cue: str) -> None:
        busy = self.busy.is_set()  # 話しかけられた流れの中（「おはよう」など）なら、busy は呼んだ側が戻す
        self.busy.set()
        try:
            self.cut.clear()
            label = f"Ray：{title}" if title else "Ray から"
            print(f"📨 {label}")
            self.sfx.play(cue)
            long = self.cfg.get("auto_continue", True)
            budget = guard.Budget(limit=10**6) if long else guard.Budget()
            self.hub.set(state="speaking", question=label, text="", **({} if self.awaiting_confirm else {"scene": None}))
            if scenes.has_directive(text):
                parsed = scenes.parse(text)
                self.asking = f"{title}\n{scenes.strip_directives(text)}"
                for sc in parsed:
                    sc.speech = guard.to_japanese(guard.drop_english(sc.speech))
                    self._prepare(sc)
                self.deck, self.on_screen = parsed, None
                self._play(0, budget=budget)
            else:
                said = budget.take(speech.clean_for_speech(text))
                if said:
                    print(f"🔊 {said}")
                    self.hub.set(state="speaking", text=said)
                    self.speaker.say(said)
            if budget.overflow and not self.cut.is_set():
                if self.deck and self.upto < len(self.deck) - 1:
                    self.speaker.say(MORE_SCENES)
                else:
                    self.rest = budget.rest
                    self.speaker.say(MORE_TEXT)
            answer = scenes.strip_directives(text) or text
            self.log(self.cfg, label, answer, extra={"brain": source})
            self.speaker.wait(timeout=SPEAK_MAX)
            if self.cut.is_set():
                return  # 途中で話しかけられた：状態はそちらに任せる
            extra = self._play_state()
            if self.awaiting_confirm:
                extra["scene"] = {"kind": "confirm", "data": {"text": self.hub.state.get("answer", "")}, "index": 0, "total": 1}
            self.hub.set(state="confirm" if self.awaiting_confirm else "idle", answer=answer, text="", **extra)
        finally:
            if not busy:
                self.busy.clear()

    # --- Ray から声をかける（routine.py） ---
    def morning_brief(self, now=None) -> str:
        """朝のまとめ（天気・今日の予定・期限の近いやること）。コードだけで作る。睡眠が未記録なら続けて聞く"""
        text, ask = routine.brief(self.cfg, self.actions, now or self.actions.now())
        self.announce(text, title="朝のまとめ", source="ray")
        if ask and not self.cut.is_set():
            self._expect(ask)
        return scenes.strip_directives(text)

    def ask_back(self, text: str, kind: str, title: str = "") -> None:
        """Ray から聞いて、答えを待つ（ボタンなしで少し聞く。キーを押して答えてもよい）"""
        self.mood_retry = False
        self.announce(text, title=title, source="ray")
        if not self.cut.is_set():
            self._expect(kind)

    def _expect(self, kind: str) -> None:
        self.expect = (kind, self.clock() + float(self.cfg.get("routine", {}).get("expect_sec", 180)))
        self._follow_up()

    def _answer_expected(self, question: str) -> str | None:
        """聞いたことへの答えなら、記録の頼みに直す。答えになっていなければ None（ふつうの質問として扱う）"""
        kind, until = self.expect
        self.expect = None
        if self.clock() > until:
            return None
        if kind == "mood":
            return routine.mood_phrase(question)
        if kind == "sleep":
            return routine.sleep_phrase(question, self.cfg["cmd_dir"], self.actions.now())
        return None

    def _mood_again(self, question: str) -> str:
        """気分を聞いたのに、まわりの会話が返ってきた：AI に回さず、1回だけ聞き直す。2回目は黙って待つ（2026-12-31：Groq が慰めた）"""
        if self.mood_retry:
            print(f"（気分の答えではなさそうなので、聞き流しました：{question[:30]}）")
            self.hub.set(state="idle", text="")
            return ""
        self.mood_retry = True
        self._local(question, bodylog.AGAIN)
        self._expect("mood")
        return bodylog.AGAIN

    def _body_turn(self, question: str, kind: str):
        """体の記録（気分・体重・睡眠）の、ルールで決めつけられない文と、書いたすぐあとの言い直しを読む（bodylog.py）
        書けたら Done、聞き返したらその文、体の記録の話でなければ None（ふつうの流れへ）"""
        guess, self.guess = self.guess, None
        now, last = self.actions.now(), self.actions.last_body()
        if kind == "guess" and guess:
            reply = classify_reply(question)
            if reply == "yes" or bodylog.agrees(question, guess["slots"]):
                return self.actions.write_body(guess["slots"], fix=guess["type"] == "fix")
            if reply == "no" and not bodylog.said_numbers(question):
                return self._local(question, "やめておきますね")
        asked = {"mood": routine.MOOD_Q, "sleep": routine.SLEEP_Q}.get(kind, "")
        if kind == "guess" and guess:
            asked = f"{bodylog.say(guess['slots'])}でよいですか？"
        rule = templates.match(tidy(question), self.cfg["cmd_dir"], now)
        if rule and rule.name == "record" and last and bodylog.NEGATE_RE.search(question):
            same = {k for k in rule.slots if k != "date"} <= set(last)
            return self.actions.write_body({**rule.slots, "date": last["date"]}, fix=True) if same else None
        if rule or not (bodylog.wanted(question) or (asked and bodylog.said_numbers(question) and len(question) <= bodylog.MAX_CHARS)
                        or (last and bodylog.maybe_fix(question))):
            return None  # はっきりした頼み・体の記録と関係ない話
        self.hub.set(state="thinking", question=question, text="読み取っています…")
        got = bodylog.read(getattr(self.brain, "free", None), question, now, asked, last)
        if got is bodylog.DOWN:
            got = bodylog.guess_mood(question, now.date()) if kind == "mood" or (guess and "mood" in guess["slots"]) else None
        if not got:
            return None
        print(f"（体の記録として読み取りました：{json.dumps(got, ensure_ascii=False)}）")
        if got["sure"]:
            return self.actions.write_body(got["slots"], fix=got["type"] == "fix")
        ask = f"{bodylog.say(got['slots'])}でよいですか？"
        self.guess = got
        self._local(question, ask)
        self._expect("guess")
        return ask

    def _jot_turn(self, question: str, waiting: bool):
        """予定・その日のメモを足す頼み：無料枠の AI が言葉を分け、Ray が書く（jot.py）
        書けたら Done、聞き返したらその文、受け持ちの外なら None（ふつうの流れへ）"""
        if not self.cfg.get("actions", {}).get("jot", True):
            return None
        st, self.jotting = (self.jotting if waiting else None), None
        now = self.actions.now()
        new = jot.wanted(question) and not templates.match(tidy(question), self.cfg["cmd_dir"], now)
        if st and not new:
            reply = classify_reply(question)
            if reply == "yes" and st["items"]:
                return self.actions.jot(st["items"])
            if reply == "no" and len(question) <= 12:  # 「いや、16時」は言い直し
                if not re.search(r"\d", question):
                    return self._local(question, "やめておきますね")
            if len(question) > jot.MAX_CHARS or not jot.may_send(question) or templates.match(tidy(question), self.cfg["cmd_dir"], now):
                return None
        elif not new:
            return None
        else:
            st = None
        self.hub.set(state="thinking", question=question, text="読み取っています…")
        free = getattr(self.brain, "free", None)
        got = jot.read(free, question, now, st["text"] if st else "", st["asked"] if st else "")
        if not got or got["type"] == "pass":
            return None
        print(f"（予定・メモとして読み取りました：{json.dumps(got, ensure_ascii=False)}）")
        if got["type"] == "write" and got["sure"]:
            return self.actions.jot(got["items"])
        if got["type"] == "ask" and not st and self.last_by in WORK_BY and self.clock() - self.last < self._keep_sec():
            return None  # Codex・Claude との話の続き：足りないものは、前の話にあるかもしれない
        if st and st["asks"] >= jot.MAX_ASKS:
            return self._local(question, jot.SORRY)
        ask = got["text"] if got["type"] == "ask" else f"{jot.say(got['items'], now.date())}でよいですか？"
        self.jotting = {"text": f"{st['text']}\n{question}" if st else question, "asked": ask, "items": got.get("items"),
                        "asks": (st["asks"] if st else 0) + 1}
        self._local(question, ask)
        self._expect("jot")
        return ask

    def _cannot_do(self, res) -> bool:
        """答えた頭が、何も操作できない立場だったか（道具のない無料枠・Gemini・ローカル、読むだけで動かした Codex）"""
        by = getattr(res, "by", "") or ""
        if by in WORK_BY:
            return bool((getattr(res, "usage", None) or {}).get("read_only"))
        free = getattr(self.brain, "free", None)
        return by in {"gemini", "local"} | {t["name"] for t in (free.tiers() if hasattr(free, "tiers") else [])}

    def _not_saved(self, question: str, res, began: float, confirmed: bool) -> bool:
        """「記録しました」と答えたが、書けていないか。書けない頭（無料枠・Gemini）はその言葉だけで、書ける頭はファイルを見て決める"""
        by = getattr(res, "by", "") or ""
        write = bool(route.WRITE_CMD_RE.search(question) or route.WRITE_ASK_RE.search(question))
        if by not in WORK_BY:
            free = getattr(self.brain, "free", None)
            if by not in {"gemini", "local"} | {t["name"] for t in (free.tiers() if hasattr(free, "tiers") else [])}:
                return False  # Ray の部品が答えた
            asking = re.search(r"[?？]|見せて|教えて|いつ|何|どう|どれ|どこ", question)
            return write or not (asking or guard.PAST_RE.search(res.answer))
        if not write or confirmed or res.is_error:
            return False
        root = Path(self.cfg["cmd_dir"]).expanduser()
        roots = [root, brain_mod.self_dir(self.cfg), brain_mod.chat_code_dir(self.cfg), *brain_mod.extra_dirs(self.cfg)]
        return not guard.changed_since([r for r in roots if r], began, skip=[root / "Data" / "ray"])  # 会話のログは、答えるたびに変わる

    # --- 中身 ---
    def handle_audio(self, frames: bytes, gen: int | None = None, listen: bool = False) -> None:
        """録った声を文字にして答える。listen：聞き取りモードの声（聞き取れない・あいづちは、黙って聞き流す）"""
        if duration(frames) < MIN_SEC:
            self.hub.set(state="idle", text=LISTEN_IDLE_TEXT if listen else "")
            return
        self.busy.set()
        try:
            self.hub.set(state="thinking", text="聞き取っています…")
            with tempfile.TemporaryDirectory() as d:
                wav = save_wav(Path(d) / "q.wav", frames)
                try:
                    text = self.transcribe(wav, self.cfg)
                except Exception as e:
                    print(f"音声入力のエラー：{e}")
                    self._cue_say("error")
                    self.speaker.say("聞き取りでエラーが出ました")
                    self.hub.set(state="idle", text="")
                    return
            if gen is not None and gen != self.gen:
                # 聞き取りの途中で、もう次のキーが押された：この分は答えない（2つ同時に Claude が動くのを防ぐ）
                print(f"（前の聞き取りは捨てました：{text.strip()}）")
                return
            if listen and not self._listen_wanted(text):
                self.hub.set(state="idle", text=LISTEN_IDLE_TEXT)
                return
            if self._only_call(text):
                # 呼び名だけ（起きるのが遅くて言い直した、など）：答えずに、続けて聞く（2026-12-21）
                print(f"（呼び名だけでした：{text.strip()}。続けて聞きます）")
                if self.follow is None or self.listen_on:
                    self.hub.set(state="idle", text="")
                else:
                    self.sfx.play("listen")
                    self._follow_up()
                return
            self.handle_text(text)
        finally:
            self.busy.clear()

    def _only_call(self, text: str) -> bool:
        w = self.cfg.get("wake", {})
        if self.awaiting_confirm or self.guess or not w.get("enabled"):  # 確かめている最中の「OK」は返事
            return False
        from .wake import only_call
        return only_call(text, w.get("names") or ["レイ", "Ray"], w.get("confirm_hint", ""))

    def handle_text(self, question: str) -> str | None:
        question = question.strip()
        if not question:
            self.speaker.say("聞き取れませんでした")
            self.hub.set(state="idle", text="")
            return None
        print(f"🎙 {question}")
        self.last_reply = None

        self.cut.clear()
        if RESET_RE.match(question):
            self.session_id, self.awaiting_confirm = None, False
            self.deck, self.pos = [], -1
            self._screen(None)
            self.hub.set(scene=None)
            return self._local(question, "新しい話にしますね")
        if NIGHT_ON_RE.match(question):
            self.deck, self.pos = [], -1
            self._local(question, "おやすみなさい")
            self.hub.set(night=True, scene=None)
            return "おやすみなさい"
        if self.hub.state.get("night"):
            # 何か話しかけたら（「おはよう」も）画面を戻す。戻すだけの言葉なら、そこで終わり
            self.hub.set(night=False)
            if NIGHT_OFF_RE.match(question):
                return self._local(question, "画面を戻しました")
        elif NIGHT_OFF_RE.match(question) and "モード" in question:
            return self._local(question, "おやすみモードには、入っていません")  # 頭脳に回すと、ないモードの話を合わせてしまう
        if LISTEN_OFF_RE.match(question):
            return self.set_listen(False, question=question)
        if LISTEN_ON_RE.match(question):
            return self.set_listen(True, question=question)
        if GESTURE_OFF_RE.match(question):
            return self.set_gesture(False, question=question)
        if GESTURE_ON_RE.match(question):
            return self.set_gesture(True, question=question)
        if facecheck.STOP_RE.match(question):
            stopped, now = self._face_close(), self.actions.now()
            if stopped or not self.hub.state.get("face_auto"):
                return self._local(question, "顔チェックをやめました" if stopped else "顔チェックは、していません")
            self._face_rest((now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0))
            return self._local(question, "今日はもう、自動では測りません")
        if facecheck.START_RE.match(question):
            return self.start_face(question)
        if facecheck.ASK_RE.match(question):
            return self._local(question, facecheck.last_spoken(self.cfg["cmd_dir"], self.actions.now().date()))
        if self.live and not self.awaiting_confirm and live.START_RE.match(question):
            self.log(self.cfg, question, "（カメラモードを始めました）", extra={"brain": "gemini-live"})
            return self.live.start(question)  # 振り分けを通さず、画面が Gemini Live につなぐ
        body = None  # 体の記録を、ここで書けたとき
        waiting_kind = ""
        if not self.awaiting_confirm and self.actions.enabled:
            waiting_kind = self.expect[0] if self.expect and self.clock() <= self.expect[1] else ""
            phrase = self._answer_expected(question) if self.expect else None
            if phrase:
                print(f"（聞いたことへの答えとして記録します：{phrase}）")
                question = phrase  # 下の「決まった頼みごと」で記録する（書けなければ Claude へ）
            elif waiting_kind != "jot":  # 予定を聞き返した答えの「3時」を、体の記録の言い直しと取り違えない
                body = self._body_turn(question, waiting_kind)
                if isinstance(body, str):
                    return body
                if not body and waiting_kind in ("mood", "guess") and not self.alarm_ringing() and bodylog.aside(question):
                    return self._mood_again(question)
        if self.alarm_ringing() and alarm_mod.STOP_RE.match(question.strip()):
            self.stop_alarm()
            return self._local(question, "アラームを止めました")
        if not self.awaiting_confirm and self.routine and routine.QUIET_RE.match(question):
            self.routine.state.set_quiet(self.actions.now().date().isoformat(), True)
            return self._local(question, "わかりました。今日はもう、こちらからは声をかけません")
        if not self.awaiting_confirm and self.routine and routine.LOUD_RE.match(question):
            self.routine.state.set_quiet(self.actions.now().date().isoformat(), False)
            return self._local(question, "わかりました。また声をかけますね")
        if not self.awaiting_confirm and routine.MORNING_RE.match(question):
            return self.morning_brief()  # Claude を呼ばずに、コードでまとめる
        if self.driver and not self.awaiting_confirm and self.driver.takes(question):
            # 操作モード：前のアプリをその場で動かす。声では答えず、窓の字と画面の上の印で見せる
            self.hub.set(state="idle", question=question, answer="", text="")
            said = self.driver.take(question)
            self.log(self.cfg, question, said or "（操作しました）", extra={"brain": "drive"})
            return said or "（操作しています）"
        if self.dictator and not self.awaiting_confirm:
            said = self.dictator.command(question)  # 声で書くの設定・辞書
            if said is not None:
                return self._local(question, said) if said else "（書きました）"
        if not self.awaiting_confirm and screenlog.CURRENT is not None:
            said = self._screen_command(question)  # 共同操作モード：止める・再開・消す・候補（AI を呼ばない）
            if said is not None:
                return said
        if not self.awaiting_confirm and self._navigate(question):
            return "（画面の操作）"
        from . import local
        if not self.awaiting_confirm and self.deck and self.hub.state.get("scene") and not local.chatting() and decks.BACK_RE.match(question):
            return self._to_talk(question)
        if not body and not self.awaiting_confirm and self.actions.enabled:
            body = self._jot_turn(question, waiting_kind == "jot")
            if isinstance(body, str):
                return body
        self.asking = question
        self.rest = []

        confirmed = False
        prompt = question
        asked_ops, self.denied = self.denied, []  # 前の確認の分だけ。古い操作を、別の「はい」に混ぜない
        if self.awaiting_confirm:
            self.awaiting_confirm = False
            kind = classify_reply(question)
            if kind == "no":
                return self._local(question, "やめておきますね")
            if kind == "yes":
                confirmed, prompt = True, CONFIRMED_PROMPT + confirmed_note(asked_ops)

        # 聞き取りモードの間は、時間があいても同じ話の続き（だれも話さないとモードごと終わる）
        fresh = self.listen_on or self.clock() - self.last < self._keep_sec()
        session = self.session_id if (fresh or confirmed) else None
        self.hub.set(state="thinking", question=question, text="考えています…", scene=None, steps=[], deck=None, play=None)
        self.on_screen = None  # 新しい返事の画面は、同じ種類でも開く音を鳴らす
        new_deck: list[scenes.Scene] = []
        # 1つの返事で話すのは6文まで。auto_continue なら止めずに最後まで
        budget = guard.Budget(limit=10**6) if self.cfg.get("auto_continue", True) else guard.Budget()

        chat = local.chatting()
        if chat:
            self.hub.set(partial="")
        partial: list[str] = []
        suggesting: list[bool] = []

        def wait_say(line: str) -> None:
            if not self.cut.is_set():
                print(f"🔊 {line}（待ちのひとこと）")
                self._say_plain(line)

        # 待ち時間：AI を起こしたら数えはじめ、長く黙ったら「いま何をしているか」を言う（waiting.py、2026-12-15）
        # チャットから書いて頼まれたときは言わない（進み具合の行が画面に出ている）
        waiter = waiting.Waiting(wait_say)

        def on_text(t: str) -> None:
            if self.cut.is_set():
                return
            t = guard.call_name(t)  # 「持ち主」と言わない（オペレーターと呼ぶ。2026-12-26）
            mark = waiting.split(t)
            if mark is not None:  # AI を起こした印：ここから黙っている時間を数える
                if chat:
                    return  # 「明日の予定ですね。確認します。」は声の待ち時間うめ。チャットの答えには混ぜない（進み具合の行に出ている）
                waiter.begin(mark[0])
                t = mark[1]
                if not t.strip():
                    return
            elif t.strip():
                waiter.heard()
            if chat:
                # 「候補：…」から先（最後の行）は、読み上げず、少しずつの分にも入れない（画面のボタンにする）
                if suggesting:
                    return
                m = local.SUGGEST_START_RE.search(t)
                if m:
                    suggesting.append(True)
                    t = t[:m.start()]
                    if not t.strip():
                        return
            if chat and t.strip() and not scenes.has_directive(t):
                # RayChat：届いた文を、答え終わる前から画面に出す（少しずつ出す）。最後に全文で置きかわる
                s = t.strip()
                if partial and (re.match(r"^(?:[-*・]\s|\d+[.)．]\s|#|\|)", s) or not re.search(r"[。？！?!]$", partial[-1])):
                    partial.append("\n")
                partial.append(s)
                shown, _ = local.split_suggestions("".join(partial))
                self.hub.set(partial=shown)
            if scenes.has_directive(t):
                parsed = scenes.parse(t)
                start = len(new_deck)
                for sc in parsed:
                    sc.speech = guard.to_japanese(guard.drop_english(sc.speech))
                    self._prepare(sc)
                parsed = spread_steps(parsed)  # 手順の画面：話す文に合わせて、光らせる手順を進める
                new_deck.extend(parsed)
                self.deck = new_deck
                self._play(start, budget=budget)
                return
            said = budget.take(speech.clean_for_speech(guard.drop_english(t)))
            if not said:
                return
            if new_deck and ((new_deck[-1].visual or {}).get("data") or {}).get("skipped"):
                return  # 飛ばした項目の説明の続き
            if new_deck and next_step(new_deck[-1]):
                # 手順の画面：続く文ごとに、次の手順を光らせる（2026-12-06：1番を光らせたまま、2番に進まなかった）
                new_deck.append(next_step(new_deck[-1], said))
                self.deck = new_deck
                self._play(len(new_deck) - 1)
                return
            print(f"🔊 {said}")
            if new_deck:  # 場面のあとに続いた文（文ごとに届く）：その場面の話す文に足す（「もう一回」で同じに話せるように）
                new_deck[-1].speech = guard.join([new_deck[-1].speech, said])
            self._say_plain(said)

        steps: list[dict] = []
        image = question.startswith("添付画像")  # 質問の中の言葉で、決まった頼みごとにしない
        done = body or (None if (self.awaiting_confirm or confirmed or image) else self.actions.run(question))
        if done:
            # 決まった頼みごと：Ray が自分で書いた・読んだ（トークンを使わない）
            print(f"（Ray が自分で片づけました：{done.log.get('name')}）")
            if done.log.get("file") and not done.log.get("skipped"):  # 書きこめた
                self._cue_say("done")
            on_text(done.text)
            res = Result(answer=done.text, by="ray")
        else:
            # 進み具合：だれに聞いたか・どのファイルを読んだかを、画面に1行ずつ出す（答えにも残す）
            t0 = time.monotonic()

            def on_step(t: str) -> None:
                if steps and steps[-1]["text"] == t:
                    return
                steps.append({"text": t, "sec": round(time.monotonic() - t0, 1)})
                waiter.step(t)
                del steps[:-STEP_MAX]
                self.hub.set(steps=list(steps))
            progress.set_sink(on_step)
            try:
                self.answering = True
                began, held = time.time(), []  # held：「記録しました」と言い出したら、書けたかを確かめるまで話さない

                def gated(t: str) -> None:
                    if held or guard.claims_saved(t) or guard.claims_did(question, t):
                        held.append(t)
                    else:
                        on_text(t)
                res = self.brain.ask(prompt, gated, session_id=session, confirmed=confirmed)
                if guard.claims_saved(res.answer or "") and self._not_saved(question, res, began, confirmed):
                    print(f"（書けていないのに「書いた」と答えたので、言い直します：{res.by}）")
                    right = guard.drop_claims(res.answer)
                    if hasattr(self.brain, "correct_last"):
                        self.brain.correct_last(res.answer, right)
                    res.answer = right
                    held = [guard.drop_claims("\n".join(held))] if held else [guard.NOT_SAVED]
                if not confirmed and guard.claims_did(question, res.answer or "") and self._cannot_do(res):
                    print(f"（操作できないのに「した」と答えたので、言い直します：{res.by}）")
                    right = guard.drop_claims(res.answer, guard.NOT_DONE, guard.DID_RE)
                    if hasattr(self.brain, "correct_last"):
                        self.brain.correct_last(res.answer, right)
                    res.answer = right
                    held = [guard.drop_claims("\n".join(held), guard.NOT_DONE, guard.DID_RE)] if held else [guard.NOT_DONE]
                for t in held:
                    on_text(t)
            finally:
                self.answering = False
                waiter.end()
                progress.set_sink(None)
                if steps:
                    steps.append({"text": "まとめました", "sec": round(time.monotonic() - t0, 1)})
        raw = res.answer = guard.call_name(res.answer or "")
        # 許可がなくて操作を断られたのに、頭脳が「確認です。」の形で聞かなかったとき：Ray が代わりに聞いて、確認待ちにする。
        # （「はい」を受けて、次の1回だけ全部のコマンドを許す仕組みは、返事が「確認です。」で始まらないと働かない。どの頭脳でも同じにする 2026-12-08）
        denied = needs_ok(getattr(res, "denied", None), raw)
        if denied and not confirmed and not res.is_error and not is_confirm(raw):
            self.denied = denied
            ask = describe_denied(denied)
            raw = (raw.rstrip() + "\n" if raw.strip() else "") + ask
            res.answer = raw
            on_text(ask)
        res.answer = guard.to_japanese(scenes.strip_directives(raw)) or raw
        if not res.answer.strip() and not new_deck and not self.cut.is_set():
            # 頭脳が何も返さなかった（2026-12-15「最近の画面を見て気になったことは?」が無言で終わった）。黙って待機に戻らない
            res.answer = raw = EMPTY_ANSWER
            on_text(EMPTY_ANSWER)
            res.spoken = [EMPTY_ANSWER]  # 下の「失敗なら読む」で、もう一度読まない
        if budget.overflow and not self.cut.is_set() and not res.is_error:
            if self.deck and self.upto < len(self.deck) - 1:
                self.speaker.say(MORE_SCENES)
            else:
                self.rest = budget.rest
                self.speaker.say(MORE_TEXT)
        if res.session_id:
            self.session_id = res.session_id
        self.last, self.last_by = self.clock(), getattr(res, "by", "") or ""
        if res.is_error and not res.spoken:
            self._cue_say("error")
            on_text(res.answer)
        self.awaiting_confirm = (not res.is_error) and (is_confirm(res.answer) or is_confirm(raw))
        self.log(self.cfg, question, res.answer,
                 extra={"raw": raw if raw.strip() != res.answer else "", "trimmed": budget.overflow,
                        "brain": getattr(res, "by", ""), "rewrite": getattr(res, "rewrite", None),
                        "search": getattr(res, "search", None), "usage": getattr(res, "usage", None),
                        "action": done.log if done else None, **intent.shadow(self.cfg, question),
                        **({"intent_pick": pick} if (pick := not done and getattr(self.brain, "last_intent", None)) else {})})
        # チャットの画面（RayChat）用：書き方を残した答えの全文と、答えた頭。声で聞いた分も出す
        # 読み上げ用に直す前（改行・箇条書き・英字を残す）。画面の指示の行だけ消す
        # 改行は残す（strip_directives は読み上げ用に1つの文へつなぐので使わない）
        kept = "\n".join(l for l in scenes.normalize(raw or "").splitlines() if not scenes.DIRECTIVE_RE.match(l)).strip()
        kept, suggest = local.split_suggestions(kept)
        shown = chat_scenes(new_deck)
        self.last_reply = {"text": guard.no_chinese(kept) or res.answer, "by": getattr(res, "by", "") or "",
                           "note": getattr(self.brain, "pick_note", "") or "",
                           **({"scenes": shown} if shown else {}),
                           **({"steps": steps} if len(steps) > 2 else {}),
                           **({"suggest": suggest} if suggest and not self.awaiting_confirm else {})}
        if chat:
            self.hub.set(partial="")
        print("💬 " + json.dumps(self.last_reply, ensure_ascii=False))
        self.speaker.wait(timeout=SPEAK_MAX)
        extra = {**self._board(), **self._play_state(focus=self.picked)} if self.deck is new_deck and new_deck else {}
        if self.awaiting_confirm:
            extra["scene"] = {"kind": "confirm", "data": {"text": res.answer}, "index": 0, "total": 1}
            self._screen("confirm")
        self.hub.set(state="confirm" if self.awaiting_confirm else "idle", answer=res.answer, text="", steps=[], **extra)
        if not res.is_error and not self.cut.is_set() and (asks_more(res.answer) or budget.overflow):
            self._follow_up()
        return res.answer

    def _keep_sec(self) -> float:
        """前の話の続きとみなす秒数。Claude・Codex が答えたあとは長くする（work_timeout）"""
        sec = self.cfg["conversation_timeout"]
        return max(sec, self.cfg.get("work_timeout", 0)) if self.last_by in WORK_BY else sec

    def _follow_up(self) -> None:
        """「続きを話しましょうか？」のあと、ボタンなしで少しのあいだ聞く（話さなければ、そのまま待つ）"""
        if self.follow is None or self.listen_on:  # 聞き取りモードなら、いつも聞いている
            return
        gen = self.gen

        def run() -> None:
            while self.busy.is_set() and gen == self.gen:  # いまの答えの処理が終わるまで待つ
                time.sleep(0.1)
            time.sleep(min(1.0, getattr(self.sfx, "left", lambda: 0.0)()))  # 効果音を、話した声と聞き間違えないように
            if gen != self.gen or self.cut.is_set():
                return
            self.hub.set(state="listening", text="聞いています…")
            try:
                frames = self.follow(lambda: self.gen != gen or self.busy.is_set())
            except Exception as e:
                print(f"続きの聞き取りのエラー：{e}")
                frames = b""
            if frames and gen == self.gen:
                self.submit_audio(frames)
            elif gen == self.gen and self.hub.state.get("state") == "listening":
                self.hub.set(state="idle", text="")

        threading.Thread(target=run, daemon=True).start()

    # --- 画面を見せながら話す ---
    def _prepare(self, sc: scenes.Scene) -> None:
        """場面の絵を作る。ウェブの写真は時間がかかるので、あとから足す"""
        if not sc.kind:
            return
        sc.visual = visuals.build(sc.kind, sc.params, self.cfg)
        if sc.visual["kind"] == "image":
            self._prepare_image(sc)
        if sc.visual["kind"] == "web" and decks.web_url(sc.visual["data"].get("url")):
            sc.visual["data"]["shot_pending"] = True

            def take(sc=sc):
                name = self.shot(sc.visual["data"]["url"], sc.visual["data"].get("quote", ""))
                sc.visual["data"]["shot_pending"] = False
                if name:
                    sc.visual["data"]["shot"] = f"/shot/{name}"
                    if 0 <= self.pos < len(self.deck) and self.deck[self.pos] is sc:
                        self._show(self.pos, state=self.hub.state.get("state") or "speaking")
                self._refresh_board(sc)
            threading.Thread(target=take, daemon=True).start()
        elif sc.visual["kind"] == "sources":
            # 調べたページの一覧：上から SOURCE_SHOTS 件の写真を、裏で1件ずつ撮って足していく
            items = [it for it in (sc.visual["data"].get("items") or [])[:SOURCE_SHOTS] if it.get("url")]
            for it in items:
                it["shot_pending"] = True

            def take_all(sc=sc, items=items):
                for it in items:
                    if self.cut.is_set():
                        it["shot_pending"] = False
                        continue
                    name = self.shot(it["url"])
                    it["shot_pending"] = False
                    if name:
                        it["shot"] = f"/shot/{name}"
                    self._refresh_board(sc)
                    if 0 <= self.pos < len(self.deck) and self.deck[self.pos] is sc:
                        self._show(self.pos, state=self.hub.state.get("state") or "speaking")
            if items:
                threading.Thread(target=take_all, daemon=True).start()

    def _show(self, i: int, state: str = "speaking") -> None:
        sc = self.deck[i]
        last_visual = next((self.deck[j].visual for j in range(i, -1, -1) if self.deck[j].visual), None)
        scene = dict(last_visual, index=i, total=len(self.deck)) if last_visual else None
        self._cue_scene(i, scene["kind"] if scene else None)
        self.seen, self.picked = max(self.seen, i) if self.board_of is self.deck else i, None
        self.resume, self.told = None, False
        self.hub.set(state=state, text=decks.subtitle(sc), scene=scene, **self._board(), **self._play_state(speaking=state == "speaking"))

    # --- パネルを並べて残す画面（台本 deck と、再生の状態 play を画面へ送る） ---
    def _board(self) -> dict:
        """今の場面の列を台本にする。返事が文ごとに届く間は、場面がうしろに足されていく（id と前の場面は変わらない）"""
        if not self.board or not self.deck:
            return {}
        if self.board_of is not self.deck:
            self.board_of, self.board_id = self.deck, self.board_id + 1
        return {"deck": {"id": self.board_id, "scenes": decks.build(self.deck)}}

    def _play_state(self, speaking: bool = False, focus: str | None = None) -> dict:
        """再生の状態。focus が None なら全体を見せる。target：「そこ」が指すパネル"""
        if not self.board or not self.deck or self.board_of is not self.deck:
            return {}
        if speaking and 0 <= self.pos < len(self.deck):
            focus = self._target()
        return {"play": {"deck": self.board_id, "status": decks.statuses(len(self.deck), self.pos, self.seen, speaking),
                         "focus": focus, "target": self._target(), "resume": self._resume_panel()}}

    def _resume_panel(self) -> str | None:
        """「続きから話す」で始まるパネル。止めた説明がなければ None"""
        if not self.resume or self.resume[0] is not self.deck:
            return None
        return decks.build(self.deck)[self.resume[1]]["focus"] or self._target()

    def _target(self) -> str | None:
        """「そこ」が指すパネル：画面で押したもの、なければ、いま（最後に）話したもの"""
        script = decks.build(self.deck)
        return self.picked or (script[self.pos]["focus"] if 0 <= self.pos < len(script) else None)

    def _refresh_board(self, sc: scenes.Scene) -> None:
        """あとから撮れた写真を、もう話し終えたパネルにも足す"""
        if self.board_of is self.deck and any(x is sc for x in self.deck) and self.hub.state.get("scene"):
            self.hub.set(**self._board())

    def pick_panel(self, pid: str, side: str = "") -> bool:
        """画面でパネルを押した：そのパネルに寄せる（空なら全体に戻す）。side は、押したパネルのある側。話している途中なら、話を止めてその場面へ"""
        state = self.hub.state.get("state")
        if self.board_of is not self.deck or not self.deck or state not in ("idle", "listening", "speaking") or (state == "speaking" and not pid):
            return False
        if pid and pid not in {p["id"] for p in decks.panels(decks.build(self.deck))}:
            return False
        if state == "speaking":
            self.cut.set()  # 先に止める（このあと次の場面が始まって、止めた場所がずれないように）
            i = self.pos + bool(self.told)
            self.resume = (self.deck, i, self.answering) if 0 <= i < len(self.deck) else None
            self.speaker.stop()
            if self.brain:
                self.brain.cancel()
            self.hub.set(state="idle", text="")
        if pid:
            self.sfx.play("lock", side=side)
        self.picked = pid or None
        self.hub.set(**self._play_state(focus=self.picked))
        return True

    def retry_panel(self, pid: str) -> bool:
        """取れなかったパネルの「もう一度試す」。取れたら、パネルをその場で入れかえる"""
        deck = self.deck
        if self.board_of is not deck or not deck:
            return False
        ok = False
        for sc, row in zip(deck, decks.build(deck)):
            if (row["panel"] or {}).get("id") == pid and ((sc.visual or {}).get("data") or {}).get("retry"):
                self._prepare(sc)
                ok = not sc.visual["data"].get("error")
                self._refresh_board(sc)
                self.sfx.play("done" if ok else "error")
        return ok

    def _to_talk(self, question: str) -> str:
        self.deck, self.pos = [], -1
        self._screen(None)
        self.hub.set(scene=None, deck=None, play=None)
        return self._local(question, "はい。いつでも話しかけてください")

    def _prepare_image(self, sc: scenes.Scene) -> None:
        """画像のパネル：Cmd の中の画像は写して出す。外の画像は、持ち主の話でないときだけ読みこむ
        （アドレスに持ち主のデータを混ぜて、外へ送らせないため）。出せないときはリンクにする"""
        from .route import maybe_owner
        d = sc.visual["data"]
        src, url = str(d.get("image") or ""), decks.web_url(d.get("image"))
        if not url:
            d["image"] = decks.local_image(src, self.cfg["cmd_dir"]) if src else None
        elif maybe_owner(" ".join([self.asking, str(d.get("title") or ""), str(d.get("body") or ""), sc.speech]), self.cfg["cmd_dir"]):
            d["image"], d["link"] = None, d.get("link") or url
        if not d.get("image") and not d.get("link"):
            d["body"] = "\n".join(x for x in (str(d.get("body") or ""), "（画像を出せませんでした）") if x)

    def present(self, raw) -> int:
        """手で書いた台本（JSON）を再生する。頭（AI）は呼ばない。場面の数を返す"""
        parsed = decks.from_json(raw)
        self.busy.set()
        try:
            self.cut.clear()
            self.asking, self.seen = "", -1
            for sc in parsed:
                if not sc.visual:
                    self._prepare(sc)
            self.deck, self.pos, self.on_screen = parsed, -1, None
            self.hub.set(state="speaking", question="", answer="", text="", scene=None, deck=None, play=None)
            self._play_out(0)
        finally:
            self.busy.clear()
        return len(parsed)

    def _play_out(self, start: int, partial: bool = False) -> None:
        """start の場面から終わりまで話す。partial：答えを作っている途中で止めたので、この先の場面はない"""
        deck = self.deck
        self._play(start)
        if partial and not self.cut.is_set():
            self._say_plain(PARTIAL_END)
        self.speaker.wait(timeout=SPEAK_MAX)
        if self.deck is deck and (not self.cut.is_set() or self.picked):
            self.hub.set(state="idle", text="", **self._play_state(focus=self.picked))

    def _screen(self, kind: str | None, side: str = "") -> None:
        """画面が無い所に出たときだけ、開く音を鳴らす。種類が変わる・閉じるだけなら鳴らさない"""
        if kind and not self.on_screen:
            self.sfx.play("open", side=side)
        self.on_screen = kind

    def _cue_say(self, name: str) -> None:
        """声の順番が来たら、その前に音を鳴らす（声は、音が終わるまで待つ）"""
        self.speaker.say("", on_start=lambda: None if self.cut.is_set() else self.sfx.play(name))

    def _cue_scene(self, i: int, kind: str | None) -> None:
        """場面の音：失敗・最初のパネル・同じパネルで光らせる所が変わったとき。次のパネルへ進むだけなら無音"""
        script = decks.build(self.deck)
        row = script[i]
        was, self.cued = self.cued, (self.deck, row["focus"], row["highlight"])
        if was[0] is self.deck and was[1:] == self.cued[1:]:  # 写真があとから入った、など
            self.on_screen = kind
            return
        if ((self.deck[i].visual or {}).get("data") or {}).get("error"):
            self.sfx.play("error")
            self.on_screen = kind
        elif was[0] is self.deck and was[1] == row["focus"] and row["highlight"] not in (None, []) and self.on_screen:
            if self.clock() - self.marked >= MARK_GAP:  # 1文ごとに進む手順でも、同じ間隔で鳴り続けないように
                self.marked = self.clock()
                self.sfx.play("tick" if self.deck[i].kind in ("table", "timeline", "steps") else "mark")
        else:  # パネルが1つだけの返事は、画面いっぱいに出るので、向きなし
            self._screen(kind, decks.side(row) if self.board and len(decks.panels(script)) > 1 else "")

    def _play(self, start: int, stop: int | None = None, budget: guard.Budget | None = None) -> None:
        """start の場面から順に、読み上げの順番待ちに入れる。budget があれば、その文の数まで

        話し終わるのは待たない（次の場面の声を、今の場面を話している間に作っておくため。場面の間に間があかない）。
        画面は、その場面の声が鳴り始めたときに切り替える。待つのは呼んだ側（speaker.wait）"""
        end = len(self.deck) if stop is None else min(stop, len(self.deck))
        deck = self.deck
        for i in range(start, end):
            if self.cut.is_set():
                return
            if self._skips(deck, i):
                deck[i].visual["data"]["skipped"] = True
                deck[i].speech = f"{deck[i].visual['data']['error']}。この項目を飛ばします。"
                deck[i].params = {k: v for k, v in deck[i].params.items() if k != "subtitle"}
            text = deck[i].speech
            if budget is not None and text:
                text = budget.take(text, opener_ok=False)  # 場面の文は全部数える
                if not text:
                    return  # 決まった文の数を話し終えた。残りの場面は「次」で
            self.upto = i

            def show(i=i):
                if self.deck is deck and not self.cut.is_set():
                    self.pos = i
                    self._show(i)
            if text:
                print(f"🔊 {text}")
            self.speaker.say(text or "", on_start=show)

    def _skips(self, deck: list, i: int) -> bool:
        """絵を出せず、やり直しても出ない場面か。前後に別の場面があるときだけ飛ばす（それだけの返事なら、答えを話す）"""
        from . import local
        data = (deck[i].visual or {}).get("data") or {}
        return bool(self.board and len(deck) > 1 and data.get("skip") and not local.chatting())

    def _say_plain(self, said: str) -> None:
        """場面の指示のない文。字幕は、その文が鳴り始めたときに変える"""
        def show() -> None:
            self.told = True
            self.hub.set(state="speaking", text=said)
        self.speaker.say(said, on_start=show)

    def _navigate(self, question: str) -> bool:
        q = question.strip()
        if self.resume and self.resume[0] is self.deck and RESUME_RE.match(q):
            _, start, partial = self.resume
            self._play_out(start, partial)
            return True
        if self.rest and NEXT_RE.match(q) and not (self.deck and self.pos < len(self.deck) - 1):
            budget = guard.Budget()
            said = budget.take("".join(self.rest))
            self.rest = budget.rest
            print(f"🔊 {said}")
            self.hub.set(state="speaking", text=said)
            self.speaker.say(said)
            if self.rest:
                self.speaker.say(MORE_TEXT)
            self.speaker.wait(timeout=SPEAK_MAX)
            self.hub.set(state="idle", text="")
            return True
        if not self.deck and not self.hub.state.get("scene"):
            return False
        if BIG_RE.match(q) or SMALL_RE.match(q):
            self.hub.set(zoom=bool(BIG_RE.match(q)))
            return True
        if CLOSE_RE.match(q):
            self.deck, self.pos = [], -1
            self._screen(None)
            self.hub.set(state="idle", scene=None, text="", deck=None, play=None)
            return True
        if not self.deck:
            return False
        if NEXT_RE.match(q):
            target = self.pos + 1
            if target >= len(self.deck):
                self.speaker.say("これで最後です")
                self.hub.set(state="idle")
                return True
        elif BACK_RE.match(q):
            target = max(0, self.pos - 1)
        elif AGAIN_RE.match(q):
            target = 0
        else:
            return False
        again = bool(AGAIN_RE.match(q))
        self._play(target, None if again else target + 1)
        self.speaker.wait(timeout=SPEAK_MAX)
        self.hub.set(state="idle", text="", **self._play_state(focus=None if again else self._target()))
        return True

    # --- 聞き取りモード（「ずっと聞いて」） ---
    def set_listen(self, on: bool, question: str = "", reason: str = "") -> str:
        """聞き取りモードを入れる・切る。入っている間は、話すたびに聞き取って答える（キーもウェイクワードもいらない）。
        Ray が話している・考えている間は聞かない（自分の声を拾わない）。だれも話さないまま idle_minutes たつと終わる"""
        c = self.cfg.get("listen", {})
        if on:
            if not c.get("enabled", True) or self.listen_fn is None:
                return self._local(question, "聞き取りモードは、この Ray では使えません")
            if self.listen_on:
                return self._local(question, "もう聞き取りモードです。終わるときは、聞き取り終わり、と言ってください")
            self.listen_on, self.listen_last = True, self.clock()
            self.listen_id += 1
            self.hub.set(listen={"on": True, "id": self.listen_id, "name": str(c.get("name") or "")})
            name = str(c.get("name") or "")
            how = f"{name}、と呼んでから話してください" if name else "そのまま話しかけてください"
            answer = self._local(question, f"聞き取りモードにします。{how}。終わるときは、聞き取り終わり、と言ってください")
            print("（聞き取りモード：声はこの Mac の中で文字にします）")
            self._listen_loop(self.listen_id)
            return answer
        was = self.listen_on
        self.listen_on = False
        self.hub.set(listen={"on": False, "id": self.listen_id, "reason": reason or "user"})
        if question:
            return self._local(question, "聞き取りモードを終えます" if was else "聞き取りモードには、入っていません")
        if was and reason == "idle":
            said = "しばらく話がなかったので、聞き取りモードを終えます"
            print(f"🔊 {said}")
            self.speaker.say(said)
            self.hub.set(state="idle", text="")
        return ""

    def _listen_wanted(self, text: str) -> bool:
        """聞き取りモードで聞こえた言葉に、答えるか（空・あいづち・名前のない話は聞き流す）"""
        t = (text or "").strip()
        if not t:
            return False
        asked = str(self.hub.state.get("answer") or "").rstrip().endswith(("？", "?")) and self.clock() - self.last < 60
        if self.awaiting_confirm or self.expect or asked:  # 「はい」「いいえ」・Ray から聞いたことへの答えを待っている
            return True
        if LISTEN_NOISE_RE.match(t):
            print(f"（聞き取りモード：聞き流しました：{t}）")
            return False
        name = str(self.cfg.get("listen", {}).get("name") or "")
        if name and name not in t and not LISTEN_OFF_RE.match(t):
            print(f"（聞き取りモード：「{name}」がないので聞き流しました：{t[:30]}）")
            return False
        self.listen_last = self.clock()
        return True

    def _listen_ready(self) -> bool:
        """いま聞いてよいか（Ray が話している・考えている・カメラモードの間は聞かない）"""
        working = self.worker is not None and self.worker.is_alive()
        writing = getattr(self, "dictator", None)
        if writing is not None and writing.active.is_set():
            return False  # 声で書いている間は、頼みとして聞かない
        return (not self.busy.is_set() and not working and self.speaker.wait(timeout=0)
                and not (self.live and getattr(self.live, "active", False))
                and self.hub.state.get("state") in ("idle", "confirm", "listening"))

    def _listen_loop(self, lid: int) -> None:
        c = self.cfg.get("listen", {})

        def mine() -> bool:
            return self.listen_on and self.listen_id == lid

        def run() -> None:
            while mine():
                if not self._listen_ready():
                    time.sleep(0.2)
                    continue
                time.sleep(0.4)  # 話し終えた直後の響きを聞かない
                if not (mine() and self._listen_ready()):
                    continue
                if self.hub.state.get("state") == "idle" and not self.hub.state.get("text"):
                    self.hub.set(text=LISTEN_IDLE_TEXT)
                gen = self.gen
                try:
                    frames = self.listen_fn(30, lambda: not mine() or self.gen != gen or not self._listen_ready())
                except Exception as e:  # マイクのエラーで、モードごと止めない（少し待ってやり直す）
                    print(f"聞き取りモードのマイクのエラー：{e}")
                    time.sleep(2)
                    frames = b""
                if not mine():
                    return
                if frames and gen == self.gen:
                    self.handle_audio(frames, self.gen, listen=True)
                elif self.clock() - self.listen_last > float(c.get("idle_minutes", 10)) * 60:
                    self.set_listen(False, reason="idle")
                    return

        threading.Thread(target=run, daemon=True).start()

    def set_gesture(self, on: bool, question: str = "", quiet: bool = False) -> str:
        """手で操作するモードを入れる・切る。画面が live の合図と同じように hub の gesture を見て、カメラを開け閉めする"""
        g = self.cfg.get("gesture", {})
        if on and (not g.get("enabled", True) or self.vision is None):
            answer = "手で操作するモードは、画面を出しているときだけ使えます" if self.vision is None else "手で操作するモードは止めてあります"
            return answer if quiet else self._local(question, answer)
        if on and self.vision.status != "ready":
            self.vision.start()
            answer = "手を見分ける準備をしています。少し待ってから、もう一度言ってください"
            return answer if quiet else self._local(question, answer)
        self.gesture_id += 1
        self.hub.set(gesture={"on": on, "id": self.gesture_id, "idle_min": g.get("idle_minutes", 10)})
        answer = GESTURE_HELP if on else "手での操作をやめました"
        return answer if quiet else self._local(question, answer)

    # --- 顔チェック（facecheck.py）：画面が顔の色の平均だけを送ってくる。映像は来ない ---
    FACE_WAIT_SEC = 45  # 測る長さに足して待つ秒数（カメラの用意・顔を合わせる時間）

    def start_face(self, question: str) -> str:
        f = self.cfg.get("face", {})
        if not f.get("enabled", True):
            return self._local(question, "顔チェックは止めてあります")
        if self.vision is None:
            return self._local(question, "顔チェックは、画面を出しているときだけ使えます")
        if self.live and self.live.active:
            return self._local(question, "カメラモードの間は測れません。終わってから、もう一度言ってください")
        if not self.vision.face_ready:
            self.vision.start()
            self.vision.start_face()
            return self._local(question, "顔を見つける準備をしています。少し待ってから、もう一度言ってください")
        sec = max(30, min(60, int(f.get("seconds", 45))))
        with self.face_lock:
            if self.face_on:
                again = True
            else:
                again, self.face_on = False, True
                self.face_id += 1
                fid = self.face_id
        if again:
            return self._local(question, "いま測っています。そのまま動かずにいてください")
        answer = self._local(question, f"カメラに顔を映してください。枠が出たら、10秒ほど動かずにいてください。はっきり取れないときは、{sec}秒まで続けます")
        with self.face_lock:
            if not self.face_on or self.face_id != fid:  # 話している間に、やめた
                return answer
            self.face_timer = threading.Timer(sec + self.FACE_WAIT_SEC, self.finish_face, args=({"id": fid, "error": "timeout"},))
            self.face_timer.daemon = True
            self.face_timer.start()
        self.hub.set(face={"on": True, "id": fid, "sec": sec})
        return answer

    # 自動の顔チェック（2026-12-27）：言わなくても、Mac の前に顔が10秒続けて映れば測る。声は出さず、結果を小さく出すだけ
    FACE_RETRY_MIN = 10  # 測れなかったとき、次に試すまでの分

    def face_due(self) -> bool:
        f = self.cfg.get("face", {})
        if not (f.get("enabled", True) and f.get("auto", False)) or self.vision is None or not self.vision.face_ready:
            return False
        now = self.actions.now()
        if self.face_next and now < self.face_next:
            return False
        last = facecheck.last_time(self.cfg["cmd_dir"], now.date())
        return last is None or now - last >= dt.timedelta(hours=float(f.get("every_hours", 3)))

    def face_tick(self) -> None:
        """測る時間かどうかを画面に知らせる。変わったときだけ送る"""
        due = self.face_due()
        if self.hub.state.get("face_auto", False) != due:
            self.hub.set(face_auto=due)

    def face_watch(self, every: float = 20.0) -> None:
        def loop():
            while True:
                try:
                    self.face_tick()
                except Exception as e:  # noqa: BLE001
                    print(f"自動の顔チェックの準備ができませんでした：{e}")
                time.sleep(every)
        threading.Thread(target=loop, daemon=True).start()

    def _face_rest(self, until: dt.datetime) -> None:
        self.face_next = until
        self.hub.set(face_auto=False)

    def _face_auto(self, d: dict) -> dict:
        """自動で測っている画面から：{"auto", "samples"}（途中の確かめは "look"）か {"auto", "cancel"}"""
        now = self.actions.now()
        if d.get("error"):
            code = d["error"] if d["error"] in facecheck.WHY else "bad"
            print(f"（自動の顔チェック：測れませんでした。{facecheck.WHY[code]}）")
            self._face_rest(now + (dt.timedelta(hours=1) if code == "camera" else dt.timedelta(minutes=self.FACE_RETRY_MIN)))
            return {"ok": True, "measured": False}
        if d.get("cancel"):
            self._face_rest(now + dt.timedelta(hours=float(self.cfg["face"].get("every_hours", 3))))
            return {"ok": True, "cancel": True}
        ended = {"ok": False, "error": "この顔チェックは、もう終わっています"}
        if not self.hub.state.get("face_auto") or self.face_on:
            return ended
        try:
            result = facecheck.analyze(d.get("samples"), strict=True)
        except facecheck.CannotMeasure as e:
            if d.get("look"):
                return {"ok": True, "more": True}
            print(f"（自動の顔チェック：測れませんでした。{e}）")
            self._face_rest(now + dt.timedelta(minutes=self.FACE_RETRY_MIN))
            return {"ok": True, "measured": False}
        with self.face_lock:  # 2つの画面から届いても、記録は1回だけ
            if not self.hub.state.get("face_auto"):
                return ended
            self._face_rest(now + dt.timedelta(hours=float(self.cfg["face"].get("every_hours", 3))))
        saved = True
        try:
            path = facecheck.record(self.cfg["cmd_dir"], {**result, "auto": True}, now)
            actions.save(self.cfg, path, f"顔チェック {path.stem}")
        except (OSError, ValueError) as e:
            print(f"顔チェックを記録できませんでした：{e}")
            saved = False
        return {"ok": True, "measured": True, "hr": result["hr"], "saved": saved}

    def _face_close(self, fid: int | None = None, **extra) -> bool:
        """測るのを終える。もう終わっている（別の回の）返事なら False"""
        with self.face_lock:
            if not self.face_on or (fid is not None and fid != self.face_id):
                return False
            self.face_on = False
            if self.face_timer:
                self.face_timer.cancel()
                self.face_timer = None
        self.hub.set(face={"on": False, "id": self.face_id, **extra})
        return True

    def finish_face(self, d: dict) -> dict:
        """画面からの返事：{"id", "samples"} か {"id", "error"} か {"id", "cancel": true}
        "look": true は、測っている途中の確かめ。はっきり取れていれば、そこで終える。まだなら、何も言わずに続ける"""
        if d.get("auto"):
            return self._face_auto(d)
        fid = d.get("id")
        if d.get("look"):
            if not self.face_on or type(fid) is not int or fid != self.face_id:
                return {"ok": False, "error": "この顔チェックは、もう終わっています"}
            try:
                facecheck.analyze(d.get("samples"))
            except facecheck.CannotMeasure:
                return {"ok": True, "more": True}
        if type(fid) is not int or not self._face_close(fid):
            return {"ok": False, "error": "この顔チェックは、もう終わっています"}
        if d.get("cancel"):
            return {"ok": True, "cancel": True}
        try:
            if d.get("error"):
                code = str(d["error"])
                raise facecheck.CannotMeasure(code if code in facecheck.WHY else "bad")
            result = facecheck.analyze(d.get("samples"))
        except facecheck.CannotMeasure as e:
            print(f"（顔チェック：測れませんでした。{e}）")
            text = facecheck.failed(e.code)
            self.hub.set(face={"on": False, "id": fid, "done": {"ok": False, "text": str(e)}})
            self.notify(text, "顔チェック", source="ray")
            return {"ok": True, "measured": False}
        text = facecheck.spoken(result)
        try:
            path = facecheck.record(self.cfg["cmd_dir"], result, self.actions.now())
            actions.save(self.cfg, path, f"顔チェック {path.stem}")
        except (OSError, ValueError) as e:
            print(f"顔チェックを記録できませんでした：{e}")
            text = f"心拍数は{result['hr']}くらいです。ただ、記録はできませんでした。"
        self.hub.set(face={"on": False, "id": fid, "done": {"ok": True, "hr": result["hr"]}})
        self.notify(text, "顔チェック", source="ray")
        return {"ok": True, "measured": True}

    # --- 共同操作モード（screenlog.py）の声の指示 ---
    SCREEN_CONFIRM_SEC = 60

    def _screen_command(self, q: str) -> str | None:
        sl = screenlog.CURRENT
        pend = getattr(self, "screen_delete", None)
        if pend:
            self.screen_delete = None
            if self.clock() < pend[1]:
                kind = classify_reply(q)
                if kind == "yes":
                    sl.delete_recent(pend[0])
                    return self._local(q, f"{'今日' if pend[0] is None else f'直近{pend[0]}分'}の画面の記録を消しました")
                if kind == "no":
                    return self._local(q, "消すのはやめておきますね")
        if screenlog.PAUSE_RE.match(q):
            sl.set_paused(True)
            return self._local(q, "画面の記録を止めました。また始めるときは、画面の記録を再開して、と言ってください")
        if screenlog.RESUME_RE.match(q):
            sl.set_paused(False)
            return self._local(q, "画面の記録を再開しました")
        m = screenlog.DELETE_RE.match(q)
        if m:
            minutes = screenlog.num(m[1]) if m[1] else None
            if minutes == 0:
                return None
            self.screen_delete = (minutes, self.clock() + self.SCREEN_CONFIRM_SEC)  # 取り消せないので、確かめてから
            return self._local(q, f"確認です。{'今日' if minutes is None else f'直近{minutes}分'}の画面の記録を消します。よいですか？")
        if screenlog.CANDS_RE.match(q):
            return self._screen_cands(q)
        m = screenlog.KEEP_RE.match(q) or screenlog.DROP_RE.match(q)
        if m and getattr(self, "screen_shown", None):
            keep = bool(screenlog.KEEP_RE.match(q))
            ids = self.screen_shown if (not keep and not m[1]) else []
            if m[1]:
                i = screenlog.num(m[1]) - 1
                if not 0 <= i < len(self.screen_shown):
                    return self._local(q, f"候補は{len(self.screen_shown)}番までです")
                ids = [self.screen_shown[i]]
            if not keep:
                for cid in ids:
                    sl.store.set_cand(cid, "dropped")
                return self._local(q, "その候補は消しました" if len(ids) == 1 else "候補を全部消しました")
            return self._local(q, self._screen_keep(ids[0]))
        return None

    def _screen_cands(self, q: str) -> str:
        sl = screenlog.CURRENT
        sl.ingest()
        sl.scan()
        rows = sl.store.cands()
        if not rows:
            self.screen_shown = []
            return self._local(q, "画面から拾った候補は、今はありません")
        self.screen_shown = [r[0] for r in rows]
        import datetime as _dt
        table = {"title": "画面から拾った候補", "columns": ["番号", "種類", "中身", "どこで"],
                 "rows": [[str(i + 1), kind, text, f"{_dt.datetime.fromtimestamp(ts):%H:%M} {app}"]
                          for i, (_id, ts, kind, text, app, _title) in enumerate(rows)]}
        said = f"画面から拾った候補が{len(rows)}件あります。残すものは、1番を残して、のように番号で言ってください"
        # 中身は画面にだけ出す（声と会話のログには、件数だけ）
        self.announce(f"@画面 表 {json.dumps(table, ensure_ascii=False)}\n{said}", title="画面の候補", source="ray")
        return said

    def _screen_keep(self, cid: int) -> str:
        sl = screenlog.CURRENT
        row = next((r for r in sl.store.cands() if r[0] == cid), None)
        if row is None:
            return "その候補は、もうありません"
        _id, ts, kind, text, app, _title = row
        try:
            rel = screenlog.save_candidate(self.cfg, kind, text, app, ts)
        except Exception as e:  # noqa: BLE001
            print(f"候補を残せませんでした：{e}")
            return "書く先の形が合わなかったので、残していません"
        sl.store.set_cand(cid, "kept")
        where = "エラーと対処のノート" if rel.startswith("Notes/") else ("今日のデイリーのメモ" if "デイリー" in rel else "インボックス")
        return f"{where}に残しました"

    def _local(self, question: str, answer: str) -> str:
        """Claude を呼ばずに返す返事"""
        print(f"🔊 {answer}")
        self.speaker.say(answer)
        self.log(self.cfg, question, answer)
        self.hub.set(state="idle", question=question, answer=answer, text="")
        return answer
