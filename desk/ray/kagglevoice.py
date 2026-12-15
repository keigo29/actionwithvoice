"""Kaggle を声で動かす（段階2。2026-12-14）。中身は kagglerun.py（段階1）を呼ぶだけ。Claude は呼ばない

  「振り分けのモデルを学習し直して」 → 外に出す件数を言って「はい」を待つ → 「はい」で Kaggle へ（裏で）
  「学習どうなった？」               → 順番待ち・学習中（何分）・終わった（試験の結果）
  「新しいモデルにして」             → 試験に通っていれば入れ替える
  「前のモデルに戻して」             → 1つ前に戻す
  「GPU の残りは？」                 → 今週の残り
  「Kaggle の新しいコンペある？」     → 探す言葉（compe_words）で、新しく始まったコンペ（kagglenews.py）

- [kaggle] username が無ければ何もしない（これまでどおり Claude へ）
- 学習を始めるのは「はい」と言われたときだけ（データを Mac の外に出すため。60秒で取り消し）
- 学習の間は、裏で5分ごとに様子を見る。終わったら結果を取ってきて試験し、知らせる（入れ替えは言われるまでしない）
  Ray を起動し直しても、動いている学習があれば見守りを続ける（resume）
- 知らせが会話に埋もれて話せなかったときのために、朝のまとめにも1回だけ足す（news）

段階3（自動で回す）：外に出してよい記録が前の学習より min_new 件（既定30）以上増え、every_days 日（既定7）たったら、
朝のまとめの最後で「学習し直すなら『はい』と言ってください」と聞く（1日1回。睡眠を聞く日は聞かない）。
「はい」で段階2と同じ流れ。auto_use = true なら、試験に通ったモデルを言われる前に入れ替えて知らせる（既定は false）
"""

from __future__ import annotations

import re
import threading
import time
from typing import Callable

from . import intent, kagglenews, kagglerun

JOB = "intent"
NAME = "振り分けのモデル"
KAGGLE_WORD = r"(?:kaggle|カグル|ケグル|カグラ)"
RUN_RE = re.compile(r"(?:振り分け|振りわけ|分類)(?:の)?(?:モデル)?.{0,8}?(?:学習し直|学習しなおし|再学習|学習させ|学習して|鍛え直)"
                    rf"|{KAGGLE_WORD}で.{{0,8}}学習", re.I)
STATUS_RE = re.compile(rf"(?:学習|{KAGGLE_WORD}).{{0,8}}(?:どう(?:なった|なってる|ですか)?|進み|終わった|状況|様子)", re.I)
USE_RE = re.compile(r"(?:新しい|学習した)(?:モデル|の)に(?:して|変えて|入れ替え|切り替え)|新しいモデルを使って")
ROLLBACK_RE = re.compile(r"(?:前|元|もと)の(?:モデル)に戻して")
QUOTA_RE = re.compile(r"(?:gpu|ジーピーユー).{0,8}(?:残り|どれくらい|使った|あと何時間)", re.I)
COMPE_RE = re.compile(rf"{KAGGLE_WORD}.{{0,8}}コンペ", re.I)  # 「会社のコンペ」は拾わない
YES_RE = re.compile(r"^(?:はい|うん|お願い|おねがい|お願いします|始めて|はじめて|いいよ|オッケー|ok|どうぞ)[。！!]?$", re.I)
CONFIRM_SEC = 60
SUGGEST_CONFIRM_SEC = 180  # 朝のまとめで聞いたとき：まとめを話し終えるまでの分も待つ
POLL_SEC = 300
MAX_POLL_ERRORS = 6  # 様子を見るのが続けて失敗したら、見守りをやめる（30分）
LOCK = threading.Lock()  # 会話と見守りが、同時に state.json を書かないように


def spoken_hours(text: str) -> str:
    """「1.20h」→「1.2時間」"""
    return re.sub(r"(\d+(?:\.\d+)?)h", lambda m: f"{float(m.group(1)):g}時間", text)


class KaggleVoice:
    def __init__(self, cfg: dict, notify: Callable[[str], None] | None = None, clock=time.monotonic,
                 sleep=time.sleep, start=None):
        self.cfg = cfg
        self.notify = notify          # 知らせを話す（Assistant が入れる）
        self.clock, self.sleep = clock, sleep
        self.start = start or (lambda fn: threading.Thread(target=fn, daemon=True).start())  # テストで差し替える
        self.pending_until = 0.0      # 「はい」を待っている期限
        self.watching = False

    @property
    def ready(self) -> bool:
        try:
            kagglerun.username(self.cfg)
            return self.cfg.get("kaggle", {}).get("voice", True)
        except kagglerun.KaggleError:
            return False

    def handle(self, text: str) -> str | None:
        """声の頼みに答える。Kaggle の話でなければ None（ほかの頼みごと・Claude へ）"""
        if not self.ready:
            return None
        t = text.strip()
        if self.pending_until:
            waiting, self.pending_until = self.clock() < self.pending_until, 0.0
            if waiting and YES_RE.match(t):
                return self._begin()
        for rx, fn in ((RUN_RE, self._ask), (STATUS_RE, self._status), (USE_RE, self._use),
                       (ROLLBACK_RE, self._rollback), (QUOTA_RE, self._quota), (COMPE_RE, self._compe)):
            if rx.search(t):
                try:
                    return fn()
                except kagglerun.KaggleError as e:
                    print(f"（Kaggle：{e}）")
                    return "Kaggle とうまくやり取りできませんでした。ターミナルに理由を出しました。"
        return None

    # --- 学習を始める（確かめてから） ---
    def _ask(self) -> str:
        state = kagglerun.load_state(self.cfg, JOB)
        if state.get("status") in ("queued", "running"):
            return f"{NAME}は、もう Kaggle で学習中です。終わったらお知らせします。"
        try:
            with LOCK:
                _, n = kagglerun.prepare_dataset(self.cfg, kagglerun.username(self.cfg))
        except kagglerun.KaggleError as e:
            if "件しか" in str(e):
                return "学習に使える記録が、まだ足りません。外に出してよい記録が20件以上要ります。"
            raise
        self.pending_until = self.clock() + CONFIRM_SEC
        return (f"会話の記録のうち、外に出してよい{n}件を Kaggle に上げて、{NAME}を学習します。"
                "お金や予定、体調の話は入りません。始めてよければ「はい」と言ってください。")

    def _begin(self) -> str:
        def work():
            try:
                with LOCK:
                    kagglerun.run_job(self.cfg, JOB, sleep=self.sleep)
            except Exception as e:  # noqa: BLE001
                print(f"（Kaggle：学習を始められませんでした：{e}）")
                self._tell(f"Kaggle で{NAME}の学習を始められませんでした。ターミナルに理由を出しました。")
                return
            self.resume()
        self.start(work)
        return "Kaggle に送って、学習を始めます。終わったらお知らせします。"

    # --- 見守り ---
    def resume(self) -> None:
        """動いている学習があれば、裏で見守る（起動したときと、学習を始めたあと）"""
        if self.watching or not self.ready:
            return
        if kagglerun.load_state(self.cfg, JOB).get("status") not in ("queued", "running"):
            return
        self.watching = True
        self.start(self._watch)

    def _watch(self) -> None:
        errors = 0
        try:
            while True:
                self.sleep(POLL_SEC)
                try:
                    with LOCK:
                        kagglerun.status(self.cfg, JOB)
                    errors = 0
                except Exception as e:  # noqa: BLE001  ネットが切れたなど：次の回にもう一度
                    errors += 1
                    print(f"（Kaggle：様子を見られませんでした：{e}）")
                    if errors >= MAX_POLL_ERRORS:
                        return
                    continue
                s = kagglerun.load_state(self.cfg, JOB).get("status")
                if s in ("queued", "running"):
                    continue
                self._finished(s)
                return
        finally:
            self.watching = False

    def _finished(self, status: str) -> None:
        if status != "complete":
            self._news(f"Kaggle での{NAME}の学習が、うまくいきませんでした。Kaggle のページでログを見てください。")
            return
        try:
            with LOCK:
                kagglerun.fetch(self.cfg, JOB)
        except Exception as e:  # noqa: BLE001
            print(f"（Kaggle：結果を取ってこられませんでした：{e}）")
            self._news(f"Kaggle での{NAME}の学習は終わりましたが、結果を取ってこられませんでした。")
            return
        f = kagglerun.load_state(self.cfg, JOB).get("fetched") or {}
        if f.get("passed") and self.cfg.get("kaggle", {}).get("auto_use", False):
            try:
                with LOCK:
                    kagglerun.use(self.cfg, JOB)
                self._news(f"{NAME}の学習が終わりました。試験の正解率は{round(f.get('accuracy', 0) * 100)}パーセントで合格したので、"
                           "新しいモデルに入れ替えました。戻すときは「前のモデルに戻して」と言ってください。")
                return
            except Exception as e:  # noqa: BLE001  入れ替えられなければ、いつもの知らせ（言われてから入れ替える）
                print(f"（Kaggle：自動で入れ替えられませんでした：{e}）")
        self._news(self._result_text())

    def _result_text(self) -> str:
        f = kagglerun.load_state(self.cfg, JOB).get("fetched") or {}
        acc = f"正解率は{round(f.get('accuracy', 0) * 100)}パーセント"
        if f.get("passed"):
            return f"{NAME}の学習が終わりました。試験の{acc}で、合格です。入れ替えるときは「新しいモデルにして」と言ってください。"
        return f"{NAME}の学習が終わりましたが、試験の{acc}で、足りませんでした。今のモデルのままにします。"

    def _news(self, text: str) -> None:
        """終わった知らせ。話す役（notify）がいれば話し、いなければ朝のまとめで話す"""
        with LOCK:
            state = kagglerun.load_state(self.cfg, JOB)
            state["news"] = {"text": text, "told": self.notify is not None}
            kagglerun.save_state(self.cfg, JOB, state)
        self._tell(text)

    def _tell(self, text: str) -> None:
        if self.notify is not None:
            try:
                self.notify(text)
            except Exception as e:  # noqa: BLE001
                print(f"（Kaggle の知らせを話せませんでした：{e}）")

    def news(self) -> str:
        """朝のまとめに足す1行（まだ話していない知らせがあれば。1回だけ）"""
        if not self.ready:
            return ""
        with LOCK:
            state = kagglerun.load_state(self.cfg, JOB)
            n = state.get("news") or {}
            if not n.get("text") or n.get("told"):
                return ""
            n["told"] = True
            kagglerun.save_state(self.cfg, JOB, state)
        return n["text"]

    # --- 新しいコンペ ---
    def compe_news(self, today: str) -> str:
        """朝のまとめに足す、新しいコンペの知らせ（1日1回。無ければ ""）。探せなくても、まとめは止めない"""
        if not self.ready:
            return ""
        try:
            return kagglenews.spoken(kagglenews.check(self.cfg, today))
        except Exception as e:  # noqa: BLE001
            print(f"（Kaggle：コンペを探せませんでした：{e}）")
            return ""

    def _compe(self) -> str:
        found: dict[str, dict] = {}
        for word in list(self.cfg.get("kaggle", {}).get("compe_words") or kagglenews.DEFAULT_WORDS)[:5]:
            for c in kagglenews.search(str(word))[:3]:
                found.setdefault(c["slug"], c)
        if not found:
            return "探している言葉では、いま Kaggle のコンペは見つかりませんでした。"
        top = list(found.values())[:3]
        names = "、".join(kagglenews.title_of(c["slug"]) for c in top)
        return f"新しい順に、{names}があります。画面の Kaggle で、名前で探してください。"

    # --- 自動で回す（段階3）：記録がたまったら、朝のまとめで聞く ---
    def suggestion(self, today: str) -> str:
        """学習し直すか聞く1文（聞かないときは ""）。聞いたら「はい」を待つ

        聞くのは：声で使う設定・学習中でない・今日まだ聞いていない・前の学習から every_days 日たった・
        外に出してよい記録が前の学習より min_new 件以上増えた、のすべてを満たすとき
        """
        k = self.cfg.get("kaggle", {})
        if not self.ready or not k.get("suggest", True):
            return ""
        with LOCK:
            state = kagglerun.load_state(self.cfg, JOB)
            if state.get("status") in ("queued", "running") or state.get("asked_on") == today:
                return ""
            if state.get("started") and kagglerun._minutes(state["started"]) < float(k.get("every_days", 7)) * 1440:
                return ""
            try:
                n = intent.make_dataset(self.cfg)[3]
            except Exception as e:  # noqa: BLE001  記録が読めなくても、朝のまとめは止めない
                print(f"（Kaggle：記録を数えられませんでした：{e}）")
                return ""
            new = n - int(state.get("rows", 0))
            if new < int(k.get("min_new", 30)) or n < 20:
                return ""
            state["asked_on"] = today
            kagglerun.save_state(self.cfg, JOB, state)
        self.pending_until = self.clock() + SUGGEST_CONFIRM_SEC
        first = "" if state.get("rows") else "まだ一度も学習していません。"
        return (f"{first}振り分けの記録が、外に出してよいものだけで{new}件増えました。"
                "Kaggle で学習し直すなら「はい」と言ってください。")

    # --- 様子・入れ替え・戻す・残り ---
    def _status(self) -> str:
        state = kagglerun.load_state(self.cfg, JOB)
        if not state.get("kernel"):
            return f"まだ Kaggle で{NAME}を学習していません。「振り分けのモデルを学習し直して」で始められます。"
        with LOCK:
            kagglerun.status(self.cfg, JOB)
            state = kagglerun.load_state(self.cfg, JOB)
        s, mins = state.get("status"), kagglerun._minutes(state.get("started", ""))
        if s == "queued":
            return f"Kaggle で順番を待っています。始めてから{mins}分です。"
        if s == "running":
            return f"Kaggle で学習中です。始めてから{mins}分です。"
        if s == "complete":
            if not state.get("fetched"):
                # 見守りが止まっていた（Ray を止めていた間に終わった）：ここで取ってくる
                try:
                    with LOCK:
                        kagglerun.fetch(self.cfg, JOB)
                except Exception as e:  # noqa: BLE001
                    print(f"（Kaggle：結果を取ってこられませんでした：{e}）")
                    return "学習は終わっていますが、結果を取ってこられませんでした。"
            return self._result_text()
        return f"Kaggle での学習は、うまくいきませんでした（{s}）。"

    def _use(self) -> str:
        f = kagglerun.load_state(self.cfg, JOB).get("fetched") or {}
        if not f.get("passed"):
            return "入れ替えられる新しいモデルがありません。試験に通ったモデルだけ入れ替えます。"
        with LOCK:
            kagglerun.use(self.cfg, JOB)
        return f"新しい{NAME}に入れ替えました。戻すときは「前のモデルに戻して」と言ってください。"

    def _rollback(self) -> str:
        try:
            with LOCK:
                kagglerun.rollback(self.cfg, JOB)
        except kagglerun.KaggleError:
            return "戻せる前のモデルがありません。"
        return f"{NAME}を、1つ前に戻しました。"

    def _quota(self) -> str:
        q = kagglerun.quota_info()
        if not q:
            return "Kaggle の GPU の残りが分かりませんでした。"
        return f"Kaggle の GPU は、今週{spoken_hours(q['used'])}使って、残りは{spoken_hours(q['remaining'])}です。"
