"""動画の URL（リール・ショート動画など）の音声を、Mac の Whisper で文字にする（2026-12-22）

Instagram のリールは説明文が短く（「主人公を演じろ。」だけ）、中身は話している言葉にあった。
画面を撮ってテロップを読む方法では一部しか拾えず、60秒かかった。
yt-dlp で音声だけを取り出し（ログインなしで4秒）、Ray の聞き取りと同じ Whisper で文字にする（7秒）。
音声も文字もこの Mac の中だけで扱う。取り出した音声は文字にしたら消す。
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path

# 音声を取り出す動画の URL
VIDEO_URL_RE = re.compile(
    r"https?://(?:[\w-]+\.)*(?:instagram\.com/(?:[\w.]+/)?(?:reels?|tv|p)/[\w-]+"
    r"|tiktok\.com/\S+|youtube\.com/shorts/[\w-]+|youtu\.be/[\w-]+|(?:x|twitter)\.com/\w+/status/\d+"
    r"|threads\.(?:net|com)/\S+|facebook\.com/(?:reel|watch)\S*|fb\.watch/\S+)", re.I)
MAX_SEC = 15 * 60  # 長い動画は文字にしない（待たせすぎる）
_cache: dict[str, dict] = {}


def video_url(text: str) -> str:
    m = VIDEO_URL_RE.search(text or "")
    return m.group(0).rstrip("）)」。、") if m else ""


def transcript(cfg: dict, url: str, ydl=None, transcribe=None) -> dict | None:
    """{"text", "uploader", "title", "description", "duration"}。取り出せなければ None"""
    if not cfg.get("reel", {}).get("enabled", True) or not url:
        return None
    if url in _cache:
        return _cache[url]
    tmp = Path(tempfile.mkdtemp(prefix="ray-reel-"))
    try:
        if ydl is None:
            import yt_dlp
            ydl = yt_dlp.YoutubeDL
        opts = {"quiet": True, "no_warnings": True, "format": "ba/b", "outtmpl": str(tmp / "a.%(ext)s"),
                "noplaylist": True, "socket_timeout": 20,
                "match_filter": lambda info, *a, **k: "長すぎる" if (info.get("duration") or 0) > MAX_SEC else None}
        with ydl(opts) as y:
            info = y.extract_info(url, download=True) or {}
        files = [p for p in tmp.iterdir() if p.is_file()]
        if not files:
            return None
        if transcribe is None:
            import mlx_whisper
            s = cfg.get("stt", {})
            transcribe = lambda p: mlx_whisper.transcribe(  # noqa: E731
                p, path_or_hf_repo=s.get("mlx_model", "mlx-community/whisper-large-v3-turbo"),
                language=s.get("language", "ja"), condition_on_previous_text=False)["text"]
        text = (transcribe(str(files[0])) or "").strip()
        out = {"text": text, "uploader": str(info.get("uploader") or info.get("channel") or ""),
               "title": str(info.get("title") or ""), "description": str(info.get("description") or "")[:2000],
               "duration": info.get("duration") or 0}
        _cache[url] = out
        return out
    except Exception as e:  # noqa: BLE001 取り出せなければ、ブラウザで読む方法に任せる
        print(f"動画の音声を文字にできませんでした：{type(e).__name__}: {str(e)[:120]}")
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def note(t: dict) -> str:
    """Codex・Claude に渡す文"""
    lines = ["（レイが、この動画の音声を Mac の Whisper で文字にしたもの。聞き間違いがありうる。"
             "ブラウザで画面を撮る手順（2・3）は要らない。これと説明文から中身をつかむ）"]
    for k, name in (("uploader", "投稿者"), ("title", "題"), ("description", "説明文")):
        if t.get(k):
            lines.append(f"{name}：{t[k]}")
    lines.append(f"話していること：{t['text'] or '（話し声なし）'}")
    return "\n".join(lines)
