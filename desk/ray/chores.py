"""決まった雑用（pull・テスト・push・再起動）を、AI を呼ばずに Ray が自分でする（2026-12-15）

直近14日のログで、Claude に回った 329 件のうち約4割が、再起動・push・pull・テストと、その確認への「はい」だった。
Claude は再起動のやり方を探したり、push が許可で止まって何度も聞き直したりして、1つの雑用に2〜3回呼ばれていた。
ここでは決まった手順で片づける。確認はしない（push だけは「送りました」と結果を言う。取り消しは効かない）。

- 受けるのは、雑用の言葉だけでできた頼み（「プルして再起動して」「レイを再起動」「テストを流して」）
  ほかの言葉が残る頼み（「再起動の方法を教えて」「カメラモードには再起動必要？」）は None で、これまでどおり AI へ
- 「コミットして push して」は、まだコミットしていない変更があれば None（何をどうコミットするかは AI が決める）
- 順番は pull → テスト → push → 再起動。途中で失敗しても、残りはする（再起動だけは、pull かテストが失敗したらしない）
- 再起動：机の Ray とサーバーの Ray。どちらと言わなければ両方。自分自身は、返事を届けてから最後に起動し直す
  机の Ray はこの Mac の画面の受け口（/api/restart）を叩く。サーバーの Ray は launchctl kickstart -k
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

SERVER_LABEL = "local.ray.server"   # server/setup-mac.sh で入れる常駐の名前
TEST_TIMEOUT = 300
GIT_TIMEOUT = 60
PIP_TIMEOUT = 300
SELF_RESTART_DELAY = 4.0            # 自分を起動し直すまでの待ち（返事が画面・iPhone に届き、記録が書かれるまで）

# 何をするか（動詞）
PULL = re.compile(r"プル|ぷる|pull|最新に|取り込", re.I)
PUSH = re.compile(r"プッシュ|ぷっしゅ|ぷしゅ|push|(?:ギットハブ|github)に?も?送", re.I)
TEST = re.compile(r"テスト|てすと")
RESTART = re.compile(r"再起動|起動し直")
COMMIT = re.compile(r"コミット|こみっと|commit", re.I)

# どこに（相手）
DESK = re.compile(r"机|デスク|(?:マック|mac)\s*版|(?:マック|mac)\s*の?\s*(?:レイ|ray)", re.I)  # 「マックを再起動」は Mac 本体なので受けない
SERVER = re.compile(r"サーバー|サーバ|スマホ|アイフォン|アイフォーン|iphone", re.I)
BOTH = re.compile(r"両方|全部|2つとも|二つとも|ふたつとも")
SELF_REPO = re.compile(r"action\s*with\s*voice|アクションウィズボイス|(?:レイ|ray)\s*本体", re.I)
CHAT_REPO = re.compile(r"ray\s*chat|レイチャット|チャット", re.I)
CMD_REPO = re.compile(r"\bcmd\b|コマンド|ノート", re.I)

# 雑用の頼みを作る言葉。これを全部消して何も残らなければ、雑用だけの頼み
_WORDS = [
    r"(?:コミット|こみっと|commit)(?:して)?",
    r"(?:プル|ぷる|pull)", r"最新にして", r"取り込んで",
    r"(?:プッシュ|ぷっしゅ|ぷしゅ|push)", r"(?:ギットハブ|github)に?も?送って",
    r"テストを?(?:流して|回して|走らせて|実行して|して|やって)?", r"(?:確か|たしか)めて",
    r"再起動", r"起動し直して", r"強制終了して",
    r"action\s*with\s*voice", r"アクションウィズボイス", r"(?:レイ|ray)\s*本体", r"ray\s*chat", r"レイチャット", r"チャット",
    r"\bcmd\b", r"コマンド", r"ノート", r"フォルダ",
    r"レイ|ray", r"机|デスク", r"(?:マック|mac)(?=\s*版|\s*の?\s*(?:レイ|ray))", r"サーバー|サーバ", r"スマホ|アイフォーン|アイフォン|iphone",
    r"両方|全部|2つとも|二つとも|ふたつとも",
    r"して(?:ください|おいて|おいてください|ほしい|欲しい|よい|いい)?", r"しといて", r"お願い(?:します)?", r"やって", r"試して",
    r"ください|ここから|反映(?:する)?(?:ため|為)に?の?|まとめて|"
    r"そして|それから|あと|一旦|いったん|では|じゃあ|はい|もう一度|もう一回|ちょっと|まず|今すぐ|すぐ",
    r"版|用|の|を|も|は|と|に|で",  # 1字の言葉は最後に（「はい」の「は」だけを先に消さないように）
    r"[、。,.!！\s]",
]
_STRIP = re.compile("|".join(f"(?:{w})" for w in _WORDS), re.I)


@dataclass
class Plan:
    pull: list[str] = field(default_factory=list)      # 取り込むリポジトリの名前（self・chat・cmd）
    test: bool = False
    push: list[str] = field(default_factory=list)
    commit: bool = False
    restart: list[str] = field(default_factory=list)   # desk・server


def plan(text: str) -> Plan | None:
    """雑用だけの頼みなら、何をするか。ほかの言葉が残れば None（AI に任せる）"""
    t = text.strip()
    if not t or "?" in t or "？" in t or len(t) > 60:
        return None
    if _STRIP.sub("", t):
        return None
    p = Plan()
    repos = [k for k, rx in (("self", SELF_REPO), ("chat", CHAT_REPO), ("cmd", CMD_REPO)) if rx.search(t)]
    if PULL.search(t):
        p.pull = repos or ["self", "chat"]
    if PUSH.search(t):
        p.push = repos or ["self", "chat"]
    p.commit = bool(COMMIT.search(t))
    if p.commit and not p.push:
        return None  # コミットだけ：何をどうまとめるかは AI が決める
    p.test = bool(TEST.search(t))
    if RESTART.search(t):
        desk, server = bool(DESK.search(t)), bool(SERVER.search(t))
        if BOTH.search(t) or desk == server:
            p.restart = ["desk", "server"]
        else:
            p.restart = ["desk"] if desk else ["server"]
    if not (p.pull or p.push or p.test or p.restart):
        return None
    return p


NAMES = {"self": "actionwithvoice", "chat": "RayChat", "cmd": "Cmd"}
SPOKEN = {"self": "レイ本体", "chat": "レイチャット", "cmd": "コマンド", "desk": "机のレイ", "server": "サーバーのレイ"}


class Chores:
    """雑用の係。me（"desk"・"server"）と restart_self・wait は、起動するところ（__main__・server）が入れる"""

    def __init__(self, cfg: dict, run=subprocess.run, post=None, later=None):
        self.cfg = cfg
        self.run = run
        self.post = post or _post
        self.later = later or (lambda sec, f: threading.Timer(sec, f).start())
        self.me = ""                                     # この Ray は机（desk）かサーバー（server）か。空なら再起動は受けない
        self.restart_self: Callable[[], None] | None = None  # 机の Ray を起動し直す関数（__main__.restart）
        self.wait: Callable[[], None] = lambda: None     # 話し終わるのを待つ（机の Ray）

    # --- 場所 ---
    def repo(self, key: str) -> Path | None:
        from .brain import SELF_DIR
        d = {"self": self.cfg.get("self_improve", {}).get("dir") or SELF_DIR,
             "chat": self.cfg.get("ui", {}).get("chat_dir"),
             "cmd": self.cfg.get("cmd_dir")}.get(key)
        if not d:
            return None
        p = Path(d).expanduser()
        return p if (p / ".git").exists() else None

    def _git(self, root: Path, *args: str, timeout: float = GIT_TIMEOUT) -> subprocess.CompletedProcess:
        return self.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=timeout)

    def _out(self, root: Path, *args: str) -> str:
        r = self._git(root, *args)
        return r.stdout.strip() if r.returncode == 0 else ""

    # --- 本体 ---
    def handle(self, text: str):
        """片づけたら actions.Done。雑用でなければ None"""
        p = plan(text)
        if p is None:
            return None
        if p.restart and not self.me:
            return None  # 1回だけの試し（--text）など：起動し直す相手がいない
        if p.commit:
            dirty = [k for k in p.push if (r := self.repo(k)) and self._out(r, "status", "--porcelain")]
            if dirty:
                return None  # まだコミットしていない変更がある：何をどうコミットするかは AI に任せる
        rows: list[list[str]] = []
        said: list[str] = []
        ok = True
        for key in p.pull:
            good, row, say = self._pull(key)
            ok &= good
            rows.append(row)
            said.append(say)
        if p.test:
            good, row, say = self._test()
            ok &= good
            rows.append(row)
            said.append(say)
        for key in p.push:
            _, row, say = self._push(key)
            rows.append(row)
            said.append(say)
        after = None
        if p.restart:
            if ok:
                row, say, after = self._restart(p.restart)
                rows += row
                said.append(say)
            else:
                rows.append(["再起動", "しませんでした（上の失敗を先に直す）"])
                said.append("うまくいかなかったので、再起動はしていません。")
        panel = "@画面 table " + json.dumps({"title": "Ray がやったこと", "columns": ["やったこと", "結果"], "rows": rows},
                                             ensure_ascii=False)
        from .actions import Done
        done = Done(panel + "\n" + "".join(said), {"name": "chores", "plan": {
            "pull": p.pull, "test": p.test, "push": p.push, "restart": p.restart}, "ok": ok})
        if after:
            after()
        return done

    def _pull(self, key: str) -> tuple[bool, list[str], str]:
        name, spoken = NAMES[key], SPOKEN[key]
        root = self.repo(key)
        if not root:
            return False, [f"pull {name}", "フォルダが見つかりません"], f"{spoken}のフォルダが見つかりません。"
        before = self._out(root, "rev-parse", "HEAD")
        try:
            r = self._git(root, "pull", "--ff-only", "--autostash", "-q")
        except subprocess.TimeoutExpired:
            return False, [f"pull {name}", "時間切れ"], f"{spoken}の取り込みが、時間内に終わりませんでした。"
        if r.returncode != 0:
            why = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
            return False, [f"pull {name}", f"失敗：{why[0][:80]}"], f"{spoken}は、手元とずれていて取り込めませんでした。"
        after = self._out(root, "rev-parse", "HEAD")
        if before == after:
            return True, [f"pull {name}", "もう最新"], f"{spoken}は、もう最新でした。"
        n = self._out(root, "rev-list", "--count", f"{before}..{after}") or "?"
        say = f"{spoken}に、{n}件の更新を取り込みました。"
        result = f"{n}件 取り込み"
        if key == "self" and "desk/requirements.txt" in self._out(root, "diff", "--name-only", before, after).splitlines():
            good = self._pip(root)
            result += "・部品を入れ直し" + ("" if good else "（失敗）")
            say += "部品も入れ直しました。" if good else "部品の入れ直しに失敗しました。"
        return True, [f"pull {name}", result], say

    def _pip(self, root: Path) -> bool:
        desk = root / "desk"
        try:
            r = self.run([str(desk / ".venv" / "bin" / "pip"), "install", "-q", "-r", "requirements.txt"],
                         cwd=str(desk), capture_output=True, text=True, timeout=PIP_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0

    def _test(self) -> tuple[bool, list[str], str]:
        root = self.repo("self")
        if not root:
            return False, ["テスト", "フォルダが見つかりません"], "レイ本体のフォルダが見つかりません。"
        desk = root / "desk"
        try:
            r = self.run([str(desk / ".venv" / "bin" / "python"), "-m", "unittest", "discover", "-s", "tests", "-t", "."],
                         cwd=str(desk), capture_output=True, text=True, timeout=TEST_TIMEOUT)
        except subprocess.TimeoutExpired:
            return False, ["テスト", "時間切れ"], "テストが、時間内に終わりませんでした。"
        except OSError as e:
            return False, ["テスト", f"流せません：{e}"], "テストを流せませんでした。"
        return test_result(r.stdout + r.stderr, r.returncode)

    def _push(self, key: str) -> tuple[bool, list[str], str]:
        name, spoken = NAMES[key], SPOKEN[key]
        root = self.repo(key)
        if not root:
            return False, [f"push {name}", "フォルダが見つかりません"], f"{spoken}のフォルダが見つかりません。"
        if not self._out(root, "rev-parse", "--abbrev-ref", "@{u}"):
            return False, [f"push {name}", "送り先が決まっていない枝"], f"{spoken}は、送り先の決まっていない枝なので送っていません。"
        ahead = self._out(root, "rev-list", "--count", "@{u}..HEAD")
        if ahead in ("", "0"):
            return True, [f"push {name}", "送るものなし"], f"{spoken}は、送るものがありませんでした。"
        try:
            r = self._git(root, "push", "-q")
        except subprocess.TimeoutExpired:
            return False, [f"push {name}", "時間切れ"], f"{spoken}の送信が、時間内に終わりませんでした。"
        if r.returncode != 0:
            behind = "rejected" in r.stderr or "fetch first" in r.stderr or "non-fast-forward" in r.stderr
            why = "先に取り込みが要る" if behind else ((r.stderr or "").strip().splitlines()[-1:] or ["失敗"])[0][:80]
            say = (f"{spoken}は、向こうに新しい変更があって送れませんでした。プルしてから送ってください。" if behind
                   else f"{spoken}は、送れませんでした。")
            return False, [f"push {name}", f"失敗：{why}"], say
        return True, [f"push {name}", f"{ahead}件 送信"], f"{spoken}の{ahead}件を、ギットハブに送りました。"

    def _restart(self, who: list[str]) -> tuple[list[list[str]], str, Callable[[], None] | None]:
        """相手を起動し直す。自分自身は返事を届けてから（戻り値の after を、返事を作ったあとに呼ぶ）"""
        rows, names, after = [], [], None
        for w in who:
            if w == self.me:
                continue
            good = self._restart_desk() if w == "desk" else self._restart_server()
            rows.append([f"再起動 {SPOKEN[w]}", "しました" if good else ("動いていません" if w == "desk" else "失敗")])
            if good:
                names.append(SPOKEN[w])
        if self.me in who:
            rows.append([f"再起動 {SPOKEN[self.me]}", "返事のあとで"])
            names.append(SPOKEN[self.me])
            after = self._schedule_self
        if not names:
            return rows, "再起動できませんでした。", None
        return rows, "、".join(names) + "を起動し直します。", after

    def _restart_desk(self) -> bool:
        port = self.cfg.get("ui", {}).get("port", 8765)
        return self.post(f"http://127.0.0.1:{port}/api/restart")

    def _restart_server(self) -> bool:
        try:
            r = self.run(["launchctl", "kickstart", "-k", f"gui/{os.getuid()}/{SERVER_LABEL}"],
                         capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            return False
        return r.returncode == 0

    def _schedule_self(self) -> None:
        if self.me == "desk":
            def go():
                self.wait()
                if self.restart_self:
                    self.restart_self()
        else:
            go = self._restart_server  # launchd が止めて起動し直す（この返事を届けてから）
        self.later(SELF_RESTART_DELAY, go)


def _post(url: str) -> bool:
    """机の Ray の画面の受け口を叩く（この Mac からだけ受ける。X-Ray が要る）"""
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"X-Ray": "1", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return 200 <= r.status < 300
    except OSError:
        return False


FAIL_RE = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)", re.M)


def _short(fn: str, where: str) -> str:
    """「test_x (tests.test_mod.Class.test_x)」を「Class.test_x」に（3.11 からはかっこの中に関数名まで入る）"""
    if where.endswith("." + fn):
        where = where[: -len(fn) - 1]
    return f"{where.rsplit('.', 1)[-1]}.{fn}"


def test_result(out: str, code: int) -> tuple[bool, list[str], str]:
    """unittest の出力から、件数と落ちたものを取る"""
    m = re.search(r"^Ran (\d+) tests?", out, re.M)
    total = m.group(1) if m else "?"
    if code == 0 and re.search(r"^OK", out, re.M):
        return True, ["テスト", f"{total}件 すべて通過"], f"テストは{total}件、すべて通りました。"
    fails = FAIL_RE.findall(out)
    names = "、".join(_short(fn, where) for fn, where in fails[:5]) + (" ほか" if len(fails) > 5 else "")
    n = len(fails) or "いくつか"
    return False, ["テスト", f"{total}件中 {n}件 失敗：{names}" if names else f"失敗（{total}件）"], \
        f"テストは{total}件のうち、{n}件が通りませんでした。落ちた名前は画面に出しています。"
