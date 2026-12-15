"""調べ役：OpenCode で、Cmd に書いてあることを読んで答える（書き換えはしない）

2026-12-15：学習に使わず保存もしないモデル（config の opencode.no_train。DeepSeek V4.1 Flash Free）は機微なものも読める。
それ以外（Gemini 無料枠など）は下の決まりどおり、機微なものを読ませない

決まり（2026-12-05）
- OpenCode は自分で Cmd の中を探して読む（Aider のように、先に見るファイルを Ray が決めなくてよい）
- Groq は1分8,000トークンで、OpenCode の1回目の送信で超える。Gemini の無料枠（1分の枠が大きい）で動かす
- 無料枠には、お金・予定・体調・仕事を渡さない（2026-12-04 決定）。読めるファイルを OpenCode の設定で絞る：
  デイリー（YYYY/）・Data/・Finance/ と、タグにお金・仕事・健康などがある計画やノートは read を deny
  中身の検索（grep）はファイルの線引きを越えて中身を返すので止める。コマンド・書き換え・ウェブ・サブエージェントも止める
- 読むだけ。書き換えの頼みは Aider・Codex が受ける。万一ファイルが変わっていたら元に戻す
- 設定と鍵は --standalone で、この呼び出しだけに渡す（裏で動く OpenCode の共通の設定は使わない）
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .brain import SCREEN_LITE, Result, clean_env
from .codex import changed, throw_away

OPENCODE_PROMPT = """\
あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。今のフォルダは持ち主の Cmd リポジトリです。
今日は {today} です。
- 持ち主の計画・作ったもの・アプリ・ノートの話です。一般論で答えず、Projects/・Notes/・Design/ を探して読み、書いてあることを元に答える
- ファイル名は表記がゆれる（引っ越しと引越し、頭痛アプリと頭痛予報など）。ローマ字のこともある（どこなに は dokonani.md）。言葉の一部や言いかえでも探し、見つからなければ Projects/ などの一覧を見る
- 読めないファイル（Permission denied）は読み直さない。答えが読めないファイルにありそうなとき、見つからないとき、書き換えが要るときは、答えずに「@クロード」とだけ書く（別の係が受ける）
- ファイルは書き換えない
返事の決まり（いちばん大事）
- 返事はそのまま読み上げられる。「です・ます」の丁寧語で3文まで。1文は40字くらいまで
- 日本語だけ。記号は「、」「。」「？」だけ。アルファベット、Markdown、箇条書きは使わない
- できなかったことを、できたように言わない
"""

# Cmd に書いてあるファイルの中身を見せる画面（読めるファイルだけ）
SCREEN_NOTE = """- note {"path":"Projects/○○.md","quote":"根拠にした文の一部をそのまま"} 計画・ノート・設計メモを元に答えるとき。path は読んだ1つのファイル
"""

# 読ませないもの（デイリーには予定や気分、Data/ と Finance/ にはお金や体の記録）
DENY_DIRS = ["[0-9][0-9][0-9][0-9]/**", "Data/**", "Finance/**"]
# タグや見出しでこの言葉があるノートは読ませない（引越し貯金.md は tags: [プライベート, お金]）
SENSITIVE_TAG_RE = re.compile(r"お金|家計|資産|投資|貯金|仕事|会社|職場|健康|体調|病院|減量|体重|筋トレ")
_TAGS_RE = re.compile(r"^tags:\s*\[(.*?)\]", re.M)


def sensitive_notes(root: Path) -> list[str]:
    """タグがお金・仕事・体のことのノート（Cmd の中の相対パス）"""
    out = []
    for pattern in ("Projects/*.md", "Notes/*.md", "Design/**/*.md", "*.md"):
        for p in root.glob(pattern):
            try:
                head = p.read_text(encoding="utf-8", errors="replace")[:600]
            except OSError:
                continue
            m = _TAGS_RE.search(head)
            if (m and SENSITIVE_TAG_RE.search(m.group(1))) or SENSITIVE_TAG_RE.search(p.stem):
                out.append(p.relative_to(root).as_posix())
    return sorted(set(out))


def permissions(root: Path, trusted: bool = False) -> dict:
    """trusted：学習に使わず保存もしないモデル。ファイルは全部読めるが、道具の線引きは同じ"""
    if trusted:
        return {**_tools({"*": "allow"}), "grep": "allow"}  # 全部読めるので、中身の検索も止めなくてよい
    # OpenCode v2.4.5 は [0-9] の書き方を読まず、デイリーが読めていた（2026-12-15）。年のフォルダは名前で並べる
    years = sorted(f"{p.name}/**" for p in root.glob("*") if p.is_dir() and re.fullmatch(r"\d{4}", p.name))
    deny = DENY_DIRS + years + sensitive_notes(root)
    read = {"*": "allow", **{d: "deny" for d in deny}, **{f"*/{d}": "deny" for d in deny}}
    return _tools(read)


def _tools(read: dict) -> dict:
    # 使ってよい道具だけ許し、ほかは全部止める（2026-12-15：OpenCode に execute（JS を動かす）・search が増えていて、
    # 名前を並べて止める形では通っていた。新しい道具が増えても止まるように "*" で止める）
    return {"*": "deny", "read": read, "glob": "allow", "list": "allow",
            "edit": "deny", "bash": "deny", "webfetch": "deny", "websearch": "deny",
            "grep": "deny", "codesearch": "deny", "task": "deny", "execute": "deny", "search": "deny",
            "external_directory": "deny"}


def build_command(cfg: dict, message: str) -> list[str]:
    c = cfg["opencode"]
    return [c.get("bin") or "opencode", "run", "--standalone", "--format", "json", "--archived",
            "-m", c["model"], message]


def answer_of(out: str) -> tuple[str, list[str], str]:
    """JSON の流れから（最後の答えの文、読んだファイル、エラー）"""
    text, read, error = "", [], ""
    for line in (out or "").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        part = ev.get("part") or {}
        if ev.get("type") == "text" and part.get("text"):
            text = part["text"]
        elif ev.get("type") == "tool_use" and part.get("tool") == "read":
            inp = (part.get("state") or {}).get("input") or {}
            path = inp.get("filePath") or inp.get("path") or ""
            if path:
                read.append(path)
        elif ev.get("type") == "error":
            error = json.dumps(ev.get("error") or ev, ensure_ascii=False)[:200]
    return text.strip(), read, error


def gemini_key(cfg: dict, env: dict) -> str:
    return (cfg.get("gemini", {}).get("api_key") or env.get("GEMINI_API_KEY") or env.get("GOOGLE_API_KEY")
            or env.get("GOOGLE_GENERATIVE_AI_API_KEY") or "")


class OpenCodeBrain:
    def __init__(self, cfg: dict, popen=subprocess.Popen, run=subprocess.run, env: dict | None = None,
                 now=time.time, which=shutil.which):
        self.cfg = cfg
        self.popen = popen
        self.run = run
        self.env = env
        self.now = now
        self.which = which
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.limited = False
        self.day, self.count = "", 0
        self.read: list[str] = []  # 最後に読んだファイル（ログ用）

    def trusted(self) -> bool:
        """学習に使わず保存もしないモデルか（config の opencode.no_train にあるもの）"""
        c = self.cfg.get("opencode", {})
        return bool(c.get("model")) and c["model"] in (c.get("no_train") or [])

    def denied(self, refs: list[str]) -> bool:
        """先に見るファイルのどれかが、読ませないものか"""
        if not refs or self.trusted():
            return False
        root = Path(self.cfg["cmd_dir"]).expanduser()
        notes = set(sensitive_notes(root))
        return any(r in notes or re.match(r"^(?:\d{4}/|Data/|Finance/)", r) for r in refs)

    def _env(self) -> dict:
        return dict(os.environ if self.env is None else self.env)

    def ready(self) -> bool:
        c = self.cfg.get("opencode", {})
        if not (c.get("enabled") and c.get("model") and self.which(c.get("bin") or "opencode")):
            return False
        if not Path(self.cfg["cmd_dir"]).expanduser().is_dir():
            return False
        if c["model"].startswith("google/") and not gemini_key(self.cfg, self._env()):
            return False
        day = time.strftime("%Y-%m-%d", time.localtime(self.now()))
        if day != self.day:
            self.day, self.count = day, 0
        limit = c.get("daily_limit", 0)
        return not (limit and self.count >= limit)

    def ask(self, text: str, on_text: Callable[[str], None], history: list[tuple[str, str]] | None = None,
            today: str = "") -> Result:
        from .local import _Sentences

        self.limited, self.read = False, []
        root = Path(self.cfg["cmd_dir"]).expanduser()
        if not self.ready():
            return Result(answer="", is_error=True, by="opencode")
        self.count += 1
        lines = "\n".join(f"持ち主：{q}\nレイ：{a}" for q, a in (history or []))
        screen = (SCREEN_LITE + SCREEN_NOTE) if self.cfg.get("ui", {}).get("enabled", True) else ""
        message = (OPENCODE_PROMPT.format(today=today or time.strftime("%Y-%m-%d")) + screen
                   + (f"\n（ここまでのやり取り）\n{lines}\n" if lines else "") + f"\n（今の頼み）\n{text}\n")
        env = clean_env(self._env())
        key = gemini_key(self.cfg, env)
        if key:
            env["GOOGLE_GENERATIVE_AI_API_KEY"] = key
        before = changed(root, run=self.run)
        started = time.monotonic()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as f:
            json.dump({"$schema": "https://opencode.ai/config.json", "permission": permissions(root, self.trusted()),
                       "autoupdate": False, "share": "disabled"}, f, ensure_ascii=False)
            env["OPENCODE_CONFIG"] = f.name
        try:
            try:
                proc = self.popen(build_command(self.cfg, message), cwd=str(root), env=env, text=True,
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except OSError as e:
                print(f"OpenCode を起動できませんでした：{e}")
                return Result(answer="", is_error=True, by="opencode")
            with self.lock:
                self.proc = proc
            timer = threading.Timer(self.cfg["opencode"].get("timeout", 60), proc.kill)
            timer.start()
            try:
                out, err = proc.communicate()
            finally:
                timer.cancel()
                with self.lock:
                    self.proc = None
        finally:
            os.unlink(f.name)
        answer, self.read, error = answer_of(out)
        usage = {"read": [str(Path(p).relative_to(root)) if p.startswith(str(root)) else p for p in self.read],
                 "prompt_chars": len(message), "wall_ms": int((time.monotonic() - started) * 1000)}
        if changed(root, run=self.run) - before:  # 書き換えは止めてあるが、念のため
            throw_away(root, before, run=self.run)
        if proc.returncode != 0 or not answer:
            self.limited = bool(re.search(r"429|quota|rate.?limit|RESOURCE_EXHAUSTED", f"{error}\n{err or ''}", re.I))
            print(f"OpenCode が答えませんでした（{proc.returncode}{'・上限' if self.limited else ''}）")
            return Result(answer="", is_error=True, by="opencode", usage=usage)
        out_s = _Sentences(on_text)
        r = out_s.feed(answer + "\n")
        if r == "go":
            r = out_s.finish()
        if r == "handoff" or not out_s.answer:
            return Result(answer="", is_error=True, by="opencode", usage=usage)
        return Result(answer=out_s.answer, spoken=list(out_s.spoken), by="opencode", usage=usage)

    def cancel(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
