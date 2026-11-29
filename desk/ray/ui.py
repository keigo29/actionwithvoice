"""状態表示：光る円の HTML 1枚と、状態を流す SSE（http://localhost:8765）

POST /notify：n8n などから Ray に話させる（[notify]）。JSON で {"text": "…", "title": "…"}。
text は Claude の返事と同じ形で、「@画面 種類 {JSON}」の行も使える。
合言葉（X-Ray-Token か Authorization: Bearer）が合うときだけ受け付ける。
ブラウザのページから勝手に送られないよう、Content-Type が application/json のものだけ受ける
"""

from __future__ import annotations

import hashlib
import base64
import binascii
import hmac
import json
import queue
import re
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from . import shots

PAGE = Path(__file__).resolve().parent / "ui" / "index.html"
FONTS = Path(__file__).resolve().parent / "ui" / "fonts"
VENDOR = Path(__file__).resolve().parent / "ui" / "vendor"  # Workstation から写した図を描く部分（ray/wsdiagram.py）
FONT_TYPES = {".otf": "font/otf", ".ttf": "font/ttf", ".woff": "font/woff", ".woff2": "font/woff2"}
IMAGE_DIR = Path(__file__).resolve().parent / "uploads"
IMAGE_TYPES = {"image/png": (".png", b"\x89PNG\r\n\x1a\n"), "image/jpeg": (".jpg", b"\xff\xd8\xff"),
               "image/webp": (".webp", b"RIFF")}


# 画面から届く位置。小数2桁（およそ1キロ）まで粗くしてから、答える側・検索・記録に渡す
_COORD_RE = re.compile(r"((?:緯度|経度)\s*)([-+]?\d+\.\d+(?:[eE][-+]?\d+)?)")


def coarse_location(text: str) -> str:
    return _COORD_RE.sub(lambda m: f"{m[1]}{float(m[2]):.2f}", text)


class StateHub:
    def __init__(self):
        self.state = {"state": "idle", "text": "", "question": "", "answer": "", "scene": None, "zoom": False}
        self.listeners: list[queue.Queue] = []
        self.lock = threading.Lock()

    def set(self, **kw) -> None:
        with self.lock:
            self.state.update(kw)
            snap = dict(self.state)
            for q in list(self.listeners):
                q.put(snap)

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self.lock:
            self.listeners.append(q)
            q.put(dict(self.state))
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self.lock:
            if q in self.listeners:
                self.listeners.remove(q)


def check_notify(headers, body: bytes, token: str, max_bytes: int = 65536) -> tuple[int, dict]:
    """受け取った知らせを確かめる。(HTTP の番号, 中身 か エラー)"""
    if not token:
        return 403, {"error": "config.toml の [notify] token が空です"}
    given = headers.get("X-Ray-Token") or ""
    auth = headers.get("Authorization") or ""
    if not given and auth.lower().startswith("bearer "):
        given = auth[7:].strip()
    if not hmac.compare_digest(given.encode(), token.encode()):
        return 401, {"error": "合言葉が違います"}
    if not (headers.get("Content-Type") or "").lower().startswith("application/json"):
        return 415, {"error": "Content-Type は application/json にしてください"}
    if len(body) > max_bytes:
        return 413, {"error": f"{max_bytes} バイトまでです"}
    try:
        d = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 400, {"error": "JSON が読めません"}
    if not isinstance(d, dict) or not str(d.get("text") or "").strip():
        return 400, {"error": "text が空です"}
    return 202, {"text": str(d["text"]).strip(), "title": str(d.get("title") or "").strip()}


COOKIE = "ray_session"
LOGIN_PAGE = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"><title>Ray</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0d12;color:#e8eaf0;font-family:-apple-system,"Hiragino Sans",sans-serif}
form{display:grid;gap:14px;width:min(320px,86vw)}input,button{font-size:17px;padding:12px 14px;border-radius:10px;border:1px solid #283044;background:#141821;color:inherit}
button{background:#ff6a1a;border:0;color:#000;font-weight:700}p{color:#ff5a5a;margin:0}</style></head>
<body><form method="post" action="/login"><b>Ray</b>%s<input type="password" name="token" placeholder="合言葉" autocomplete="current-password" required>
<button>ひらく</button></form></body></html>"""


def session_value(token: str) -> str:
    """ログインの印（cookie の中身）。合言葉そのものは入れない"""
    return hmac.new(token.encode(), b"ray-remote-v1", hashlib.sha256).hexdigest()


def cookies(headers) -> dict:
    out = {}
    for part in (headers.get("Cookie") or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def serve(hub: StateHub, port: int, on_notify: Callable[[str, str], int] | None = None,
          notify_cfg: dict | None = None, host: str = "127.0.0.1", notify_only: bool = False,
          remote: dict | None = None, local: dict | None = None) -> ThreadingHTTPServer:
    """状態の画面と知らせの受け口。notify_only なら POST /notify だけ受ける（Mac の外に開くとき用）

    remote（サーバーの Ray。iPhone から使う）：{"token", "ask"(文), "stop"()}。
    画面も含めて、合言葉でログインした人だけに見せる。POST /api/ask {"text"} で頼み、POST /api/stop で止める
    local（机の Ray の入力欄）：{"ask"(文), "stop"(), "restart"(), "quit"(), "log"(番号)}。この Mac の画面からだけ受ける
    （restart・quit は Ray の再起動と停止。サーバーの Ray では受けない）
    """
    notify_cfg =notify_cfg or {}
    want = session_value(remote["token"]) if remote else ""
    boot = secrets.token_hex(8)  # 起動ごとの印。画面が、起動し直したことを見分ける

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, code: int, d: dict) -> None:
            body = json.dumps(d, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authed(self) -> bool:
            return not remote or hmac.compare_digest(cookies(self.headers).get(COOKIE, ""), want)

        def _html(self, code: int, body: bytes, extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _remote_post(self, path: str) -> None:
            body = self._body()
            if path == "/login":
                given = urllib.parse.parse_qs(body.decode("utf-8", "replace")).get("token", [""])[0]
                if not hmac.compare_digest(given.encode(), remote["token"].encode()):
                    time.sleep(1)  # 総当たりを遅くする
                    self._html(401, (LOGIN_PAGE % "<p>合言葉が違います</p>").encode())
                    return
                self.send_response(303)
                self.send_header("Location", "/")
                self.send_header("Set-Cookie", f"{COOKIE}={want}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            # ほかのサイトのページから勝手に頼まれないよう、cookie（SameSite）に加えて、決まったヘッダーも求める
            if not self._authed() or self.headers.get("X-Ray") != "1":
                self._json(401, {"error": "ログインしてください"})
                return
            self._command(path, remote, body)

        def _from_screen(self) -> bool:
            # ほかのサイトから勝手に使われないよう、あて先が localhost で、決まったヘッダーがあるものだけ受ける
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if host in ("localhost", "127.0.0.1") and self.headers.get("X-Ray") == "1":
                return True
            self._json(403, {"error": "この Mac の画面からだけ使えます"})
            return False

        def _local_post(self, path: str) -> None:
            if not self._from_screen():
                return
            self._command(path, local, self._body())

        def _body(self) -> bytes:
            limit = 12 * 1024 * 1024 if self.path.split("?", 1)[0] == "/api/image" else 65536
            n = min(int(self.headers.get("Content-Length") or 0), limit)
            return self.rfile.read(n) if n > 0 else b""

        def _command(self, path: str, to: dict, body: bytes) -> None:
            if path == "/api/stop":
                to["stop"]()
                self._json(202, {"ok": True})
                return
            if path in ("/api/restart", "/api/quit"):
                act = to.get(path.rsplit("/", 1)[1])
                if not act:
                    self._json(404, {"error": "使えません"})
                    return
                self._json(202, {"ok": True})
                act()
                return
            if path == "/api/image":
                try:
                    data = json.loads(body.decode("utf-8"))
                    header, encoded = str(data["data"]).split(",", 1)
                    mime = header[5:].split(";", 1)[0]
                    ext, signature = IMAGE_TYPES[mime]
                    raw = base64.b64decode(encoded, validate=True)
                except (ValueError, KeyError, TypeError, UnicodeDecodeError, binascii.Error):
                    self._json(400, {"error": "画像形式を確認してください"})
                    return
                if not raw or len(raw) > 8 * 1024 * 1024 or not raw.startswith(signature):
                    self._json(400, {"error": "画像は八メガバイト以下で選んでください"})
                    return
                if mime == "image/webp" and raw[8:12] != b"WEBP":
                    self._json(400, {"error": "画像形式を確認してください"})
                    return
                IMAGE_DIR.mkdir(parents=True, exist_ok=True)
                path = IMAGE_DIR / f"{secrets.token_hex(16)}{ext}"
                path.write_bytes(raw)
                self._json(202, {"ok": True, "path": str(path)})
                return
            try:
                text = str(json.loads(body.decode("utf-8")).get("text") or "").strip()
            except (UnicodeDecodeError, ValueError, AttributeError):
                text = ""
            if not text:
                self._json(400, {"error": "text が空です"})
                return
            to["ask"](coarse_location(text)[:2000])
            self._json(202, {"ok": True})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if local and not remote and path in ("/api/ask", "/api/stop", "/api/image", "/api/restart", "/api/quit"):
                self._local_post(path)
                return
            if remote and path in ("/login", "/api/ask", "/api/stop", "/api/image"):
                self._remote_post(path)
                return
            if path != "/notify" or not on_notify:
                self.send_error(404)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            limit = int(notify_cfg.get("max_bytes", 65536))
            body = self.rfile.read(min(n, limit + 1)) if n > 0 else b""
            code, d = check_notify(self.headers, body, notify_cfg.get("token", ""), limit)
            if code != 202:
                self._json(code, d)
                return
            self._json(202, {"ok": True, "queued": on_notify(d["text"], d["title"])})

        def do_GET(self):
            path = self.path.split("?", 1)[0]
            if notify_only:  # 画面には会話の中身が出るので、外からは見せない
                self.send_error(404)
            elif remote and path == "/login":
                self._html(200, (LOGIN_PAGE % "").encode())
            elif remote and not self._authed() and not path.startswith("/fonts/"):
                if path == "/":
                    self._html(303, b"", {"Location": "/login"})
                else:
                    self.send_error(401)
            elif path == "/":  # 「/?theme=blueprint」のように見た目を選べる
                body = PAGE.read_bytes()
                if remote:  # iPhone から使う画面（話すボタン・iPhone で読み上げ）にする
                    body = body.replace(b"</head>", b"<script>window.RAY_REMOTE = true;</script>\n</head>", 1)
                elif local:  # 机の Ray：書いて頼む入力欄を出す
                    body = body.replace(b"</head>", f'<script>window.RAY_TYPING = true; window.RAY_BOOT = "{boot}";</script>\n</head>'.encode(), 1)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/log" and local and not remote and "log" in local:  # 会話ログ（机の Ray だけ）
                if self._from_screen():
                    after = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("after", ["0"])[0]
                    self._json(200, {"boot": boot, **local["log"](int(after) if after.isdecimal() else 0)})
            elif self.path == "/events":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                q = hub.subscribe()
                try:
                    while True:
                        try:
                            snap = q.get(timeout=15)
                            self.wfile.write(f"data: {json.dumps(snap, ensure_ascii=False)}\n\n".encode())
                        except queue.Empty:
                            self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                finally:
                    hub.unsubscribe(q)
            elif self.path.startswith("/fonts/"):
                name = self.path[len("/fonts/"):]
                f = FONTS / name
                kind = FONT_TYPES.get(Path(name).suffix.lower())
                if "/" in name or ".." in name or not kind or not f.exists():
                    self.send_error(404)
                    return
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/vendor/"):
                name = self.path[len("/vendor/"):].split("?", 1)[0]
                f = VENDOR / name
                if "/" in name or ".." in name or not name.endswith(".js") or not f.exists():
                    self.send_error(404)
                    return
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=86400")  # Mermaid は大きいので、毎回は送らない
                self.end_headers()
                self.wfile.write(body)
            elif self.path.startswith("/shot/"):
                name = self.path[len("/shot/"):]
                f = shots.SHOT_DIR / name
                if "/" in name or ".." in name or not name.endswith(".png") or not f.exists():
                    self.send_error(404)
                    return
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
