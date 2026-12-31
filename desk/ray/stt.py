"""音声入力：手元の Whisper（mlx-whisper か whisper.cpp）で文字にする。無料・オフライン"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import threading
from pathlib import Path

_LOCK = threading.Lock()  # 下準備と最初の聞き取りが重なっても、モデルは1つずつ使う

# 無音や雑音のときに Whisper が出しがちな決まり文句
HALLUCINATIONS = [
    "ご視聴ありがとうございました", "ご清聴ありがとうございました", "チャンネル登録",
    "お疲れ様でした", "字幕", "おやすみなさい",
]


# ヒントの言葉（家計）に引っぱられた聞き違いを直す。「近くの家計ラーメン」が家計の話として Codex に回った（2026-12-21）
FIXES = [(re.compile(r"家計(?=ラーメン|ラメン|らーめん)"), "家系"),
         (re.compile(r"寿司だ(?=を|で遊|の?(?:サイト|ゲーム|ページ))"), "寿司打")]  # タイピングのゲーム（2026-12-26）


def fix_words(text: str) -> str:
    """聞き違い・変換の間違いを直す（書いて頼んだ文にも使う）"""
    for pat, good in FIXES:
        text = pat.sub(good, text)
    return text


def clean_transcript(text: str) -> str:
    text = fix_words(text)
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", "", text)  # [音楽] (拍手) など
    text = re.sub(r"\s+", " ", text).strip()
    bare = re.sub(r"[。、！？!?.\s]", "", text)
    if not bare:
        return ""
    if any(bare == re.sub(r"[。、！？!?.\s]", "", h) for h in HALLUCINATIONS):
        return ""
    return text


def _bare(text: str) -> str:
    return re.sub(r"[。、！？!?.,\s]", "", text)


ECHO_WORDS = 4  # ヒントの言葉がこれだけ並んだら、ヒントの読み上げとみなす（人はふつう、こんなに並べて言わない）


def echoes_prompt(text: str, prompt: str) -> bool:
    """ヒントの言葉をそのまま返しただけか（無音のとき Whisper はヒントを読み上げがち）。1語だけなら本当の発話として残す
    ヒントの一部が崩れて混ざったもの（「ファンスコード、コミット、プッシュ、筋トレ、家計」）も、言葉が4つ以上並べば捨てる
    （2026-12-21：これが Codex に回って9秒使っていた）"""
    t = _bare(text)
    if not prompt or not t:
        return False
    if len(t) >= 8 and t in _bare(prompt):
        return True
    words = {w for w in (_bare(x) for x in re.split(r"[、,]", prompt)) if len(w) >= 2}
    # 長い言葉から数える（「クロードコード」を「クロード」とも数えない）
    hits, rest = 0, t
    for w in sorted(words, key=len, reverse=True):
        if w in rest:
            hits += 1
            rest = rest.replace(w, "")
    return hits >= ECHO_WORDS


def parrots(text: str, prompt: str) -> bool:
    """文字起こしが、ほとんどヒントの言葉だけか（「クロード、クロード、…」「ジェミニ、ソースコード、…」）"""
    t = _bare(text)
    rest = t
    for w in sorted({_bare(x) for x in re.split(r"[、,]", prompt or "")} - {""}, key=len, reverse=True):
        rest = rest.replace(w, "")
    return len(t) >= 8 and len(rest) <= max(3, len(t) // 5)


def unsure(segments: list[dict], s: dict) -> bool:
    """Whisper が自信を持てなかった（雑音・聞き取れない声）。全部の区切りが怪しいときだけ True
    「撃烈」「コ lease パ downloadedろ」のような雑音の文字起こしを、頭脳に渡さない（2026-12-21）"""
    if not segments or not s.get("drop_unsure", True):
        return False
    # -1.0 だと「OKで」「オーケーで」のような短い本物の声（-1.04〜-1.13）まで捨てた。崩れた繰り返しは圧縮率で捨てる（2026-12-21 に録音で確かめた）
    low = s.get("min_logprob", -1.2)
    quiet = s.get("no_speech", 0.6)

    def bad(g: dict) -> bool:
        lp = g.get("avg_logprob", 0.0)
        return lp < low or (g.get("no_speech_prob", 0.0) > quiet and lp < low / 2) or g.get("compression_ratio", 0.0) > 2.4
    return all(bad(g) for g in segments)


def lone_number(text: str) -> str:
    """同じ1けたの数字だけのくり返し（「4、4、4、…」）なら、その数字。短い「4」と答えた声で起きる（2026-12-30：気分の答えを捨てていた）
    言葉のくり返し（「クロード、クロード、…」）は雑音なので拾わない"""
    t = _bare(text)
    return t[0] if len(t) >= 3 and len(set(t)) == 1 and t[0] in "0123456789" else ""


def pick_engine(cfg: dict) -> str:
    engine = cfg["stt"]["engine"]
    if engine != "auto":
        return engine
    if importlib.util.find_spec("mlx_whisper"):
        return "mlx"
    if shutil.which(cfg["stt"]["whisper_cpp_bin"]):
        return "whisper_cpp"
    raise RuntimeError("音声入力のエンジンがありません（mlx-whisper か whisper.cpp を入れてください。README 参照）")


def transcribe(wav_path: str | Path, cfg: dict, run=subprocess.run) -> str:
    s = cfg["stt"]
    engine = pick_engine(cfg)
    if engine == "mlx":
        import mlx_whisper  # Apple Silicon 用

        with _LOCK:
            # 温度を 0 だけにする：既定（0〜1.0 の6段）だと、雑音のとき自信が出るまで最大6回解き直し、7〜13秒かかっていた。
            # 前の区切りの文を次のヒントにしない：雑音で同じ言葉を繰り返すのを防ぐ（2026-12-21）
            def hear(prompt):
                return mlx_whisper.transcribe(str(wav_path), path_or_hf_repo=s["mlx_model"], language=s["language"],
                                              initial_prompt=prompt, temperature=s.get("temperature", 0.0),
                                              condition_on_previous_text=False)
            out = hear(s.get("prompt") or None)
            # 本物の声でも、ヒントの読み上げに化けることがある（2026-12-31：録音の「レイ、起きて」で確かめた）。ヒントなしで聞き直す
            text, hint = out.get("text", ""), s.get("prompt", "")
            if echoes_prompt(text, hint) or (parrots(text, hint) and unsure(out.get("segments") or [], s)):
                print("（ヒントの言葉のくり返しになったので、ヒントなしで聞き直します）")
                out = hear(None)
        if unsure(out.get("segments") or [], s):
            number = lone_number(out.get("text", ""))
            if number:
                return number
            print(f"（聞き取りに自信がないので捨てました：{out.get('text', '').strip()[:30]}）")
            return ""
        return _drop_echo(clean_transcript(out.get("text", "")), s)
    if engine == "whisper_cpp":
        p = run(
            [s["whisper_cpp_bin"], "-m", s["whisper_cpp_model"], "-l", s["language"], "-nt", "-np", "-f", str(wav_path)]
            + (["--prompt", s["prompt"]] if s.get("prompt") else []),
            capture_output=True, text=True, check=False,
        )
        if p.returncode != 0:
            raise RuntimeError(f"whisper.cpp が失敗しました：{p.stderr.strip()[-200:]}")
        return _drop_echo(clean_transcript(p.stdout), s)
    raise RuntimeError(f"知らない音声入力エンジンです：{engine}")


def _drop_echo(text: str, s: dict) -> str:
    return "" if echoes_prompt(text, s.get("prompt", "")) else text


def warm(cfg: dict, transcribe_fn=None) -> None:
    """起動したら、無音を一度文字にしてモデルを読み込んでおく（最初の1回の聞き取りが8秒かかっていた）"""
    import tempfile

    from .audio import RATE, save_wav

    try:
        with tempfile.TemporaryDirectory() as d:
            wav = save_wav(Path(d) / "warm.wav", b"\x00\x00" * (RATE // 2))
            (transcribe_fn or transcribe)(wav, cfg)
    except Exception as e:  # 読み込めなくても、最初の聞き取りで読み込むだけ
        print(f"聞き取りの下準備ができませんでした：{e}")
