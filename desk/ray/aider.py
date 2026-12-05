"""作業の主役：Aider ＋ Groq の無料枠（gpt-oss-120b）で、Cmd の機微でない作業をする

決まり（Cmd の Notes/音声連携.md「多段ルーティング（2026-12-04 決定）」）
- 機微でない Cmd の作業は「Aider＋Groq → Codex → Claude」。機微な内容（お金・予定・体調・仕事）は渡さない
- Groq の無料枠は1分のトークンが少ない（gpt-oss-120b は1分8,000）。Aider は直すファイルを最初に渡す作りなので、
  Ray が話から決めた「先に見るファイル」（local.ref_paths）だけを渡し、リポジトリの地図（repo map）は作らせない
- 先に見るファイルが無い頼みは、Aider では受けない（自分で Cmd を見て回れないため。Codex に回す）
- Aider には git を使わせない（--no-auto-commits）。書き換えたファイルは、Codex と同じく Ray が形を確かめてからコミットする
- 決まりは Cmd の .aider.conf.yml（CLAUDE.md と AGENTS.md を読む）で読む
- 返事は、最後の「レイ：」の行から取る（Aider の出力には、直した中身なども混じるため）
- 上限（Groq の rate limit）の返事が来たら、しばらく起こさない（local.py が見る）
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .brain import Result, clean_env
from .codex import LIMIT_RE, changed, keep_changes, throw_away

AIDER_PROMPT = """\
あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。持ち主の Cmd リポジトリで頼まれた作業をします。
作業の決まり
- 読み込んである CLAUDE.md と AGENTS.md の決まりを守る。日付は YYYY-MM-DD。やることは「- [ ] 内容」、期限は「📅 YYYY-MM-DD」
- 頼まれたことだけをする。ファイルを消さない。読むだけで答えられる質問なら、何も書き換えない
- 今日は {today} です
返事の決まり（いちばん大事）
- 最後の行に、「レイ：」に続けて、持ち主に話す返事を書く。返事はそのまま読み上げられる
- 返事は「です・ます」の丁寧語で、3文まで。日本語だけ。記号は「、」「。」「？」だけ。アルファベットや Markdown は書かない
- できなかったことを、できたように言わない
"""

_SAY_RE = re.compile(r"^\s*(?:\*\*)?レイ(?:\*\*)?\s*[：:]\s*(.+?)\s*$")


AIDER_SCREEN = """
画面の決まり：持ち主の前には画面があります。説明・手順・比較・仕組みを答えるときは、「レイ：」の行のすぐ上の行に、画面の指示を1行だけ書く。
書き方：「@画面 種類 {JSON}」（JSON は1行。括弧の数を合わせ、最後は } で閉じる）。種類は答えの形に合うものを選ぶ（表ばかりにしない）
- steps {"title":"短い題","steps":["短い言葉"],"current":0} やり方・順番
- diagram {"title":"短い題","code":"flowchart LR\\nA[短い言葉] --> B[短い言葉]"} 仕組み・流れ
- calc {"expr":"式","steps":["途中の式"],"result":"答え"} 計算
- chart {"title":"短い題","type":"line か bar","unit":"単位","labels":["…"],"series":[{"name":"…","values":[数]}]} 数の推移・比べ
- table {"title":"短い題","columns":["…"],"rows":[["…"]]} 比べる・数字を並べる
- note {"path":"Projects/○○.md","quote":"根拠にした文の一部をそのまま"} ファイルを元に答えたとき
あいさつ、ひとことで済む答え、書き換えの報告には書かない。
"""

_SCENE_RE = re.compile(r"^\s*`*\s*([@＠](?:画面|screen)\s+\S+.*?)\s*`*\s*$", re.I)


def spoken(out: str) -> str:
    """Aider の出力から、最後の「レイ：」の行を取る"""
    return spoken_and_scene(out)[0]


def spoken_and_scene(out: str) -> tuple[str, str]:
    """最後の「レイ：」の行と、そのすぐ上にある「@画面」の行（無ければ空）"""
    lines = (out or "").splitlines()
    for i in range(len(lines) - 1, -1, -1):
        m = _SAY_RE.match(lines[i])
        if m:
            # 端の幅で折り返された続きの行もつなげる（空行・区切り・Tokens の行まで）
            more = []
            for nxt in lines[i + 1:]:
                if not nxt.strip() or nxt.startswith(("Tokens:", "-----", "►")):
                    break
                more.append(nxt.strip())
            say = re.sub(r"[*`#>]", "", m.group(1) + "".join(more)).strip()
            # すぐ上の段落（空行で区切られたまとまり）が「@画面」で始まれば、折り返しをつなげて画面の指示にする
            j = i - 1
            while j >= 0 and not lines[j].strip():
                j -= 1
            block = []
            while j >= 0 and lines[j].strip():
                block.insert(0, lines[j].strip())
                j -= 1
            start = next((k for k, b in enumerate(block) if b.lstrip("` ").startswith(("@", "＠"))), None)
            if start is None:
                return say, ""
            joined = " ".join(block[start:1 + start]) + "".join(block[start + 1:])  # 種類のあとの空白は残す
            sm = _SCENE_RE.match(joined)
            return say, (sm.group(1).strip() if sm else "")
    return "", ""


def build_command(cfg: dict, files: list[str], message: str) -> list[str]:
    c = cfg["aider"]
    cmd = [c.get("bin", "aider"), "--model", c["model"], "--message", message,
           "--yes-always", "--no-auto-commits", "--no-dirty-commits", "--no-gitignore",
           "--map-tokens", "0", "--edit-format", c.get("edit_format", "diff"),
           "--no-check-update", "--no-show-model-warnings", "--analytics-disable",
           "--no-pretty", "--no-stream",
           "--input-history-file", os.devnull, "--chat-history-file", os.devnull, "--no-fancy-input"]
    if c.get("reasoning_effort"):  # gpt-oss は考える量を少なめに（速さ優先。2026-12-05 に37秒かかった）
        cmd += ["--reasoning-effort", c["reasoning_effort"]]
    for f in files:
        cmd += ["--file", f]
    return cmd + list(c.get("extra_args", []))


class AiderBrain:
    def __init__(self, cfg: dict, popen=subprocess.Popen, run=subprocess.run, save=None, pull=None,
                 env: dict | None = None):
        self.cfg = cfg
        self.popen = popen
        self.run = run
        self.save = save
        self.pull = pull
        self.env = env
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.limited = False
        self.wrote: list[str] = []

    def ready(self) -> bool:
        c = self.cfg.get("aider", {})
        env = os.environ if self.env is None else self.env
        key = c.get("key_env", "GROQ_API_KEY")
        return bool(c.get("enabled") and c.get("model") and (not key or env.get(key))
                    and Path(self.cfg["cmd_dir"]).expanduser().is_dir())

    def ask(self, text: str, on_text: Callable[[str], None], files: list[str],
            history: list[tuple[str, str]] | None = None, today: str = "") -> Result:
        self.limited, self.wrote = False, []
        root = Path(self.cfg["cmd_dir"]).expanduser()
        if not (self.ready() and files):
            return Result(answer="", is_error=True, by="aider")
        lines = "\n".join(f"持ち主：{q}\nレイ：{a}" for q, a in (history or []))
        screen = AIDER_SCREEN if self.cfg.get("ui", {}).get("enabled", True) else ""
        message = (AIDER_PROMPT.format(today=today or time.strftime("%Y-%m-%d")) + screen
                   + (f"\n（ここまでのやり取り）\n{lines}\n" if lines else "") + f"\n（今の頼み）\n{text}\n")
        if self.pull is None:
            from .actions import pull_first
            self.pull = pull_first
        self.pull(root)
        before = changed(root, run=self.run)
        started = time.monotonic()
        env = clean_env() if self.env is None else dict(self.env)
        env["COLUMNS"] = "10000"  # 出力を折り返させない（「レイ：」の行が途中で切れていた）
        try:
            proc = self.popen(build_command(self.cfg, files, message), cwd=str(root), env=env, text=True,
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            print(f"Aider を起動できませんでした：{e}")
            return Result(answer="", is_error=True, by="aider")
        with self.lock:
            self.proc = proc
        timer = threading.Timer(self.cfg["aider"].get("timeout", 60), proc.kill)
        timer.start()
        try:
            out, err = proc.communicate()
        finally:
            timer.cancel()
            with self.lock:
                self.proc = None
        usage = {"files": list(files), "prompt_chars": len(message),
                 "wall_ms": int((time.monotonic() - started) * 1000)}
        answer, scene = spoken_and_scene(out)
        if proc.returncode != 0 or not answer:
            self.limited = bool(LIMIT_RE.search(f"{out or ''}\n{err or ''}"))
            print(f"Aider が答えませんでした（{proc.returncode}{'・上限' if self.limited else ''}）")
            throw_away(root, before, run=self.run)
            return Result(answer="", is_error=True, by="aider", usage=usage)
        ok, why, self.wrote = keep_changes(self.cfg, root, before, "Aider", run=self.run, save=self.save)
        if not ok:
            print(f"Aider の書き込みの形が崩れていたので、元に戻して次に回します：{why}")
            usage["rejected"] = why
            return Result(answer="", is_error=True, by="aider", usage=usage)
        if self.wrote:
            usage["wrote"] = list(self.wrote)
        on_text(f"{scene}\n{answer}" if scene else answer)  # 画面の指示は、話す文と一緒に渡す（app が画面にする）
        return Result(answer=answer, spoken=[answer], by="aider", usage=usage)

    def cancel(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
