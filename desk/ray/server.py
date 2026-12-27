"""サーバーで動く Ray（Mac を通さずに、iPhone から使う）

    python -m ray --server

- 頭（振り分け・トークンを使わない頼みごと・Gemini・Claude Code）は Mac の Ray と同じ。マイク・スピーカー・キーは使わない
- iPhone の Safari で Ray の画面を開く。聞き取りは iPhone がする
- 声：この機械に VOICEVOX があれば、机の Ray と同じ声を作って iPhone に送り、iPhone が鳴らす。無ければ iPhone の声
- 効果音：この機械で作った音を iPhone が取りに来て、iPhone が鳴らす
- 読み上げる文は、その文の場面（画面）と一緒に画面へ送る。iPhone は、その文を話し始めるときに、その場面を出す
- 入口は合言葉（[server] token）でログインした人だけ。外に開くときは Tailscale（tailscale serve）の中だけにする
"""

from __future__ import annotations

import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from pathlib import Path

from . import sfx, speech
from .app import Assistant
from .ui import StateHub, serve


class VoiceMaker:
    """文の声を VOICEVOX で作っておき、iPhone が取りに来たら渡す（順番に1つずつ作る）

    だめなときは None を返し、iPhone が自分の声で読む。
    """

    KEEP = 60     # 取っておく数
    WAIT = 25     # iPhone が取りに来たとき、できあがりを待つ秒数
    RETRY = 30    # VOICEVOX が動いていないとき、起動し直しを試す間隔（秒）

    def __init__(self, cfg: dict, synth=speech.voicevox_wav, up=speech.voicevox_up, popen=subprocess.Popen,
                 run=subprocess.run, which=shutil.which):
        t = cfg["tts"]
        self.vv = {**t["voicevox"], "speed": round(t["voicevox"].get("speed", 1.0) * float(t.get("boost", 1.0)), 2)}
        self.echo = t.get("echo") or {}
        self.synth, self.up, self.popen, self.run, self.which = synth, up, popen, run, which
        self.pool = ThreadPoolExecutor(1)
        self.made: OrderedDict[str, Future] = OrderedDict()
        self.lock = threading.Lock()
        self.tried = -1e9
        self.pool.submit(self._wake)

    def _wake(self) -> bool:
        """VOICEVOX が動いているか。止まっていれば裏で起動しておく（その文は iPhone の声）"""
        if self.up(self.vv):
            return True
        if sys.platform == "darwin" and time.monotonic() - self.tried > self.RETRY:
            self.tried = time.monotonic()
            print("VOICEVOX が止まっているので起動します（それまでは iPhone の声で読みます）")
            try:
                self.popen(["open", "-g", "-a", self.vv.get("app", "VOICEVOX")])
            except OSError as e:
                print(f"VOICEVOX を起動できませんでした：{e}")
        return False

    def ready(self) -> bool:
        """VOICEVOX が動いているか（止まっていれば起動を頼む）"""
        return self._wake()

    def make(self, text: str) -> str:
        name = secrets.token_hex(12)
        with self.lock:
            self.made[name] = self.pool.submit(self._make, text)
            while len(self.made) > self.KEEP:
                self.made.popitem(last=False)
        return name

    def _make(self, text: str) -> tuple[str, bytes] | None:
        if not self._wake():
            return None
        with tempfile.TemporaryDirectory(prefix="ray-voice-") as d:
            wav, small = Path(d) / "v.wav", Path(d) / "v.m4a"
            try:
                if not self.synth(text, str(wav), self.vv):
                    return None
                if self.echo.get("enabled"):
                    speech.add_echo(str(wav), int(self.echo.get("delay_ms", 180)),
                                    float(self.echo.get("decay", 0.35)), int(self.echo.get("repeats", 3)))
            except Exception as e:  # noqa: BLE001 声が作れなくても、iPhone の声で読める
                print(f"VOICEVOX で声を作れませんでした（iPhone の声で読みます）：{e}")
                return None
            if self.which("afconvert"):  # 外の回線でも軽いように、小さくして送る（10分の1くらい）
                try:
                    r = self.run(["afconvert", "-f", "m4af", "-d", "aac", "-b", "64000", str(wav), str(small)],
                                 capture_output=True, timeout=10)
                    if r.returncode == 0 and small.exists():
                        return "audio/mp4", small.read_bytes()
                except (OSError, subprocess.SubprocessError):
                    pass
            return "audio/wav", wav.read_bytes()

    def get(self, name: str) -> tuple[str, bytes] | None:
        with self.lock:
            f = self.made.get(name)
        if not f:
            return None
        try:
            return f.result(timeout=self.WAIT)
        except (CancelledError, TimeoutError):
            return None
        except Exception as e:  # noqa: BLE001
            print(f"声を渡せませんでした：{e}")
            return None

    def cancel(self) -> None:
        """まだ作り始めていない声は、もう作らない"""
        with self.lock:
            for f in self.made.values():
                f.cancel()


class RemoteSpeaker:
    """声は鳴らさず、文と、その文の場面を画面（iPhone）へ送る。鳴らすのも、鳴り終わりを待つのも iPhone"""

    def __init__(self, hub: StateHub, voice: VoiceMaker | None = None):
        self.hub = hub
        self.voice = voice
        self.lock = threading.Lock()
        self.n = 0
        self.cut = 0

    def say(self, text: str, on_start=None) -> None:
        text = speech.clean_for_speech(text)
        with self.lock:
            if on_start:
                on_start()  # 場面を決める（サーバーの状態を、この文の場面にする）
            if text:
                self.n += 1
                audio = {"audio": f"/voice/{self.voice.make(text)}"} if self.voice else {}
                self.hub.set(utter={"id": self.n, "text": text, "scene": self.hub.state.get("scene"), **audio})

    def stop(self) -> None:
        with self.lock:
            if self.voice:
                self.voice.cancel()
            self.cut += 1
            self.hub.set(cut=self.cut)  # iPhone は、話している途中と順番待ちを止める

    def wait(self, timeout=None) -> bool:
        return True


class RemoteRay:
    """iPhone からの頼みを受けて、Ray の頭に渡す（1つずつ。前のが動いていたら止めてから）"""

    def __init__(self, assistant: Assistant):
        self.a = assistant
        self.worker: threading.Thread | None = None
        self.lock = threading.Lock()

    chats = None  # RayChat のチャット（chats.Chats）。thread を指定した頼みは、そのチャットの中で答える
    tasks = None  # 頼みごとの記録（tasks.Tasks）。RayChat のタスクカード用
    push = None   # RayChat の知らせ（push.Push）。チャットの答えができたら、画面を見ていない端末に知らせる

    def ask(self, text: str, quiet: bool = False, chat: bool = False, pick: str = "", thread: str = "",
            redo: bool = False) -> None:
        """chat：チャットの画面（RayChat）からの頼み。quiet なら声にせず、文字だけで答える。pick は選んだ頭
        thread：RayChat のチャットの番号。空なら声の Ray と同じ会話
        redo：そのチャットの最後の頼みと答えを消して、頼み直す（作り直す・直して送る）"""
        self._start(text, quiet, chat, pick, thread, redo)

    def audio(self, frames: bytes) -> None:
        """iPhone の音声認識が使えないとき：録った声を、ここの Whisper で文字にする"""
        self._start(frames)

    def _start(self, what: str | bytes, quiet: bool = False, chat: bool = False, pick: str = "", thread: str = "",
               redo: bool = False) -> None:
        with self.lock:
            if self.worker and self.worker.is_alive():
                self.a.interrupt()
                self.worker.join(timeout=5)
            self.worker = threading.Thread(target=self._run, args=(what, quiet, chat, pick, thread, redo), daemon=True)
            self.worker.start()

    def _run(self, what: str | bytes, quiet: bool = False, chat: bool = False, pick: str = "", thread: str = "",
             redo: bool = False) -> None:
        self.a.busy.set()
        try:
            if isinstance(what, bytes):
                self.a.handle_audio(what)
            elif chat and thread and self.chats is not None:
                self._in_thread(what, quiet, pick, thread, redo)
            elif chat:
                with self.a.chatting(quiet=quiet, pick=pick):
                    self.a.handle_text(what)
                self._notify("Ray", self.a.last_reply, "/chat?c=voice")
            elif quiet:
                with self.a.quietly():
                    self.a.handle_text(what)
            else:
                self.a.handle_text(what)
        except Exception as e:  # noqa: BLE001 1つの失敗で、受け口ごと止めない
            print(f"答えられませんでした：{e}")
            self.a.hub.set(state="idle", text="")
        finally:
            self.a.busy.clear()

    def _in_thread(self, text: str, quiet: bool, pick: str, thread: str, redo: bool = False) -> None:
        """RayChat のチャット1つの中で答えて、やり取りと会話の続きを、そのチャットに残す"""
        if redo:
            self.chats.rewind(thread)  # 最後の頼みと答えを消し、会話の続きを頼む前に戻す
        state = self.chats.state(thread)
        if state is None:
            print("そのチャットは見つかりませんでした（消されたかもしれません）")
            self.a.hub.set(state="idle", text="")
            return
        self.chats.add(thread, "you", text)
        self.a.hub.set(thread=thread)  # 画面は、このチャットにだけ「考えています」を出す
        answer = None
        tid = self.tasks.start(text, thread) if self.tasks is not None else ""
        stop_watch = threading.Event()
        if tid:
            threading.Thread(target=self._watch_steps, args=(tid, stop_watch), daemon=True).start()
        try:
            with self.a.chatting(quiet=quiet, pick=pick), self.a.thread(state):
                answer = self.a.handle_text(text)
        finally:
            stop_watch.set()
            r = self.a.last_reply or {"text": answer or "", "by": "ray" if answer else ""}
            if tid:
                self.tasks.finish(tid, ok=answer is not None, result=r.get("text") or "", by=r.get("by") or "",
                                  steps=self.a.hub.state.get("steps") or [])
            self.chats.add(thread, "ray", r.get("text") or "（止めました）", state=self.a.thread_state,
                           by=r.get("by"), note=r.get("note"), suggest=r.get("suggest"), scenes=r.get("scenes"), steps=r.get("steps"))
            self.a.hub.set(thread="", chats=time.time())  # 画面に、チャットが変わったことを知らせる
            if answer is not None:
                self._notify((self.chats.get(thread) or {}).get("title") or "Ray", r, f"/chat?c={thread}", tag=thread)

    def _watch_steps(self, tid: str, stop: threading.Event) -> None:
        """動いている間、進み具合を1秒ごとに記録へ写す（画面のタスクカードが動いて見える）"""
        last = None
        while not stop.wait(1.0):
            steps = list(self.a.hub.state.get("steps") or [])
            if steps and steps != last:
                last = steps
                try:
                    self.tasks.update(tid, steps)
                except OSError:
                    pass

    def _notify(self, title: str, reply: dict | None, url: str, tag: str = "raychat") -> None:
        """チャットの答えができたことを、画面を見ていない端末に知らせる（裏で送る。会話は待たせない）"""
        text = (reply or {}).get("text") or ""
        if self.push is None or not text or not self.push.subs():
            return
        body = re.sub(r"\s+", " ", re.sub(r"[*#`|>]", "", text)).strip()
        self.push.notify_later(title, body, url, tag=tag)

    def stop(self) -> None:
        self.a.interrupt()
        self.a.hub.set(state="idle", text="")


class TypedRay(RemoteRay):
    """机の Ray の入力欄からの頼み。声の頼みと同時に動かないよう、同じ作業の糸を使う"""

    def ask(self, text: str, quiet: bool = False, chat: bool = False, pick: str = "", thread: str = "",
            redo: bool = False) -> None:
        with self.lock:
            if self.a.busy.is_set() or (self.a.worker and self.a.worker.is_alive()):
                self.a.interrupt()
                if self.a.worker:
                    self.a.worker.join(timeout=5)
            else:
                self.a.speaker.stop()
            self.a.worker = threading.Thread(target=self._run, args=(text, quiet, chat, pick, thread, redo), daemon=True)
            self.a.worker.start()


class Stamped:
    """行の頭に日付と時刻をつける（launchd のログには時刻が無い）。いくつもの糸から書かれても、行を混ぜない"""

    def __init__(self, stream, clock=lambda: time.strftime("%m-%d %H:%M:%S ")):
        self.stream, self.clock, self.lock, self.rest = stream, clock, threading.Lock(), threading.local()

    def write(self, s: str) -> int:
        *lines, self.rest.s = (getattr(self.rest, "s", "") + s).split("\n")
        if lines:
            with self.lock:
                self.stream.write("".join(self.clock() + ln + "\n" if ln else "\n" for ln in lines))
                self.stream.flush()
        return len(s)

    def flush(self) -> None:
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


class Heard:
    """出す内容を、チャットの画面の会話ログ（talklog.TalkLog）にも渡す"""

    def __init__(self, stream, talk):
        self.stream, self.talk = stream, talk

    def write(self, s: str) -> int:
        self.talk.write(s)
        return self.stream.write(s)

    def flush(self) -> None:
        self.stream.flush()

    def __getattr__(self, name):
        return getattr(self.stream, name)


def stamp_output(talk=None) -> None:
    sys.stdout, sys.stderr = Stamped(sys.stdout), Stamped(sys.stderr)
    if talk is not None:
        sys.stdout = Heard(sys.stdout, talk)


def limit_self_improve(cfg: dict) -> None:
    """[server] self_improve = false なら、iPhone からは Ray のコードを書きかえさせない（Codex のコードの係も動かない）"""
    if not cfg["server"].get("self_improve", True):
        cfg["self_improve"]["enabled"] = False


def live_for_phone(cfg: dict, hub: StateHub, assistant: Assistant, voice: VoiceMaker | None, vision_cls=None) -> tuple[dict, object]:
    """iPhone のカメラモード（2026-12-09）：iPhone のカメラ・マイク・スピーカーで、Gemini Live につなぐ。
    Mac 側の係（合鍵・メモ・終わりの記録）は机の Ray と同じ LiveDesk。声は iPhone が鳴らすので VOICEVOX の声を渡す"""
    if not cfg["live"].get("enabled", True):
        return {}, None
    from .live import LiveDesk
    vision = None
    if cfg["live"].get("vision", True):  # 物と手を見つける枠（MediaPipe は iPhone の中で動く。ここはファイルを渡すだけ）
        if vision_cls is None:
            from .vision import Vision as vision_cls
        vision = vision_cls(model=cfg["live"].get("vision_model", "lite2"))
        vision.start()
    assistant.live = LiveDesk(cfg, hub, assistant.speaker, voice=voice, vision=vision)
    return {"live": assistant.live.handle, "live_say": assistant.live.say}, vision


def run(cfg: dict) -> None:
    from .__main__ import make_brain

    s = cfg["server"]
    if len(s.get("token") or "") < 16:
        sys.exit("config.toml の [server] token に、16文字以上の合言葉を書いてください"
                 "（python3 -c 'import secrets; print(secrets.token_urlsafe(24))' で作れる）")
    from .talklog import TalkLog
    talk = TalkLog()  # チャットの画面に出す会話
    stamp_output(talk)
    limit_self_improve(cfg)
    cfg["log"]["via"] = "iphone"
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    hub = StateHub()
    hub.set(theme=cfg["ui"].get("theme", "blueprint"))
    brain = make_brain(cfg)
    voice = VoiceMaker(cfg) if cfg["tts"].get("engine") == "voicevox" else None
    sounds = sfx.Sfx(cfg)  # ここでは鳴らさない。iPhone に渡す音のファイルを作るだけ
    assistant = Assistant(cfg, brain, RemoteSpeaker(hub, voice), hub)
    assistant.actions.kaggle.resume()  # Kaggle で学習中なら、終わるまで見守る
    assistant.actions.chores.me = "server"  # 「再起動して」：自分は返事を届けてから launchd に起動し直してもらう
    remote = RemoteRay(assistant)
    from .chats import open_chats, ray_home
    remote.chats = open_chats(cfg)  # RayChat のチャット（Cmd の Data/ray/chats。机の Ray と同じ場所）
    from .push import Push
    from .tasks import Tasks
    from .views import Views
    remote.tasks = Tasks(ray_home(cfg) / "tasks")
    remote.push = Push(ray_home(cfg))  # RayChat の知らせ（鍵と送り先）
    from . import heartbeat
    from . import mealphoto
    mealphoto.start(cfg)  # 食事記録アプリの写真を見て、栄養の下書きを作る（[codex] が有効なときだけ）
    heartbeat.start(cfg, "server")  # 見守り：止まったらスマホに知らせてもらう（[watch] url が空なら何もしない）
    if cfg["ui"].get("usage", True):
        from .usage import UsageWatcher
        UsageWatcher(hub, gemini=getattr(brain, "gemini", None), search=getattr(brain, "search", None),
                     codex=cfg["codex"], free=getattr(brain, "free", None), cfg=cfg).start()
    extra, vision = live_for_phone(cfg, hub, assistant, voice)
    if assistant.live is not None:
        assistant.live.gemini = getattr(brain, "gemini", None)  # 枠の取り直しも、Gemini の無料枠に数える
    # タイマーとアラーム：画面へ一覧を送り、時間が来たら知らせる（声かけの係のうち、タイマーの部分だけ）
    from .routine import Routine
    assistant.push = remote.push
    assistant.routine = Routine(cfg, assistant)
    assistant.routine.start(timers_only=True)
    from . import phonewake
    wake = phonewake.start(cfg, assistant, remote.audio)  # iPhone の画面を開いている間も、呼び名で呼べる
    serve(hub, s["port"], host=s["listen"],
          on_notify=assistant.notify if cfg["notify"]["enabled"] else None, notify_cfg=cfg["notify"],
          remote={"token": s["token"], "ask": remote.ask, "stop": remote.stop, "audio": remote.audio,
                  "log": talk.since, "brains": getattr(brain, "choices", None), "chats": remote.chats,
                  "tasks": remote.tasks, "views": Views(cfg), "push": remote.push,
                  "voice": voice.get if voice else None, "sfx": lambda name: sounds.paths.get(name), "volume": sounds.volume,
                  "wake": wake.feed if wake else None,
                  **extra},
          vision=vision, chat=cfg["ui"].get("chat_dir"))
    print(f"Ray（サーバー）を起動しました：http://{s['listen']}:{s['port']}/  （iPhone では tailscale serve の https のアドレスで開く）")
    threading.Event().wait()
