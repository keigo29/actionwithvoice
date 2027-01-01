"""起動：python -m ray（desk フォルダで）

  python -m ray            # 常駐（キーを押している間に話す／ウェイクワード）
  python -m ray --text 今日のデイリー読んで   # マイクなしで1回だけ試す
  python -m ray --check    # 準備ができているか確かめる
"""

from __future__ import annotations

import argparse
import atexit
import errno
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import cmdlog
from . import config as config_mod
from .app import Assistant
from .brain import Brain
from .local import HybridBrain
from .sfx import Sfx
from .speech import Speaker
from .talklog import TalkLog
from .ui import StateHub, serve


def make_brain(cfg: dict):
    """ローカル LLM か Gemini を使う設定なら、ローカル → Gemini 無料枠 → Claude の振り分けをつける"""
    claude = Brain(cfg)
    if not (cfg["local"]["enabled"] or cfg["gemini"]["enabled"] or cfg["free"]["enabled"]):
        return claude
    from .local import GeminiBrain
    from .freetier import FreeTierBrain
    brain = HybridBrain(cfg, claude, gemini=GeminiBrain(cfg, store=GEMINI_COUNT_FILE),
                        free=FreeTierBrain(cfg, store=FREE_COUNT_FILE))
    brain.warm()  # 裏で読み込んでおく（読み終わるまでは Claude が答える）
    atexit.register(brain.close)  # Ray を止めたら、メモリから外す
    return brain


def check(cfg: dict) -> bool:
    ok = True

    def line(good: bool, label: str, hint: str = "") -> None:
        nonlocal ok
        ok &= good
        print(f"{'✅' if good else '❌'} {label}" + (f" … {hint}" if hint and not good else ""))

    line(bool(shutil.which(cfg["claude"]["bin"])), "Claude Code（claude）", "npm i -g @anthropic-ai/claude-code して claude でログイン")
    if cfg["codex"]["enabled"]:
        line(bool(shutil.which(cfg["codex"]["bin"])), "Codex（codex）", "brew install --cask codex して codex login")
        if cfg["codex"].get("cmd", True):
            line((Path(cfg["cmd_dir"]) / "AGENTS.md").exists(), "Cmd の AGENTS.md（Codex が Cmd の決まりを読む）",
                 "Cmd を git pull する")
            print("ℹ️  Codex が Cmd で作業します。ChatGPT の設定の「すべての人のためにモデルを改善する」をオフにしてください")
    if os.environ.get("ANTHROPIC_API_KEY"):
        print("⚠️  ANTHROPIC_API_KEY が設定されています。Rayは子プロセスに渡さないので Pro の枠で動きます")
    if cfg["local"]["enabled"]:
        try:
            with urllib.request.urlopen(cfg["local"]["url"].rstrip("/") + "/api/tags", timeout=2) as r:
                names = [m["name"] for m in json.loads(r.read()).get("models", [])]
            m = cfg["local"]["model"]
            line(m in names or f"{m}:latest" in names, f"ローカル LLM（Ollama・{m}）", f"ollama pull {m}")
        except OSError:
            line(False, "ローカル LLM（Ollama）", "brew install ollama して ollama serve（使わないなら [local] enabled = false）")
    if cfg["gemini"]["enabled"]:
        from .local import GeminiBrain

        if GeminiBrain(cfg).key:
            print(f"✅ Gemini 無料枠（{cfg['gemini']['model']}）")
        else:
            print("⚠️  Gemini の鍵がありません（Gemini の段は飛ばして Claude が答えます）"
                  " … AI Studio で課金なしのプロジェクトの鍵を作り、環境変数 GEMINI_API_KEY に入れる")
    if cfg["free"]["enabled"]:
        from .freetier import FreeTierBrain

        fb = FreeTierBrain(cfg)
        for t in fb.tiers():
            if fb.key(t) and t.get("model"):
                print(f"✅ 無料枠 {t['name']}（{t['model']}）")
            else:
                need = "モデル名（[[free.tiers]] の model）" if fb.key(t) else f"鍵（環境変数 {t.get('key_env') or 'api_key'}）"
                print(f"⚠️  無料枠 {t['name']} は飛ばします … {need}が無い")
    if cfg["search"]["enabled"]:
        from .search import SearchBrain

        if SearchBrain(cfg, None).key:
            print(f"✅ 検索 API（{cfg['search']['provider']}）")
        else:
            print("⚠️  検索 API の鍵がありません（調べものは Gemini の検索 → Claude で答えます）"
                  " … Tavily で鍵を作り、環境変数 TAVILY_API_KEY に入れる")
    line(bool(shutil.which("say")), "読み上げ（say）", "macOS で動かしてください")
    cmd = Path(cfg["cmd_dir"])
    line((cmd / ".git").exists(), f"Cmd のクローン（{cmd}）", "config.toml の cmd_dir を直す")
    try:
        from .stt import pick_engine

        line(True, f"音声入力（{pick_engine(cfg)}）")
    except RuntimeError as e:
        line(False, "音声入力", str(e))
    for mod, label in (("sounddevice", "マイク（sounddevice）"), ("pynput", "キー入力（pynput）")):
        line(importlib.util.find_spec(mod) is not None, label, "pip install -r requirements.txt")
    if cfg["wake"]["enabled"]:
        line(importlib.util.find_spec("openwakeword") is not None, "ウェイクワード（openwakeword）", "pip install openwakeword")
        from .wake import is_builtin
        m = cfg["wake"]["model"]
        line(bool(m) and (is_builtin(m) or Path(m).exists()), f"ウェイクワードのモデル（{m or 'なし'}）",
             "wake.model に hey_jarvis などの内蔵の呼び名か、学習した .onnx を指定")
    return ok


def key_matcher(name: str):
    from pynput import keyboard

    target = getattr(keyboard.Key, name, None) or keyboard.KeyCode.from_char(name)
    return lambda key: key == target


class PushToTalk:
    """キーを押している間の録音。キーの知らせを受ける側では何もせず、別の糸で順に片づける

    キーの知らせ（pynput）の中でマイクを開いたり音を鳴らしたりすると、メモリが足りないとき
    （ローカル LLM を読み込んだ直後など）に時間がかかり、macOS がキーの監視を止めてしまう。
    そうなると「離した」が届かず、「聞いています」のまま動かなくなる。
    念のため、離したのが届かなくても max_hold 秒で区切って聞き取りに回す。
    """

    def __init__(self, assistant, recorder, max_hold: float = 30.0, stuck_file=None, stuck_sec: float = 10.0):
        import queue

        self.stuck_file = stuck_file  # 1つの手順が stuck_sec 秒を超えたら、全部の糸の居場所をここに書く
        self.stuck_sec = stuck_sec
        self.assistant = assistant
        self.recorder = recorder
        self.max_hold = max_hold
        self.q: queue.Queue = queue.Queue()
        self.pressed = False      # キーの側（押した・離したの重なりを捨てる）
        self.recording = False    # 片づける側
        self.mode = "ask"         # 録っているもの：ask（Ray に頼む）／ dictate（声で書く）
        self.dictate = None       # dictate.Dictator。使わなければ None
        self.held = False         # 声で書くキーを押している間（キーの側）
        self.max_dictate = 120.0
        # 声で書くキーは、これより長く押して初めて合図を出す（録音は押した瞬間から）。右 ⌘ を「かな」の切り替えにも使っていると、
        # ちょんと押すたびに音が鳴り、Ray の話も止まっていた（Karabiner。2026-12-27）
        self.cue_sec = 0.35
        self.begun = False        # 声で書く合図を出したか
        self.free = False         # 2回押して、手を離したまま話している
        self.max_free = 1200.0
        self.since = 0.0          # 録り始めた時刻
        self.warned = False
        self.tap = {"press": (0.0, 0.0), "write": (0.0, 0.0)}  # キーごとの（押した時刻, 前に短く押して離した時刻）
        self.on_twice = None      # 話すキーを2回押した：操作モードの入り切り
        threading.Thread(target=self._loop, daemon=True).start()

    def press(self) -> None:
        if not self.pressed:
            self.pressed = True
            self.tap["press"] = (time.monotonic(), self.tap["press"][1])
            self.q.put("press")

    def release(self) -> None:
        if self.pressed:
            self.pressed = False
            twice = self._twice("press")
            self.q.put("release")
            if twice and self.on_twice:
                self.q.put("twice")

    def _twice(self, key: str) -> bool:
        """短く2回続けて押したか（1回目を離してから、2回目を離すまで 0.6 秒以内）"""
        now = time.monotonic()
        down, before = self.tap[key]
        short = now - down < 0.3
        hit = short and now - before < 0.6
        self.tap[key] = (down, now if short and not hit else 0.0)
        return hit

    # 声で書く（[dictate] key を押している間）。録音は「頼む」と同じ糸・同じマイクで順に片づける
    def write_press(self) -> None:
        if self.dictate and not self.held:
            self.held = True
            self.tap["write"] = (time.monotonic(), self.tap["write"][1])
            if self.free:  # 両手をあけて話していた：もう一度押すと終わり
                self.free = False
                self.q.put("write_end")
            else:
                self.q.put("write")

    def write_release(self) -> None:
        if self.held:
            self.held = False
            if self._twice("write"):  # 2回押し：離しても録り続ける
                self.free = True
                self.q.put("write_free")
            else:
                self.q.put("write_end")

    def other_key(self) -> None:
        """押している間に、ほかのキーが来た（⌘C など）：書き取りではないので捨てる"""
        if self.held:
            self.held = False
            self.q.put("write_cancel")

    def escape(self) -> None:
        """Esc：声で書いているのを捨てる"""
        if self.free or self.held or (self.recording and self.mode == "dictate"):
            self.free = self.held = False
            self.q.put("write_cancel")

    def write_switch(self, d: dict) -> dict:
        """上のまん中の窓の「声で書く」：{"on": true} で始め、false で終えて入れる。{"cancel": true} で捨てる"""
        if hasattr(self.dictate, "switch"):
            res = self.dictate.switch(d)
            if res is not None:
                return res
        on = d.get("on") is True
        if d.get("ask") is True:  # 窓の「話す」：Ray に頼む（話すキーと同じ）
            self.press() if on else self.release()
            return {"ok": True, "on": on}
        self.q.put("write_now" if on else "write_cancel" if d.get("cancel") is True else "write_end")
        return {"ok": True, "on": on}

    def _left(self) -> float:
        """区切るまでの秒数。両手をあけて話しているときは、終わる1分前にいちど起きて知らせる"""
        if self.mode != "dictate":
            return self.max_hold
        if not self.begun:
            return max(0.01, self.since + self.cue_sec - time.monotonic())
        if not self.free:
            return self.max_dictate
        left = self.since + self.max_free - time.monotonic()
        return max(0.01, left if self.warned else left - 60)

    def _drop(self) -> None:
        self.recording = self.free = False
        self.recorder.stop()
        if self.begun:
            self.dictate.cancel()

    def _begin(self) -> None:
        """声で書く合図（音と窓）を出す"""
        self.begun = True
        if self.assistant.hub.state.get("state") == "speaking":  # Ray の声を書き取らない
            self.assistant.interrupt(sound=False)
            self.assistant.hub.set(state="idle", text="")
            self.recorder.stop()
            self.recorder.start()
        getattr(self.recorder, "ready", lambda: True)()  # 音が届き始めてから、合図を鳴らす（出だしが切れないように）
        print("（声で書く：始め）")
        self.dictate.begin()

    def _loop(self) -> None:
        import queue

        while True:
            hold = self._left()
            try:
                ev = self.q.get(timeout=hold if self.recording else None)
            except queue.Empty:
                if self.mode == "dictate" and not self.begun:
                    ev = "write_cue"
                elif self.mode == "dictate" and self.free and not self.warned:
                    self.warned = True
                    self.dictate.show("listening", "あと1分で区切って、そこまでを入れます")
                    continue
                else:
                    print(f"キーを離したのが届かないので、{hold:.0f}秒で区切りました")
                    if self.mode == "dictate":
                        self.held, self.free, ev = False, False, "write_end"
                    else:
                        self.pressed, ev = False, "release"
            if self.stuck_file is not None:
                import faulthandler

                faulthandler.dump_traceback_later(self.stuck_sec, file=self.stuck_file)
            try:
                writing = self.recording and self.mode == "dictate"
                if ev in ("press", "release"):
                    print(f"（キー：{'押した' if ev == 'press' else '離した'}）")
                if ev == "press" and writing:  # 声で書いている途中で、Ray に頼むキー：頼むほうを優先
                    self._drop()
                if ev == "press" and not self.recording:
                    self.assistant.interrupt()
                    self.recorder.start()
                    self.recording, self.mode = True, "ask"
                elif ev == "release" and self.recording and self.mode == "ask":
                    self.recording = False
                    self.assistant.submit_audio(self.recorder.stop())
                elif ev in ("write", "write_now") and not self.recording and self.dictate:
                    self.recorder.start()
                    self.recording, self.mode, self.since, self.warned = True, "dictate", time.monotonic(), False
                    self.begun = False
                    if ev == "write_now" or self.cue_sec <= 0:
                        self._begin()
                elif ev == "write_cue" and writing:
                    self._begin()
                elif ev == "write_free" and writing:
                    if not self.begun:
                        self._begin()
                    self.dictate.show("listening", "手を離して話せます。もう一度押すと入ります")
                elif ev == "twice":
                    self.on_twice()
                elif ev == "write_end" and writing:
                    self.recording = False
                    frames = self.recorder.stop()
                    if self.begun:  # 合図を出す前に離した（かなの切り替えなど）なら、何もしない
                        self.dictate.finish(frames)
                elif ev == "write_cancel" and writing:
                    self._drop()
            except Exception as e:  # マイクのエラーで、キーの受け付けまで止めない
                print(f"録音のエラー：{e}")
                self.recording = False
                if ev.startswith("write") and self.dictate:
                    self.dictate.cancel()
                    self.dictate.show("error", "マイクを使えませんでした")
                else:
                    self.assistant.hub.set(state="idle", text="")
            finally:
                if self.stuck_file is not None:
                    faulthandler.cancel_dump_traceback_later()


class _Tee:
    """ターミナルに出す内容を、時刻つきでファイルにも残す"""

    def __init__(self, stream, file, talk=None):
        self.stream, self.file, self.fresh, self.talk = stream, file, True, talk

    def write(self, s: str) -> int:
        self.stream.write(s)
        out = []
        for part in s.splitlines(keepends=True):
            if self.fresh:
                out.append(time.strftime("%H:%M:%S "))
            out.append(part)
            self.fresh = part.endswith("\n")
        self.file.write("".join(out))
        self.file.flush()
        if self.talk:
            self.talk.write(s)  # 画面の会話ログ
        return len(s)

    def flush(self) -> None:
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


LOG_FILE = Path(__file__).resolve().parent.parent / "ray.log"
GEMINI_COUNT_FILE = Path(__file__).resolve().parent.parent / "gemini-count.json"
FREE_COUNT_FILE = Path(__file__).resolve().parent.parent / "free-count.json"  # 無料枠の多段の、段ごとの回数


def start_log(path: Path = LOG_FILE, talk=None):
    """ray.log に残す。止まったときは kill -USR1 <pid> で、全部の糸の居場所も書き出せる"""
    import faulthandler

    if talk:
        talk.load(path)
    f = open(path, "a", encoding="utf-8", buffering=1)
    f.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} 起動（pid {os.getpid()}） =====\n")
    sys.stdout = _Tee(sys.stdout, f, talk)
    sys.stderr = _Tee(sys.stderr, f)
    faulthandler.register(signal.SIGUSR1, file=f, all_threads=True)
    return f


def log_states(hub) -> None:
    """画面の状態が変わるたびに記録する"""
    plain = hub.set

    def set(**kw):
        before = hub.state.get("state")
        plain(**kw)
        if "state" in kw and kw["state"] != before:
            print(f"［状態］{kw['state']} {kw.get('text', '')}".rstrip())
    hub.set = set


RESTARTED = "RAY_RESTARTED"  # 再起動で立ち上がった印（画面のタブを増やさない）


def restart(execv=os.execv) -> None:
    """今のプロセスを、同じ引数の Ray に置き換える（同じ窓のまま。直したコードが反映される）"""
    print("再起動します")
    sys.stdout.flush()
    os.environ[RESTARTED] = "1"
    os.chdir(Path(__file__).resolve().parent.parent)
    execv(sys.executable, [sys.executable, "-m", "ray", *sys.argv[1:]])


LEAVE_SEC = 8  # 片づけを待つ長さ。マイクなどで固まっていても、ここで切り上げる


def leave(steps, then, timeout: float = LEAVE_SEC) -> None:
    """片づけ（steps）をしてから then（起動し直す・終わる）。片づけが終わらなくても timeout 秒で進む"""
    def work():
        for step in steps:
            try:
                step()
            except Exception as e:  # 1つの失敗で、残りの片づけを止めない
                print(f"片づけの途中で失敗しました：{e}")

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        print(f"片づけが{timeout:.0f}秒で終わらないので、そのまま進みます")
    then()


def quit_now(exit_=os._exit) -> None:
    """Ray を終える。固まった糸があっても待たない（sys.exit だと、終わらないことがある）"""
    print("画面のボタンで停止しました")
    sys.stdout.flush()
    exit_(0)


def join_sound(speaker, sfx) -> None:
    """声と効果音を重ねない：声の間は鳴らさず、音が終わるまで声を待たせる"""
    sfx.talking = lambda: bool(getattr(speaker, "voicing", False))
    speaker.hold = sfx.left


def screen_controls(speaker, brain, spawn=None, sfx=None) -> dict:
    """画面の「再起動」「停止」。画面へ返事を返してから動く。2回押されても1回だけ"""
    once = threading.Lock()
    steps = [speaker.stop, brain.cancel, lambda: cmdlog.SYNC.flush(force=True)]
    if hasattr(brain, "close"):
        steps.append(brain.close)

    def later(then):
        if once.acquire(blocking=False):
            (spawn or (lambda f: threading.Timer(0.3, f).start()))(lambda: leave(steps, then))

    def end() -> None:
        if sfx:
            sfx.play("quit")  # afplay は別のプロセスなので、Ray が終わっても最後まで鳴る
        quit_now()

    return {"restart": lambda: later(restart), "quit": lambda: later(end)}


def run(cfg: dict, use_ui: bool) -> None:
    from .audio import Recorder, TapRecorder
    from pynput import keyboard

    # kill で止められたときも、終わりの片づけ（ローカル LLM を外す）をする
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    talk = TalkLog()
    log = start_log(talk=talk)
    hub = StateHub()
    hub.set(theme=cfg["ui"].get("theme", "blueprint"))  # 画面の見た目（URL の ?theme= があれば、そちらが優先）
    log_states(hub)
    # 鳴らし始めに、声の大きさの並びを画面へ送る（円の内側の光を発音に合わせて光らせる）
    voice_no = iter(range(1, 10**9))
    speaker = Speaker(cfg, on_voice=lambda env, step: hub.set(voice={"id": next(voice_no), "step": step, "env": env}))
    sfx = Sfx(cfg)
    join_sound(speaker, sfx)
    brain = make_brain(cfg)
    assistant = Assistant(cfg, brain, speaker, hub, sfx=sfx)
    assistant.restart = restart
    chores = assistant.actions.chores  # 「再起動して」「プルして」など：机の Ray として、話し終えてから片づけて起動し直す
    chores.me, chores.wait = "desk", lambda: speaker.wait(timeout=10)
    chores.restart_self = screen_controls(speaker, brain)["restart"]
    assistant.actions.kaggle.resume()  # Kaggle で学習中なら、終わるまで見守る
    restarted = os.environ.pop(RESTARTED, None)
    if cfg.get("follow_sec", 10) > 0:
        from .audio import listen_once
        assistant.follow = lambda stop: listen_once(wait_sec=cfg["follow_sec"], should_stop=stop)
    lc = cfg.get("listen", {})
    if lc.get("enabled", True):  # 聞き取りモード（「ずっと聞いて」）：1回分の声を待って録る
        from .audio import listen_once
        assistant.listen_fn = lambda wait, stop: listen_once(wait_sec=wait, silence_sec=lc.get("silence_sec", 1.0),
                                                              max_sec=lc.get("max_sec", 30), should_stop=stop,
                                                              threshold=lc.get("threshold", 500))
    from . import stt
    threading.Thread(target=stt.warm, args=(cfg,), daemon=True).start()  # 聞き取りのモデルを先に読み込む
    from . import heartbeat
    heartbeat.start(cfg, "desk")  # 見守り：止まったらスマホに知らせてもらう（[watch] url が空なら何もしない）
    show = use_ui and cfg["ui"]["enabled"]
    if show:
        from .usage import UsageWatcher
        if cfg["ui"].get("usage", True):
            UsageWatcher(hub, gemini=getattr(brain, "gemini", None), search=getattr(brain, "search", None),
                         codex=cfg["codex"], free=getattr(brain, "free", None), cfg=cfg).start()
    if show or notify:
        local = None
        vision = None
        if show:  # 画面の入力欄から、書いて頼めるようにする
            from .server import TypedRay
            typed = TypedRay(assistant)
            from .chats import open_chats, ray_home
            typed.chats = open_chats(cfg)  # RayChat のチャット（Cmd の Data/ray/chats。iPhone 用の Ray と同じ場所）
            from .push import Push
            from .views import Views
            typed.push = Push(ray_home(cfg))  # RayChat の知らせ（鍵があるので Cmd には入れない）
            assistant.push = typed.push  # 予定の知らせも、同じ通知で送る（画面を見ている端末は、重ねて鳴らさない）
            from .tasks import Tasks
            typed.tasks = Tasks(ray_home(cfg) / "tasks")  # 頼みごとの記録
            local = {"ask": typed.ask, "stop": typed.stop, "log": talk.since, "brains": getattr(brain, "choices", None), "chats": typed.chats,
                     "tasks": typed.tasks, "views": Views(cfg), "push": typed.push,
                     **screen_controls(speaker, brain, sfx=sfx)}
            if cfg["live"].get("enabled", True):  # 「カメラで見て」：画面が Gemini Live につなぐ
                from .live import LiveDesk
                from .live import engine_of, speaker_of
                voice = None
                if speaker_of(cfg) == "voicevox" or engine_of(cfg) == "ray":  # 返事を、ふだんの Ray の声（VOICEVOX）で読む
                    from .server import VoiceMaker
                    voice = VoiceMaker(cfg)
                if cfg["live"].get("vision", True):  # 物と手を見つける枠（MediaPipe を1回だけ取ってくる）
                    from .vision import Vision
                    vision = Vision(model=cfg["live"].get("vision_model", "lite2"))
                    vision.start()
                assistant.live = LiveDesk(cfg, hub, speaker, voice=voice, vision=vision, transcribe=assistant.transcribe)
                assistant.live.gemini = getattr(brain, "gemini", None)  # 枠の取り直しも、Gemini の無料枠に数える
                local["live"] = assistant.live.handle
                local["live_say"] = assistant.live.say
                local["live_hear"] = assistant.live.hear  # 自作のカメラモード（[live] engine = "ray"）の聞き取り
            if vision is None and cfg["gesture"].get("enabled", True):  # 手で操作するモードだけ使うとき
                from .vision import Vision
                vision = Vision(model=cfg["live"].get("vision_model", "lite2"))
                vision.start()
            if vision is None and cfg["face"].get("enabled", True):  # 顔チェックだけ使うとき
                from .vision import Vision
                vision = Vision(model=cfg["live"].get("vision_model", "lite2"))
                vision.start()
            if vision is not None and cfg["face"].get("enabled", True):
                vision.start_face()
            assistant.vision = vision
            local["face"] = assistant.finish_face
            local["present"], local["retry"] = assistant.pick_panel, assistant.retry_panel
            if vision is not None and cfg["face"].get("enabled", True) and cfg["face"].get("auto", False):
                assistant.face_watch()  # 言わなくても、画面の前に顔が映れば測る
            local["gesture"] = lambda on: assistant.set_gesture(on, quiet=True)
        try:
            serve(hub, cfg["ui"]["port"], local=local, vision=vision if show else None, chat=cfg["ui"].get("chat_dir") if show else None)
        except OSError as e:
            if e.errno != errno.EADDRINUSE:
                raise
            # 2026-12-08：もう動いている Ray があるのに、もう1つ起動しようとして長いエラーが出た
            print(f"Ray はもう動いています（{cfg['ui']['port']} 番を使っています）。動いている Ray をそのまま使うか、"
                  "止めてから起動してください。")
            sys.exit(1)
    if show:
        url = f"http://localhost:{cfg['ui']['port']}/"
        print(f"状態の画面：{url}")
        if cfg["ui"]["open_browser"] and not restarted:
            open_page(url, cfg["ui"].get("browser", ""))

    if cfg["routine"]["enabled"]:
        from .routine import Routine
        if getattr(assistant, "push", None) is None:  # 予定の知らせを、iPhone の通知にも出す
            try:
                from .push import Push
                from .chats import ray_home
                assistant.push = Push(ray_home(cfg))
            except Exception as e:  # noqa: BLE001
                print(f"通知の準備ができませんでした：{e}")
        assistant.routine = Routine(cfg, assistant)
        assistant.routine.start()
        if show:
            local["timer"] = assistant.timer_command  # 大きいタイマーのボタン
        print("朝のまとめ・予定の前の知らせ・夜のふりかえりで、Ray から声をかけます（「今日は静かに」で止まる）")

    # ウェイクワードを使うときは、キーを押している間の録音もウェイクワードのマイクから取る（マイクを2つ開かない）
    recorder = TapRecorder(fallback=Recorder()) if cfg["wake"]["enabled"] else Recorder()
    if cfg["wake"]["enabled"]:
        from .wake import WakeListener

        wl = WakeListener(cfg, on_wake=lambda: assistant.interrupt(sound=False), on_audio=assistant.submit_audio,
                          is_busy=assistant.wake_off, tap=recorder,
                          on_cue=assistant.wake_cue, on_cancel=assistant.wake_cancel, on_hint=assistant.wake_hint)
        threading.Thread(target=wl.run, daemon=True).start()
        print("ウェイクワードで呼べます")

    hotkeys = []  # 話すキーのほかに見るキーの組み合わせ（pynput の HotKey）。下の1つの Listener で見る
    if show and cfg["screen"].get("enabled", False):
        sl = start_screenlog(cfg, hub, assistant, hotkeys=hotkeys)
        if sl is not None:
            local["screen"] = lambda d: screen_switch(sl, d)  # RayIsland・画面からの入り切り
    if show and cfg["ui"].get("island", True):
        start_island(cfg)

    ptt = PushToTalk(assistant, recorder, stuck_file=log)
    is_hotkey = key_matcher(cfg["hotkey"])
    is_write = lambda key: False  # noqa: E731
    dc = cfg.get("dictate", {})
    if dc.get("enabled", True):  # 声で書く（どのアプリでも）
        from .dictate import Dictator
        assistant.dictator = ptt.dictate = Dictator(cfg, hub, free=getattr(brain, "free", None), sfx=sfx)
        ptt.max_dictate = float(dc.get("max_sec", 120))
        if show:
            local["dictate"] = ptt.write_switch
        ptt.max_free = float(dc.get("free_max_sec", 1200))
        if dc.get("key") and dc["key"] != cfg["hotkey"]:  # 空なら、キーでは始めない（上のまん中の窓の「声で書く」だけ）
            is_write = key_matcher(dc["key"])
            print(f"「{dc['key']}」キーを押している間に話すと、いま使っているアプリに書き込みます（2回押すと、手を離して話せます）")
    drv = None
    if show and cfg["screen"].get("enabled", False) and cfg.get("drive", {}).get("enabled", True):  # 声で Mac をその場で動かす
        from .audio import listen_once
        from .drive import Driver
        drv = assistant.driver = Driver(
            cfg, hub, transcribe=stt.transcribe, sfx=sfx,
            listen=lambda wait, stop, part: listen_once(wait_sec=wait, silence_sec=0.9, max_sec=lc.get("max_sec", 30), should_stop=stop,
                                                        threshold=lc.get("threshold", 500), on_part=part))
        drv.busy_mic = lambda: ptt.recording or assistant.busy.is_set() or bool(assistant.live and assistant.live.active)
        ptt.on_twice = lambda: drv.set_on(not drv.on)
        local["drive"] = drv.switch
        threading.Thread(target=drv.app_names, daemon=True).start()
        stop_talk = local["stop"]
        local["stop"] = lambda: (drv.stop(), stop_talk())[-1]
        print(f"「{cfg['hotkey']}」キーを2回押すと、操作モードです（声で、前のアプリを動かします。Esc を2回押すと止まります）")

    listener = None
    last_esc = [0.0]

    def on_escape() -> None:
        ptt.escape()
        if drv is None or time.monotonic() < drv.acting:  # 操作モードが自分で押した Esc
            return
        now = time.monotonic()
        if now - last_esc[0] < 1.0:
            threading.Thread(target=drv.stop, daemon=True).start()
        last_esc[0] = now

    def feed(key, down: bool) -> None:
        if not hotkeys or listener is None:
            return
        k = listener.canonical(key)
        for hk in hotkeys:
            try:
                hk.press(k) if down else hk.release(k)
            except Exception as e:  # noqa: BLE001 組み合わせのキーで、話すキーを止めない
                print(f"キーの組み合わせを見られませんでした：{e}")

    def on_press(key):
        if is_write(key):
            ptt.write_press()
        else:
            ptt.other_key()
        if key == keyboard.Key.esc:
            on_escape()
        if is_hotkey(key):
            ptt.press()
        feed(key, True)

    def on_release(key):
        if is_write(key):
            ptt.write_release()
        if is_hotkey(key):
            ptt.release()
        feed(key, False)

    print(f"「{cfg['hotkey']}」キーを押している間に話してください（終わるときは Ctrl+C）")
    sfx.play("boot", wait=3)  # 起動の音（作り終わるのを少しだけ待つ）。名乗りはしない
    with keyboard.Listener(on_press=on_press, on_release=on_release) as listener:
        try:
            listener.join()
        except KeyboardInterrupt:
            speaker.stop()
            sfx.play("quit")
            print("おしまい")


def start_screenlog(cfg: dict, hub, assistant, keyboard_mod=None, hotkeys: list | None = None):
    """共同操作モード：画面のログを始め、止める・再開するキーを付ける（机の Ray だけ）
    キーは hotkeys に足し、話すキーと同じ Listener で見る。GlobalHotKeys で2つ目の Listener を立てると、
    2つのスレッドが同時にキーボードの入力方式を問い合わせ、macOS に Python ごと落とされる（SIGABRT・2026-12-15）"""
    from . import screenlog
    try:
        sl = screenlog.ScreenLog(cfg, hub)
        sl.start()
    except Exception as e:  # noqa: BLE001 記録が始められなくても、Ray はふつうに動く
        print(f"共同操作モードを始められませんでした：{e}")
        return None
    screenlog.CURRENT = sl
    import atexit
    atexit.register(sl.stop)
    key = cfg["screen"].get("hotkey", "")
    if key:
        try:
            if keyboard_mod is None:
                from pynput import keyboard as keyboard_mod

            def flip():
                paused = sl.toggle()
                print("画面の記録を止めました" if paused else "画面の記録を再開しました")
                assistant.sfx.play("ack")
            # キーの知らせの中では何もしない（音を鳴らすと、キーの監視が止まることがある。PushToTalk を参照）
            hk = keyboard_mod.HotKey(keyboard_mod.HotKey.parse(key),
                                     lambda: threading.Thread(target=flip, daemon=True, name="screen-key").start())
            if hotkeys is not None:
                hotkeys.append(hk)
        except Exception as e:  # noqa: BLE001
            print(f"画面の記録を止めるキー（{key}）を付けられませんでした：{e}")
    print(f"共同操作モード：画面を文字で記録します（{key} か「画面の記録を止めて」で止まる）")
    return sl


def screen_switch(sl, d: dict) -> dict:
    """{"on": true} で記録を再開、false で止める。on が無ければ切り替える"""
    if "on" in d:
        sl.set_paused(not bool(d["on"]))
    else:
        sl.toggle()
    return {"ok": True, "on": not sl.paused}


def start_island(cfg: dict, run=subprocess.run) -> bool:
    """RayIsland（上のまん中に出る小さな窓。ほかのアプリの上・カーソルのある画面に出る）。desk/island/build.sh で作る"""
    app = Path(cfg["ui"].get("island_app", "~/.ray/RayIsland.app")).expanduser()
    if not (app / "Contents" / "MacOS" / "RayIsland").exists():
        return False
    # すでに動いていれば open は何もしない（Ray を起動し直しても2つにならない）。作り直したあとなら、古い窓を閉じてから開く
    from .screenlog import close_stale
    close_stale(app / "Contents" / "MacOS" / "RayIsland", run)
    run(["open", "-g", str(app), "--args", "--port", str(cfg["ui"]["port"])], capture_output=True, timeout=10)
    print("画面の上のまん中にカーソルを置くと、Ray の小さな窓が出ます（RayIsland）")
    return True


def open_page(url: str, app: str = "", run=subprocess.run) -> None:
    """状態の画面を開く。app（"Safari" など）があれば Mac でそのアプリで開く。だめなら、ふだんのブラウザ"""
    if app and sys.platform == "darwin":
        try:
            if run(["open", "-a", app, url], capture_output=True, timeout=10).returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        print(f"{app} で開けなかったので、ふだんのブラウザで開きます")
    webbrowser.open(url)


ITERM_APP = Path("/Applications/iTerm.app")


def iterm_command(argv: list[str], cwd: Path | None = None, restarted: bool = False) -> str:
    """iTerm で打つ、Ray を起動するコマンド（今と同じ Python・同じ引数）
    restarted：再起動から来た印を引き継ぐ（画面のタブを増やさない）"""
    import shlex
    here = cwd or Path(__file__).resolve().parent.parent  # desk/
    mark = f"{RESTARTED}=1 " if restarted else ""
    return f"cd {shlex.quote(str(here))} && {mark}{shlex.quote(sys.executable)} -m ray" + "".join(" " + shlex.quote(x) for x in argv)


def hand_to_iterm(argv: list[str], env=os.environ, run=subprocess.run, app: Path = ITERM_APP) -> bool:
    """iTerm の外（ほかのアプリ・裏）で起動されたら、iTerm の新しい窓で起動し直す。渡せたら True（この Ray は終わる）
    キーの入力を見る許可（入力監視）は iTerm にだけ出してあるので、ほかから起動すると Option キーが効かない（2026-12-08）
    止めたいときは RAY_STAY=1"""
    if sys.platform != "darwin" or env.get("TERM_PROGRAM") == "iTerm.app" or env.get("RAY_STAY") == "1":
        return False
    if env.get("SSH_CONNECTION") or not app.exists():
        return False
    cmd = iterm_command(argv, restarted=env.get(RESTARTED) == "1").replace("\\", "\\\\").replace('"', '\\"')
    script = ('tell application "iTerm"\nactivate\nset w to (create window with default profile)\n'
              f'tell current session of w to write text "{cmd}"\nend tell')
    try:
        r = run(["osascript", "-e", script], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"iTerm で開けませんでした（このまま動きますが、キーは効かないかもしれません）：{e}")
        return False
    if r.returncode != 0:
        print(f"iTerm で開けませんでした（このまま動きますが、キーは効かないかもしれません）：{(r.stderr or '').strip()[:200]}")
        return False
    print("iTerm の外で起動されたので、iTerm の新しい窓で起動し直します（キーの許可は iTerm にあるため）")
    return True


def wake_cli(cfg: dict, a) -> int:
    """--wake-report・--wake-apply・--wake-reset（空耳から学び直す：段階1）"""
    from . import wakelog
    original = float(cfg["wake"]["threshold"])  # config.toml の値
    if a.wake_reset:
        wakelog.reset(cfg, original)
        print(f"しきい値を config.toml の値（{original:g}）に戻しました。Ray を起動し直すと効きます")
        return 0
    wakelog.use_saved(cfg)
    if a.wake_report:
        print(wakelog.report(cfg, a.days or 30))
        return 0
    if a.wake_apply == "suggested":
        t = wakelog.suggest(wakelog.load(cfg), float(cfg["wake"]["threshold"]))["threshold"]
        if not t:
            print("勧めるしきい値がありません（--wake-report で理由を見てください）")
            return 1
    else:
        try:
            t = float(a.wake_apply)
            if not 0 < t < 1:
                raise ValueError
        except ValueError:
            print("しきい値は 0 と 1 の間の数で書いてください（例：--wake-apply 0.65）")
            return 1
    wakelog.apply(cfg, t)
    print(f"しきい値を {t:g} にしました。Ray を起動し直すと効きます（戻すときは --wake-reset）")
    return 0


def present(cfg: dict, path: Path, quiet: bool = False, hold: bool = True) -> int:
    """台本の JSON を1つ再生する（画面の確かめ・手で書いた台本）。Ray が動いていれば、別の番号で画面を開く"""
    from . import deck
    try:
        raw = path.expanduser().read_text(encoding="utf-8")
        deck.from_json(raw)
    except (OSError, ValueError) as e:
        print(f"台本を再生できません：{e}")
        return 1

    class Reader:
        """--quiet・声の無い所：読む長さだけ待って、画面を進める"""
        halt = threading.Event()

        def say(self, t, on_start=None):
            on_start and on_start()
            self.halt.clear()
            self.halt.wait(min(6.0, .8 + len(t) * .12))
        def stop(self): self.halt.set()
        def wait(self, timeout=None): return True

    hub = StateHub()
    hub.set(theme=cfg["ui"].get("theme", "blueprint"))
    ids = iter(range(1, 10**9))
    speaker = Reader() if quiet or not shutil.which("say") else Speaker(
        cfg, on_voice=lambda env, step: hub.set(voice={"id": next(ids), "step": step, "env": env}))
    sfx = None
    if isinstance(speaker, Speaker):
        sfx = Sfx(cfg)
        join_sound(speaker, sfx)
    assistant = Assistant(cfg, None, speaker, hub, log=lambda *x, **kw: None, sfx=sfx)

    def ask(text: str) -> None:  # 画面のボタン：頭がいないので、戻ることだけできる
        if deck.BACK_RE.match(text):
            assistant._to_talk(text)
        else:
            hub.set(state="idle", text="台本の再生だけなので、答えは作りません。ふだんの Ray で聞いてください", play=dict(hub.state.get("play") or {}, ask=False, focus=None))

    server = serve(hub, 0, local={"ask": ask, "stop": lambda: None, "present": assistant.pick_panel, "retry": assistant.retry_panel})
    url = f"http://localhost:{server.server_address[1]}/"
    print(f"画面：{url}（Ctrl+C で終わる）")
    if hold and cfg["ui"].get("open_browser"):
        open_page(url, cfg["ui"].get("browser", ""))
        time.sleep(2)  # 画面が開くのを待つ
    try:
        assistant.present(raw)
        while hold:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        speaker.stop()
        server.shutdown()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="ray", description="デスク常駐型の音声アシスタント")
    p.add_argument("--config", help="設定ファイル（既定：desk/config.toml）")
    p.add_argument("--text", nargs="+", help="マイクを使わずに、この文で1回だけ聞く")
    p.add_argument("--present", metavar="FILE", help="場面データ（台本の JSON）を、画面と声で再生する。AI は呼ばない（例：examples/present.json）")
    p.add_argument("--check", action="store_true", help="準備ができているか確かめる")
    p.add_argument("--no-ui", action="store_true", help="状態の画面を出さない")
    p.add_argument("--quiet", action="store_true", help="--text のとき読み上げない")
    p.add_argument("--prompt-report", action="store_true", help="送ったプロンプトの効率を、記録からまとめる")
    p.add_argument("--days", type=int, default=None, help="--prompt-report（既定7）・--intent-check（既定14）で見る日数")
    p.add_argument("--intent-data", action="store_true", help="振り分けの分類モデル：記録から学習のデータを作る（~/.ray/intent/）")
    p.add_argument("--intent-train", action="store_true", help="振り分けの分類モデル：data.csv で学習する（scikit-learn が要る）")
    p.add_argument("--intent-check", action="store_true", help="振り分けの分類モデル：ルールとモデルの食い違いを見る")
    p.add_argument("--kaggle", nargs="+", metavar="ACTION",
                   help="Kaggle で学習する：run|status|fetch|use|rollback [intent|wake|wakeword]・quota（ray/kagglerun.py）")
    p.add_argument("--wake-report", action="store_true", help="空耳から学び直す：ためた空耳と本物の呼びかけ・しきい値の提案（~/.ray/wake/）")
    p.add_argument("--wake-apply", nargs="?", const="suggested", metavar="THRESHOLD",
                   help="空耳から学び直す：しきい値を変える（数を省くと --wake-report の提案の値）")
    p.add_argument("--wake-reset", action="store_true", help="空耳から学び直す：しきい値を config.toml の値に戻す")
    p.add_argument("--wake-record", nargs="?", type=int, const=20, metavar="N",
                   help="呼び名を自分の声で N 回ずつ録る（既定 20。~/.ray/wake/voice。--kaggle run wakeword で学習に使う）")
    p.add_argument("--wake-train", action="store_true", help="空耳から学び直す：Kaggle を使わずに、Mac にためた分だけで見分け役を学んで試す")
    p.add_argument("--wake-use", action="store_true", help="空耳から学び直す：試験に通った見分け役を使い始める")
    p.add_argument("--wake-rollback", action="store_true", help="空耳から学び直す：1つ前の見分け役に戻す（無ければ外す）")
    p.add_argument("--hands-look", action="store_true", help="Ray の手（読むだけ）：前面の窓の部品の一覧を見る（RayScreen が動いているとき）")
    p.add_argument("--save", metavar="NAME", help="--hands-look：試験の場面として ~/.ray/hands/bench/NAME.json に保存する")
    p.add_argument("--request", metavar="TEXT", help="--hands-look --save：場面の頼み（あとでファイルに書いてもよい）")
    p.add_argument("--hands-bench", action="store_true", help="Ray の手：保存した場面で AI を比べる（正解・時間・量）")
    p.add_argument("--write-bench", nargs="*", metavar="AI",
                   help="Cmd への書きこみの試験：写しの Cmd で、どの AI に書かせてよいかを比べる（ray・codex・claude・tier:groq など）")
    p.add_argument("--level", choices=["add", "edit", "delete", "ask", "none"], help="--write-bench：この種類の問題だけ")
    p.add_argument("--repeat", type=int, default=1, metavar="N", help="--write-bench：同じ問題を N 回ずつ")
    p.add_argument("--fresh", action="store_true", help="--write-bench：続きからではなく、はじめから流す")
    p.add_argument("--sync-workstation", metavar="DIR", help="Workstation のチェックアウトから、図を描く部分を写し直す")
    p.add_argument("--server", action="store_true", help="サーバーの Ray として動く（マイク・スピーカーを使わず、iPhone の画面から使う）")
    a = p.parse_args(argv)
    if a.sync_workstation:
        from . import wsdiagram
        for name in wsdiagram.sync(a.sync_workstation):
            print(f"写しました：ray/ui/vendor/{name}")
        return 0
    config_mod.load_keys()  # desk/keys.env の鍵（シェルを通さずに起動しても読む）
    cfg = config_mod.load(a.config)

    if a.server:
        from . import server
        server.run(cfg)
        return 0
    if a.check:
        return 0 if check(cfg) else 1
    if a.prompt_report:
        from . import promptcheck
        print(promptcheck.run(cfg, a.days or 7))
        return 0
    if a.wake_record:
        from . import wakeword
        return 0 if wakeword.record_voice(a.wake_record) else 1
    if a.wake_train or a.wake_use or a.wake_rollback:
        from . import kagglerun
        if a.wake_train:
            return kagglerun.train_wake_local(cfg)
        return kagglerun.main(cfg, ["use" if a.wake_use else "rollback", "wake"])
    if a.wake_report or a.wake_apply or a.wake_reset:
        return wake_cli(cfg, a)
    if a.hands_look or a.hands_bench:
        from . import hands
        return hands.cli(cfg, a)
    if a.write_bench is not None:
        from . import writebench
        return writebench.cli(cfg, a)
    if a.kaggle:
        from . import kagglerun
        return kagglerun.main(cfg, a.kaggle)
    if a.intent_data or a.intent_train or a.intent_check:
        from . import intent
        if a.intent_data:
            path, outside, n, m = intent.make_dataset(cfg)
            print(f"{n}件を書きました：{path}（label を見直す。見直した行は check を「済」で始める）")
            print(f"外に出してよい{m}件だけ：{outside}（Kaggle に上げてよいのはこちらだけ）")
        if a.intent_train:
            try:
                print(intent.train(cfg)[1])
            except RuntimeError as e:
                print(e)
                return 1
        if a.intent_check:
            print(intent.check_report(cfg, a.days or 14))
        return 0
    if a.present:
        return present(cfg, Path(a.present), quiet=a.quiet)
    if a.text:
        class Silent:
            def say(self, t, on_start=None): on_start and on_start()
            def stop(self): pass
            def wait(self, timeout=None): return True

        speaker = Silent() if a.quiet or not shutil.which("say") else Speaker(cfg)
        brain = make_brain(cfg)
        if isinstance(brain, HybridBrain):
            brain.warm(block=True)  # 1回だけなので、読み込みを待ってからローカルで試す
        assistant = Assistant(cfg, brain, speaker, StateHub())
        answer = assistant.handle_text(" ".join(a.text))
        print(answer or "")
        speaker.wait(timeout=120)
        return 0
    if hand_to_iterm(sys.argv[1:] if argv is None else list(argv)):
        return 0
    run(cfg, use_ui=not a.no_ui)
    return 0


if __name__ == "__main__":
    sys.exit(main())
