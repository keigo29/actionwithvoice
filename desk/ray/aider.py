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


def spoken(out: str) -> str:
    """Aider の出力から、最後の「レイ：」の行を取る"""
    for line in reversed((out or "").splitlines()):
        m = _SAY_RE.match(line)
        if m:
            return re.sub(r"[*`#>]", "", m.group(1)).strip()
    return ""


def build_command(cfg: dict, files: list[str], message: str) -> list[str]:
    c = cfg["aider"]
    cmd = [c.get("bin", "aider"), "--model", c["model"], "--message", message,
           "--yes-always", "--no-auto-commits", "--no-dirty-commits", "--no-gitignore",
           "--map-tokens", "0", "--edit-format", c.get("edit_format", "diff"),
           "--no-check-update", "--no-show-model-warnings", "--analytics-disable",
           "--no-pretty", "--no-stream",
           "--input-history-file", os.devnull, "--chat-history-file", os.devnull]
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
        message = (AIDER_PROMPT.format(today=today or time.strftime("%Y-%m-%d"))
                   + (f"\n（ここまでのやり取り）\n{lines}\n" if lines else "") + f"\n（今の頼み）\n{text}\n")
        if self.pull is None:
            from .actions import pull_first
            self.pull = pull_first
        self.pull(root)
        before = changed(root, run=self.run)
        started = time.monotonic()
        env = clean_env() if self.env is None else dict(self.env)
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
        answer = spoken(out)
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
        on_text(answer)
        return Result(answer=answer, spoken=[answer], by="aider", usage=usage)

    def cancel(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
