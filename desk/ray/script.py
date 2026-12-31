"""ノートに書いた台本を、そのままプレゼンにして話す（AI を使わない。すぐ始まり、書いてあること以外は言わない）

台本のあるノートの形（Cmd の Notes/・Projects/・Design/）：

    ---
    yobikata: [cmdの仕組み, cmdの構成]     ← 何と聞かれたら話すか。ノートの題は書かなくてよい
    ---
    ## 台本
    @画面 text {"title":"…","body":"…"}     ← 1場面。中身は1行の JSON
    話す文。                                ← 1行に1つ
    話す文。

「手短に」なら1つ目の場面だけ。中身は持ち主のノートなので、このリポジトリ（公開）には書かない。
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from .route import BRIEF_ASK_RE, WRITE_CMD_RE, brief_ask

FOLDERS = ("Notes", "Projects", "Design")
_HEAD_RE = re.compile(r"^##[ \t]*台本[ \t]*$", re.M)
_YOBI_RE = re.compile(r"^yobikata:[ \t]*\[(.*?)\][ \t]*$", re.M)
# 「〇〇について解説して」の〇〇の後ろ
_ASK = (r"(?:(?:に?ついて|つて|を|の(?:こと|話|説明|解説)(?:を)?)?(?:詳しく|くわしく|分かりやすく|わかりやすく)?"
        r"(?:教えて|説明して|解説して|紹介して|プレゼンして|話して|聞かせて|説明|解説)(?:ください|くれる|ほしい|もらえる|よ|ね)?"
        r"|に?ついて|とは(?:何|なに)?(?:ですか)?|って(?:何|なに|どんな(?:もの|仕組み)|どういう(?:もの|仕組み))?(?:ですか|なの)?|は(?:何|なに|どうなってる(?:の)?)?)")
_ASK_RE = re.compile(r"^(?:ねえ|ねぇ|えっと|じゃあ|では)?(?P<n>.+?)" + _ASK + r"$")
_PRAISE_RE = re.compile(r"(?:画期的|革新的|斬新|便利|基本的|全体的)な|(?:すごい|凄い|面白い|おもしろい|新しい)|(?:全体|基本)の")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s).lower()
    s = s.replace("しくみ", "仕組み").replace("コマンド", "cmd").replace("コンプリートマークダウン", "cmd")
    return re.sub(r"[\W_]|の", "", _PRAISE_RE.sub("", s))


def asked(text: str) -> str:
    """解説の頼みなら、何の解説か（そろえた形）。そうでなければ空"""
    if WRITE_CMD_RE.search(text):
        return ""
    t = re.sub(r"[。？！?!、,\s]+", "", BRIEF_ASK_RE.sub("", unicodedata.normalize("NFKC", text)))
    m = _ASK_RE.match(t)
    return _norm(m["n"]) if m else ""


def parse(body: str) -> list[tuple[str, list[str]]]:
    """台本 → [(画面の指示の行, 話す文)]。JSON の読めない場面は、画面なしで話す文だけにする"""
    scenes: list[tuple[str, list[str]]] = []
    for raw in re.sub(r"<!--.*?-->", "", body, flags=re.S).splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("@画面"):
            brace = line.find("{")
            try:
                json.loads(line[brace:])
            except ValueError:
                print(f"（台本の画面の指示が読めませんでした：{line[:40]}）")
                line = ""
            scenes.append((line, []))
        elif scenes:
            scenes[-1][1].append(line)
    return [(line, said) for line, said in scenes if said]


def find(root: Path, text: str) -> list[tuple[str, list[str]]]:
    """聞かれたことの台本。無ければ空（いつもの振り分けへ）"""
    want = asked(text)
    if not want:
        return []
    for folder in FOLDERS:
        for p in sorted((root / folder).glob("*.md")):
            try:
                body = p.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            head = _HEAD_RE.search(body)
            if not head:
                continue
            names = [p.stem]
            if m := _YOBI_RE.search(body[: head.start()]):
                names += [n.strip().strip("\"'") for n in m[1].split(",")]
            if want not in {_norm(n) for n in names if n}:
                continue
            script = re.split(r"^#{1,2}[ \t]", body[head.end():], maxsplit=1, flags=re.M)[0]
            scenes = parse(script)
            return scenes[:1] if brief_ask(text) else scenes
    return []
