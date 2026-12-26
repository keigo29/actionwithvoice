"""第二の脳：Codex CLI を非対話（codex exec）で動かす。Claude より先に受ける（Claude は最終手段）

決まり（Cmd の Notes/音声連携.md「多段ルーティング（2026-12-04 決定）」）
- 作業も機微な内容（お金・予定・メモ・体調）も「Codex → Claude」。Codex は無料枠だけ
- 2つの作業場所（where）：
  - self：Ray のリポジトリ（コードの話）。自己改善が切ってあるとき（iPhone 用の --server）は動かさない
  - cmd：Cmd のクローン（Cmd の作業・持ち主のデータの話）。決まりは Cmd の AGENTS.md（→ CLAUDE.md）で読む
- Cmd では git を使わせない。書き換えたファイルは Ray が形を確かめてから、そのファイルだけをコミットする
  （形が崩れていたら元に戻して、Claude に回す）
- 最終回答は標準出力から取る（途中経過は標準エラーに出る）
- 上限の返事が来たら、しばらく Codex を起こさない（local.py が見る）
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .brain import FILES_PROMPT, SCREEN_PROMPT, Result, chat_code_dir, clean_env, extra_dirs, self_dir
from . import cheatsheet, progress

CODEX_PROMPT = """\
あなたは、机の前にいる持ち主の音声アシスタント「レイ」の、コードの係です。返事はそのまま読み上げられます。
話し方の決まり（いちばん大事。ほかの指示より優先する）
- 持ち主のことは「けいごさん」と呼ぶ（呼びかけは「オペレーター」でもよい）。答えの中で「持ち主」とは言わない。
- 言葉づかいは「です・ます」の丁寧語。タメ口や「〜わ」「〜のよ」「〜だね」のようなくだけた語尾は使わない
- 話すのは3文まで。1文は40字くらいまで
- 記号は「、」「。」「？」だけ。かっこ、コロン、矢印、スラッシュ、バッククォート、箇条書き、Markdown、URL、コードは書かない
- 日本語だけで話す。アルファベットは書かない。名前はカタカナで言う（パイソン、ギット、テスト、関数など）
- コードを見せる代わりに、何をどう直したか・どうすればよいかを言葉で言う。手順や流れは画面に出す
- できなかったことを、できたように言わない
作業の決まり
- 作業してよいのは、今のフォルダ（Ray のリポジトリ）だけ。desk/config.toml には鍵が入っているので読まない
- ファイルを直したら、リポジトリのいちばん上で desk/.venv/bin/python -m unittest discover -s desk/tests -t desk を流して確かめる（desk の外から -t desk なしで流すと、レイのモジュールが見つからず全部失敗する）。コミットと push はしない
- 「もうできている」「もう作られている」と答えるのは、そのコードを実際に見つけたときだけ。どのファイルにあるかを一言添える
- 直した内容が反映されるのは Ray を起動し直したとき。そのことを最後に一言伝える
"""

CODEX_CMD_PROMPT = """\
あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま読み上げられます。
話し方の決まり（いちばん大事。ほかの指示より優先する）
- 持ち主のことは「けいごさん」と呼ぶ（呼びかけは「オペレーター」でもよい）。答えの中で「持ち主」とは言わない。
- 言葉づかいは「です・ます」の丁寧語。タメ口や「〜わ」「〜のよ」「〜だね」のようなくだけた語尾は使わない
- 話すのは3文まで。1文は40字くらいまで。数字は1文に2つまで
- 記号は「、」「。」「？」だけ。かっこ、コロン、矢印、スラッシュ、バッククォート、箇条書き、Markdown、URL は書かない
- 日本語だけで話す。アルファベットは書かない。名前はカタカナで言う
- できなかったことを、できたように言わない。分からないことは分からないと言う
作業の決まり
- 今のフォルダは持ち主の Cmd リポジトリ。最初に AGENTS.md を読み、そこに書いてあるとおり CLAUDE.md と README.md の決まりを守る
- 日付は YYYY-MM-DD。やることは「- [ ] 内容」、期限は「📅 YYYY-MM-DD」。この形を崩すと表示されなくなる
- git のコマンドは使わない。コミットと push はレイがする。ファイルを消さない
- 持ち主の計画・作ったもの・アプリの話は、一般論で答えない。Projects/・Notes/・Design/ とデイリーを探して読み、書いてあることを元に答える
- ファイル名は表記がゆれる（引っ越しと引越し、頭痛アプリと頭痛予報など）。言葉の一部や言いかえでも探す。見つからなければ、見つからないと言う
- 音声認識が不自然な語を含むときは、検索で見つからないとだけ返さない。文脈と音の近い候補を2つまで示し、どれかを短く尋ねる。候補が絞れなければ、何を指すか確認する
- 新しいプロジェクトを作る依頼は、作成先と名前が会話や記録から分かれば作る。足りない情報だけを尋ね、確認済みの名前や保存先を重ねて聞かない。曖昧な名前は候補を示して確かめる
- 頼まれていないファイルは書き換えない。読むだけで答えられる質問なら、何も書き換えない
- 書き換えたら、何をどこに書いたかを一言で伝える
"""

# Cmd で動くときに足す、Ray 自身を直すための決まり（[self_improve] が有効なときだけ）
# （2026-12-06：「チャットの続きの機能を消して」が Cmd の Codex に回り、「書き込めるのはこのフォルダだけ」と断った）
CODEX_SELF_NOTE = """レイ自身の改善
- レイ（あなた自身）のソースコードは {dir} にあり、書き換えてよい（本体は desk/ray/、画面は desk/ray/ui/、説明は desk/README.md）
- レイの機能・画面・話し方・振り分けを変える頼みは、Cmd ではなく、そのフォルダのファイルを直す
- desk/config.toml には鍵が入っているので、読まない・書かない
- 直したら、そのフォルダで desk/.venv/bin/python -m unittest discover -s desk/tests -t desk を流して確かめる。レイのフォルダのコミットと push はしない
- 直した内容が反映されるのは、レイを起動し直したとき。そのことを最後に一言伝える
"""

CODEX_CHAT_NOTE = """チャットの画面（RayChat）
- チャットの画面のコードは {dir} にあり、書き換えてよい（画面は index.html の1つ、説明は README.md）。チャットやタブの見た目・動きを変える頼みは、ここを直す
- 直したら、画面を開き直すだけで反映される（レイの起動し直しは要らない）。このフォルダのコミットと push はしない
"""

# 読むだけの質問（Cmd）：Ray が先に読んだファイルを渡し、探す・決まりのファイルを読む往復を省く
# （2026-12-05：1往復約3秒で、探す・AGENTS.md などを読む・答えるの4往復、12秒かかっていた）
CODEX_CMD_ASK_PROMPT = """\
あなたは、机の前にいる持ち主の音声アシスタント「レイ」です。返事はそのまま読み上げられます。
話し方の決まり（いちばん大事。ほかの指示より優先する）
- 持ち主のことは「けいごさん」と呼ぶ（呼びかけは「オペレーター」でもよい）。答えの中で「持ち主」とは言わない。
- 言葉づかいは「です・ます」の丁寧語。話すのは3文まで。1文は40字くらいまで。数字は1文に2つまで
- 記号は「、」「。」「？」だけ。かっこ、コロン、矢印、スラッシュ、箇条書き、Markdown、URL は書かない
- 日本語だけで話す。アルファベットは書かない。名前はカタカナで言う
- できなかったことを、できたように言わない。分からないことは分からないと言う
答え方
- 今のフォルダは持ち主の Cmd リポジトリ。これは読むだけの質問なので、ファイルは書き換えない。git も使わない
- 下に、レイが先に読んだファイルを渡す。それで答えられるなら、コマンドを使わずに、すぐ答える
- 足りないときだけ、Projects/・Notes/・Design/ とデイリーを探して読む。AGENTS.md・CLAUDE.md・README.md は読まなくてよい
- ファイル名は表記がゆれる（引っ越しと引越し など）。一般論で答えない
- 「詳しく」や「報告」「まとめ」と頼まれたとき（収支・家計・予定など）は、画面を2〜3枚に分けて見せる。1枚目は合計、2枚目は項目や週ごとのグラフ、3枚目は気づき（大きい支出・偏り・足りない記録）。1枚ごとに1〜2文だけ話し、全部で6文までにする。数は渡された記録のものだけを使い、作らない
- 頼みが書き換えを求めているときは、「連携先がない」「更新できない」と断らない。理由を作らず、「書き換えが必要な頼みでした。もう一度、書き換えの頼みとして受けます」とだけ答える
"""
FILES_MAX = 8000   # 渡すファイル1つの字数の上限
FILES_COUNT = 3


def read_refs(root: Path, refs: list[str]) -> dict[str, str]:
    """先に見るファイルの中身（Cmd の中の相対パス → 中身。長いものは切る）"""
    out: dict[str, str] = {}
    for rel in refs[:FILES_COUNT]:
        p = (root / rel).resolve()
        if root.resolve() not in p.parents or not p.is_file():
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out[rel] = text[:FILES_MAX] + ("\n（ここで切りました）" if len(text) > FILES_MAX else "")
    return out


# 上限（5時間・週）に当たったときの返事。英語のまま返ってくる。Claude と Codex の両方で使う
LIMIT_RE = re.compile(r"limit reached|hit your limit|usage limit|rate.?limit|out of (?:extra )?usage|上限に達", re.I)


def is_limit(res: Result) -> bool:
    text = " ".join([res.answer or "", *res.spoken])
    return bool(res.is_error and LIMIT_RE.search(text))


def work_dir(cfg: dict, where: str = "self") -> Path | None:
    """Codex が作業してよいフォルダ。cmd は Cmd のクローン（[codex] cmd = true のときだけ）"""
    if where == "cmd":
        if not cfg.get("codex", {}).get("cmd", True):
            return None
        d = Path(cfg["cmd_dir"]).expanduser()
        return d if d.is_dir() else None
    return self_dir(cfg)


def build_command(cfg: dict, where: str = "self", read_only: bool = False, ops: set[str] | None = None,
                  images: list[str] | None = None) -> list[str]:
    c = cfg["codex"]
    me = work_dir(cfg, where)
    cmd = [c["bin"], "exec"]
    for img in images or []:
        # 写真（2026-12-22）。-i は値をいくつも取るので、ほかの旗の前に置く（最後の「-」を写真と取り違えないように）
        cmd += ["-i", str(img)]
    cmd += ["--skip-git-repo-check", "--color", "never", "--ephemeral",
           "-s", "read-only" if read_only else c.get("sandbox", "workspace-write")]
    if not c.get("user_config", False):
        # ~/.codex/config.toml を読まない（ほかの用途の既定モデルや MCP を持ち込まない。起動も速い）
        cmd.append("--ignore-user-config")
    if me:
        cmd += ["-C", str(me)]
    me_self = self_dir(cfg)
    if where == "cmd" and not read_only and me_self and me_self != me:
        cmd += ["--add-dir", str(me_self)]  # Cmd のほかに、Ray 自身のフォルダにも書き込める（自分を直す頼みのため）
    chat = chat_code_dir(cfg)
    if not read_only and chat and chat != me:
        cmd += ["--add-dir", str(chat)]  # チャットの画面（RayChat）も、Ray 自身の一部として直せる
    if where == "cmd" and not read_only:
        for d in extra_dirs(cfg):
            cmd += ["--add-dir", str(d)]  # 持ち主が許した PC のフォルダ（デスクトップ・ダウンロードなど）
    if c.get("model"):
        cmd += ["-m", c["model"]]
    if c.get("effort"):
        cmd += ["-c", f'model_reasoning_effort="{c["effort"]}"']
    if ops:
        from .pcops import codex_args
        cmd += codex_args(cfg, ops)[1]  # ブラウザの道具（その回だけ）
    return cmd + ["-"]  # 指示は標準入力から


# ---------------------------------------------------------------- Cmd に書いたものの確かめ

_TASK_RE = re.compile(r"^\s*- \[")
_TASK_OK = re.compile(r"^\s*- \[[ xX]\] \S")
_DATE_MARK_RE = re.compile(r"[📅🛫⏳✅]\ufe0f?")
_DATE_OK = re.compile(r"[📅🛫⏳✅]\ufe0f? \d{4}-\d{2}-\d{2}(?!\d)")


def bad_lines(lines: list[str]) -> list[str]:
    """MD Workstation が読めなくなる形の行（やることの形・日付の形）"""
    bad = []
    for ln in lines:
        if _TASK_RE.match(ln) and not _TASK_OK.match(ln):
            bad.append(ln)
        elif len(_DATE_MARK_RE.findall(ln)) != len(_DATE_OK.findall(ln)):
            bad.append(ln)
    return bad


def _git(root: Path, *args: str, run=subprocess.run) -> subprocess.CompletedProcess | None:
    try:
        # 日本語のファイル名を「\343\203…」に変えずにそのまま出させる
        return run(["git", "-c", "core.quotePath=false", *args], cwd=str(root), capture_output=True, text=True,
                   timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None


def changed(root: Path, run=subprocess.run) -> set[str]:
    """コミットされていない変更のあるファイル（Cmd の中の相対パス）"""
    r = _git(root, "status", "--porcelain=v1", "-z", "-uall", run=run)
    if not r or r.returncode != 0:
        return set()
    out, parts, i = set(), r.stdout.split("\0"), 0
    while i < len(parts):
        entry = parts[i]
        i += 1
        if len(entry) < 4:
            continue
        out.add(entry[3:])
        if entry[0] in "RC":
            i += 1  # 名前の変更は、元の名前が続く
    return out


def added_lines(root: Path, rel: str, run=subprocess.run) -> list[str]:
    """そのファイルで足された行（新しいファイルなら全部）"""
    r = _git(root, "diff", "--no-color", "-U0", "--", rel, run=run)
    if r and r.returncode == 0 and r.stdout:
        return [ln[1:] for ln in r.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    try:
        return (root / rel).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []


def undo(root: Path, rel: str, run=subprocess.run) -> None:
    """Codex の書き換えを元に戻す（新しいファイルは消す）"""
    r = _git(root, "ls-files", "--error-unmatch", "--", rel, run=run)
    if r and r.returncode == 0:
        _git(root, "checkout", "--", rel, run=run)
    else:
        try:
            (root / rel).unlink()
        except OSError:
            pass


def throw_away(root: Path, before: set[str], run=subprocess.run) -> None:
    """作業の前に無かった変更を、全部元に戻す（失敗・上限のとき）"""
    for rel in sorted(changed(root, run=run) - before):
        undo(root, rel, run=run)


IGNORED = (".aider",)  # Aider が作る自分用のファイル（.aider.tags.cache など）はコミットしない


def keep_changes(cfg: dict, root: Path, before: set[str], label: str, run=subprocess.run,
                 save=None) -> tuple[bool, str, list[str]]:
    """作業のあとに増えた変更の形を確かめ、よければそのファイルだけをコミットする。崩れていたら全部元に戻す
    返すのは（よかったか、だめだった理由、コミットしたファイル）"""
    new = sorted(r for r in changed(root, run=run) - before if not r.startswith(IGNORED))
    for rel in new:
        if rel.endswith(".md"):
            bad = bad_lines(added_lines(root, rel, run=run))
            if bad:
                for r in new:
                    undo(root, r, run=run)
                return False, f"{rel}：{bad[0][:60]}", []
    if save is None:
        from .actions import save
    for rel in new:
        save(cfg, root / rel, f"Ray（{label}）：{Path(rel).name}")
    return True, "", new


def commit_checked(cfg: dict, root: Path, before: set[str], label: str, run=subprocess.run,
                   save=None) -> tuple[list[str], list[str]]:
    """Claude の作業のあとに増えた変更のうち、形のよいファイルだけをコミットする（Claude は自分で git を使わない。2026-12-12）
    形が崩れたファイルは、持ち主の作業を消さないように、元に戻さずにコミットだけしない。返すのは（コミットした、崩れていた）"""
    new = sorted(r for r in changed(root, run=run) - before if not r.startswith(IGNORED))
    good, bad = [], []
    for rel in new:
        (bad if rel.endswith(".md") and bad_lines(added_lines(root, rel, run=run)) else good).append(rel)
    if save is None:
        from .actions import save
    for rel in good:
        save(cfg, root / rel, f"Ray（{label}）：{Path(rel).name}")
    return good, bad


class CodexBrain:
    def __init__(self, cfg: dict, popen=subprocess.Popen, run=subprocess.run, save=None, pull=None):
        self.cfg = cfg
        self.popen = popen
        self.run = run          # git（書いたファイルを見つける・元に戻す）
        self.save = save        # 書いたファイルをコミットする（actions.save）。テストで差し替える
        self.pull = pull        # 書く前に Cmd を最新にする（actions.pull_first）
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.limited = False    # 最後の失敗が上限だったか（local.py が見て、しばらく起こさない）
        self.wrote: list[str] = []  # 最後に Cmd に書いたファイル（ログ用）

    def ask(self, text: str, on_text: Callable[[str], None], history: list[tuple[str, str]] | None = None,
            where: str = "self", data: str = "", files: dict[str, str] | None = None,
            ops: set[str] | None = None, images: list[str] | None = None) -> Result:
        self.limited, self.wrote = False, []
        me = work_dir(self.cfg, where)
        if not me:  # 作業してよいフォルダが無い
            return Result(answer="", is_error=True, by="codex")
        lines = "\n".join(f"持ち主：{q}\nレイ：{a}" for q, a in (history or []))
        screen = ""
        if self.cfg.get("ui", {}).get("enabled", True):
            screen = "\n" + SCREEN_PROMPT  # Claude と同じ画面の決まり（2026-12-15：前は短い版で、筋トレのメニューなどを知らなかった）
        question = where == "cmd" and files is not None  # 読むだけの質問（Ray が先にファイルを読んで渡す）
        head = CODEX_CMD_ASK_PROMPT if question else CODEX_CMD_PROMPT if where == "cmd" else CODEX_PROMPT
        if where == "cmd" and not question and self_dir(self.cfg):
            head += CODEX_SELF_NOTE.format(dir=self_dir(self.cfg))
        if not question and chat_code_dir(self.cfg):
            head += CODEX_CHAT_NOTE.format(dir=chat_code_dir(self.cfg))
        if where == "cmd" and not question and extra_dirs(self.cfg):
            head += FILES_PROMPT.format(dirs="、".join(map(str, extra_dirs(self.cfg)))).lstrip("\n")
        if question:
            head += "".join(f"\n（レイが先に読んだファイル：{rel}）\n{body}\n" for rel, body in files.items()) or \
                "\n（レイが先に読んだファイルはありません。必要なものを探して読む）\n"
        if ops:
            from .pcops import codex_args
            head += codex_args(self.cfg, ops)[0]
        if data:
            head += f"\n持ち主の記録（レイが Cmd から読んだもの。これを元に答える。数は書いてあるものをそのまま使う）：\n{data}\n"
        if not (question and files):
            # フォルダ・再起動・テストの流し方（探す往復を省く）。読むだけの質問で、Ray が先にファイルを読んで渡したときは要らない
            # （探さないので。送る量を減らして出だしを速くする 2026-12-21）
            head += cheatsheet.text(self.cfg)
        prompt = head + screen + (f"\n（ここまでのやり取り）\n{lines}\n" if lines else "") + f"\n（今の頼み）\n{text}\n"
        before: set[str] = set()
        if where == "cmd" and not question:  # 読むだけの質問では、最新にする（git pull）往復も省く
            if self.pull is None:
                from .actions import pull_first
                self.pull = pull_first
            self.pull(me)
            before = changed(me, run=self.run)
        started = time.monotonic()
        progress.step("Codex に頼みました" + ("（ファイルを見て作業します。終わるまで途中は見えません）" if where == "cmd" else ""))
        try:
            proc = self.popen(build_command(self.cfg, where, read_only=question, ops=ops, images=images), cwd=str(me),
                              env=clean_env(), text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except OSError as e:
            return Result(answer=f"コーデックスを起動できませんでした。{e}", is_error=True, by="codex")
        with self.lock:
            self.proc = proc
        timer = threading.Timer(self.cfg["codex"]["timeout"], proc.kill)
        timer.start()
        try:
            out, err = proc.communicate(prompt)
        finally:
            timer.cancel()
            with self.lock:
                self.proc = None
        answer = (out or "").strip()
        usage = {"prompt_chars": len(prompt), "wall_ms": int((time.monotonic() - started) * 1000)}
        m = re.search(r"tokens used\s*\n\s*([\d,]+)", err or "")
        if m:
            usage["tokens"] = int(m.group(1).replace(",", ""))
        if proc.returncode != 0 or not answer:
            last = next((ln for ln in reversed((err or "").splitlines()) if "ERROR" in ln), "")
            self.limited = bool(LIMIT_RE.search(f"{err or ''}\n{out or ''}"))
            print(f"Codex が答えませんでした（{proc.returncode}{'・上限' if self.limited else ''}）：{last[:120]}")
            if where == "cmd":
                self._throw_away(me, before)
            return Result(answer="", is_error=True, by="codex", usage=usage)
        if where == "cmd":
            ok, why = self._keep(me, before)
            if not ok:
                print(f"Codex の書き込みの形が崩れていたので、元に戻して Claude に回します：{why}")
                usage["rejected"] = why
                return Result(answer="", is_error=True, by="codex", usage=usage)
            if self.wrote:
                usage["wrote"] = list(self.wrote)
        on_text(answer)
        return Result(answer=answer, spoken=[answer], by="codex", usage=usage)

    def _throw_away(self, root: Path, before: set[str]) -> None:
        throw_away(root, before, run=self.run)

    def _keep(self, root: Path, before: set[str]) -> tuple[bool, str]:
        ok, why, self.wrote = keep_changes(self.cfg, root, before, "Codex", run=self.run, save=self.save)
        return ok, why

    def cancel(self) -> None:
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.kill()
