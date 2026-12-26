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

from . import guard, outbox, shots

PAGE = Path(__file__).resolve().parent / "ui" / "index.html"
# チャットの Ray（RayChat リポジトリ。同じ頭・同じ会話を、文字で使う画面）は、[ui] chat_dir のクローンから出す
CHAT_FILES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
              ".svg": "image/svg+xml", ".png": "image/png", ".json": "application/json"}
FONTS = Path(__file__).resolve().parent / "ui" / "fonts"
VENDOR = Path(__file__).resolve().parent / "ui" / "vendor"  # Workstation から写した図を描く部分（ray/wsdiagram.py）
FONT_TYPES = {".otf": "font/otf", ".ttf": "font/ttf", ".woff": "font/woff", ".woff2": "font/woff2"}
IMAGE_DIR = Path(__file__).resolve().parent / "uploads"
LOCATION_MAX = 4 * 1024 * 1024  # 日記の位置（Overland）の1回の大きさ
IMAGE_TYPES = {"image/png": (".png", b"\x89PNG\r\n\x1a\n"), "image/jpeg": (".jpg", b"\xff\xd8\xff"),
               "image/webp": (".webp", b"RIFF")}


# 画面から届く位置。小数2桁（およそ1キロ）まで粗くしてから、答える側・検索・記録に渡す
_COORD_RE = re.compile(r"((?:緯度|経度)\s*)([-+]?\d+\.\d+(?:[eE][-+]?\d+)?)")


def coarse_location(text: str) -> str:
    return _COORD_RE.sub(lambda m: f"{m[1]}{float(m[2]):.2f}", text)


def page_version() -> str:
    """画面（index.html）の版。Ray を起動し直して画面が変わっていたら、開いている画面が自分で読み込み直す
    （つなぎ直すだけだと古い画面のまま動き、ノートの Markdown が描かれなかった）"""
    import hashlib
    try:
        return hashlib.sha1((Path(__file__).resolve().parent / "ui" / "index.html").read_bytes()).hexdigest()[:12]
    except OSError:
        return ""


class StateHub:
    def __init__(self):
        self.state = {"state": "idle", "text": "", "question": "", "answer": "", "scene": None, "zoom": False,
                      "page": page_version()}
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
# ホーム画面に追加したとき、ブラウザの枠を出さず、アプリとして開くための決まり（ログイン前にも読まれる。秘密は入れない）
APP_HEAD = """<link rel="manifest" href="/manifest.webmanifest"><link rel="apple-touch-icon" href="/icon-180.png?v=2">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Ray"><meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="theme-color" content="#e8eef0">
"""
MANIFEST = {"name": "Ray", "short_name": "Ray", "id": "/", "start_url": "/", "scope": "/", "display": "standalone",
            "background_color": "#e8eef0", "theme_color": "#e8eef0", "lang": "ja",
            "icons": [{"src": f"/icon-{n}.png?v=2", "sizes": f"{n}x{n}", "type": "image/png"} for n in (180, 512)]}
# チャットの Ray も、ホーム画面に別のアプリとして置けるようにする（声の Ray と、アイコンは同じ・名前と開く画面が違う）
# アイコンは RayChat のもの（/chat/icon-*.png。無ければ Ray のアイコン）。ダークのときは上の帯も暗くする
CHAT_HEAD = (APP_HEAD.replace("/manifest.webmanifest", "/chat.webmanifest")
             .replace('href="/icon-180.png?v=2"', 'href="/chat/icon-180.png?v=3"')
             .replace('content="Ray"', 'content="Ray チャット"')
             .replace('<meta name="theme-color" content="#e8eef0">',
                      '<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f3f4f5">'
                      '<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#0b0b0c">'))
CHAT_MANIFEST = {**MANIFEST, "name": "Ray チャット", "short_name": "Ray チャット", "id": "/chat", "start_url": "/chat",
                 "background_color": "#f3f4f5", "theme_color": "#f3f4f5",
                 "icons": [{"src": f"/chat/icon-{n}.png?v=3", "sizes": f"{n}x{n}", "type": "image/png", "purpose": "any"}
                           for n in (180, 192, 512)]}
CHAT_ICON_RE = re.compile(r"icon-(\d+)\.png")
CHAT_ID_RE = re.compile(r"[a-f0-9]{16}")
APP_FILES = ("/manifest.webmanifest", "/chat.webmanifest", "/icon-180.png", "/icon-512.png")
LOGIN_PAGE = """<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover"><title>Ray</title>
""" + APP_HEAD + """<style>body{margin:0;min-height:100dvh;display:grid;place-items:center;background:#e8eef0;color:#1d2a2f;font-family:-apple-system,"Hiragino Sans",sans-serif}
form{display:grid;gap:16px;width:min(320px,86vw)}input,button{font-size:16px;padding:12px 16px;border-radius:12px;border:1px solid #56676d;background:#fbfcfc;color:inherit}
button{background:#1d2a2f;border:0;color:#fff}p{color:#b8433a;margin:0}b{font-size:20px;font-weight:400}</style></head>
<body><form method="post" action="/login"><b>Ray</b><div id="msg">%s</div><input type="password" name="token" placeholder="合言葉" autocomplete="current-password" required>
<button>ひらく</button></form>
<script>
// ページを移らずにログインして、同じアドレスのまま開き直す（移ると、ホーム画面のアプリで Safari の枠が出ることがある）
document.forms[0].addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    const r = await fetch("/login", { method: "POST", credentials: "same-origin", body: new URLSearchParams(new FormData(e.target)) });
    if (r.ok) { location.reload(); return; }
    document.getElementById("msg").innerHTML = "<p>合言葉が違います</p>";
  } catch (x) { document.getElementById("msg").innerHTML = "<p>つながりません。Tailscale を確かめてください</p>"; }
});
</script></body></html>"""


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
          remote: dict | None = None, local: dict | None = None, vision=None,
          chat: Path | str | None = None) -> ThreadingHTTPServer:
    """状態の画面と知らせの受け口。notify_only なら POST /notify だけ受ける（Mac の外に開くとき用）

    remote（サーバーの Ray。iPhone から使う）：{"token", "ask"(文), "stop"()}。
    画面も含めて、合言葉でログインした人だけに見せる。POST /api/ask {"text"} で頼み、POST /api/stop で止める
    chat：RayChat（チャットの Ray）のクローンの場所。/chat で出す。無ければ出さない
    local（机の Ray の入力欄）：{"ask"(文), "stop"(), "restart"(), "quit"(), "log"(番号)}。この Mac の画面からだけ受ける
    （restart・quit は Ray の再起動と停止。サーバーの Ray では受けない）
    """
    notify_cfg =notify_cfg or {}
    want = session_value(remote["token"]) if remote else ""
    chat_dir = Path(chat).expanduser() if chat else None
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

        def _image_ok(self) -> bool:
            """画像の読み込みを許すか。<img> は X-Ray などのヘッダーを付けられないので、ログイン（クッキー）と
            「同じ送信元から」だけで決める（別のサイトのページから埋め込まれる読み込みは断る）"""
            if not self._authed():
                self.send_error(401)
                return False
            if self.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
                self.send_error(403)
                return False
            return True

        def _html(self, code: int, body: bytes, extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _file(self, kind: str, body: bytes, keep: int = 0, code: int = 200) -> None:
            try:
                self.send_response(code)
                self.send_header("Content-Type", kind or "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", f"private, max-age={keep}" if keep else "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # 待っている間に、iPhone が止めた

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
            route = self.path.split("?", 1)[0]
            # カメラモードの会話の記録も受ける。写真つきのメモは JPEG（400KB まで）を base64 にして送るので大きめ
            limit = 12 * 1024 * 1024 if route in ("/api/image", "/api/audio", "/api/live/hear") else 3 * 1024 * 1024 if route == "/api/live/form" else 786432 if route in ("/api/live/memo", "/api/live/look_save", "/api/live/turn", "/api/live/locate") else 262144
            n = min(int(self.headers.get("Content-Length") or 0), limit)
            return self.rfile.read(n) if n > 0 else b""

        def _chats(self, to: dict, path: str, body: bytes | None) -> None:
            """RayChat のチャット：GET /api/chats（一覧）・/api/chats/<id>（中身）、
            POST /api/chats（新しく作る）・/api/chats/<id>/rename {"title"}・/api/chats/<id>/delete"""
            chats = to.get("chats")
            if chats is None:
                self._json(404, {"error": "チャットは使えません"})
                return
            parts = path.split("/")[3:]  # /api/chats/<id>/<動き>
            cid = parts[0] if parts else ""
            if cid and not CHAT_ID_RE.fullmatch(cid):
                self._json(404, {"error": "そのチャットはありません"})
                return
            if body is None:  # GET
                if not cid:
                    q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("q", [""])[0][:100]
                    self._json(200, {"chats": chats.search(q)} if q.strip() else {"chats": chats.list()})
                    return
                got = chats.get(cid)
                self._json(200, got) if got else self._json(404, {"error": "そのチャットはありません"})
                return
            try:
                d = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                d = {}
            d = d if isinstance(d, dict) else {}
            act = parts[1] if len(parts) > 1 else ""
            if not cid:
                self._json(200, chats.create(str(d.get("title") or "")))
            elif act == "rename":
                ok = chats.rename(cid, str(d.get("title") or ""))
                self._json(200 if ok else 400, {"ok": ok})
            elif act == "delete":
                ok = chats.delete(cid)
                self._json(200 if ok else 404, {"ok": ok})
            else:
                self._json(404, {"error": "使えません"})

        def _views(self, to: dict, path: str, body: bytes | None) -> None:
            """RayChat のタブ：GET /api/view/<calendar|todos|money|workout>?month=YYYY-MM
            POST /api/view/todo {"source","line","raw","done"}（終わりにする・戻す）・/api/view/todo/add {"text","due"}
            ・/api/view/place {"date","i","name","link"}（日記の行った場所の名前・写真を直す）"""
            views = to.get("views")
            if views is None:
                self._json(404, {"error": "タブは使えません（Ray を新しくしてください）"})
                return
            kind = path[len("/api/view/"):]
            if body is None:
                q = {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).items()}
                got = views.get(kind, q)
                self._json(200, got) if got is not None else self._json(404, {"error": "そのタブはありません"})
                return
            try:
                d = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                d = {}
            d = d if isinstance(d, dict) else {}
            if kind == "todo":
                ok, msg = views.toggle(str(d.get("source") or ""), d.get("line") if isinstance(d.get("line"), int) else 0,
                                       str(d.get("raw") or ""), d.get("done") is True)
            elif kind == "todo/add":
                ok, msg = views.add(str(d.get("text") or ""), str(d.get("due") or ""))
            elif kind == "news/set":
                ok, msg = views.news_save(d)
            elif kind == "place" and getattr(views, "diary", None) is not None:  # 日記の行った場所の名前を直す
                ok, msg = views.diary.rename(str(d.get("date") or ""), d.get("i"), str(d.get("name") or ""), str(d.get("link") or ""))
            else:
                self._json(404, {"error": "使えません"})
                return
            self._json(200 if ok else 409, {"ok": ok, "line": msg} if ok else {"ok": False, "error": msg})

        def _location(self, to: dict) -> None:
            """日記の位置：iPhone の Overland から POST /api/location?token=…（Authorization: Bearer でもよい）。
            ログインの cookie は使わない（アプリが裏で送るため）。合言葉は Ray が作って、日記のタブに出す"""
            diary = getattr(to.get("views"), "diary", None)
            if diary is None:
                self._json(404, {"error": "日記は使えません"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            auth = self.headers.get("Authorization") or ""
            given = q.get("token", [""])[0] or (auth[7:].strip() if auth.lower().startswith("bearer ") else "")
            if not diary.check(given):
                time.sleep(1)  # 総当たりを遅くする
                self._json(401, {"error": "合言葉が違います"})
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = 0
            if n <= 0 or n > LOCATION_MAX:
                self._json(413 if n > 0 else 400, {"error": "送る数を減らしてください（Overland の Batch Size を 200 に）"})
                return
            try:
                d = json.loads(self.rfile.read(n).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._json(400, {"error": "JSON を確かめてください"})
                return
            saved = diary.ingest(d if isinstance(d, dict) else {})
            self._json(200, {"result": "ok", "saved": saved})  # Overland は result が ok なら、送った分を消す

        def _push(self, to: dict, path: str, body: bytes | None) -> None:
            """RayChat の知らせ：GET /api/push（使えるか・鍵）、POST /api/push/subscribe {"sub"}・unsubscribe・seen {"endpoint","visible"}"""
            push = to.get("push")
            if push is None:
                self._json(200, {"enabled": False, "why": "この Ray では、知らせは使えません（Ray を新しくしてください）"})
                return
            if body is None:
                q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                ep = q.get("endpoint", [""])[0]
                self._json(200, {"enabled": push.ready, "why": push.why_not(), "key": push.public_key() if push.ready else "",
                                 "subscribed": push.has(ep) if ep else False})
                return
            try:
                d = json.loads(body.decode("utf-8") or "{}")
            except (UnicodeDecodeError, ValueError):
                d = {}
            d = d if isinstance(d, dict) else {}
            act = path[len("/api/push/"):]
            if act == "subscribe":
                ok = push.subscribe(d.get("sub") if isinstance(d.get("sub"), dict) else {})
                self._json(200 if ok else 400, {"ok": ok} if ok else {"ok": False, "error": push.why_not() or "知らせの登録を確かめてください"})
            elif act == "unsubscribe":
                self._json(200, {"ok": push.unsubscribe(str(d.get("endpoint") or ""))})
            elif act == "seen":
                ep = str(d.get("endpoint") or "")
                if push.has(ep):
                    push.visible(ep, d.get("visible") is True)
                self._json(200, {"ok": True})
            elif act == "test":
                n = push.notify("Ray チャット", "知らせが届くようになりました", "/chat", tag="test") if push.ready else 0
                self._json(200 if n else 409, {"ok": bool(n), "sent": n} if n else {"ok": False, "error": "送れませんでした。もう一度オンにしてください"})
            else:
                self._json(404, {"error": "使えません"})

        def _command(self, path: str, to: dict, body: bytes) -> None:
            if path == "/api/chats" or path.startswith("/api/chats/"):
                self._chats(to, path, body)
                return
            if path.startswith("/api/view/"):
                self._views(to, path, body)
                return
            if path.startswith("/api/push/"):
                self._push(to, path, body)
                return
            if path == "/api/timer":  # 大きいタイマーのボタン（アラームの入り切り・1つだけ止める・鳴っているアラームを止める）
                try:
                    d = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    d = {}
                res = to["timer"](d if isinstance(d, dict) else {})
                self._json(200 if res.get("ok") else 404, res)
                return
            if path == "/api/screen":  # 共同操作モード（画面の記録）の入り切り（RayIsland・画面から）{"on": true/false}
                try:
                    d = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    d = {}
                fn = to.get("screen")
                if not fn:
                    self._json(404, {"ok": False, "error": "共同操作モードは使っていません（config.toml の [screen]）"})
                else:
                    self._json(200, fn(d if isinstance(d, dict) else {}))
                return
            if path == "/api/dictate":  # 声で書く：始める・終わる（RayIsland の「声で書く」）{"on": true/false}
                try:
                    d = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    d = {}
                self._json(200, to["dictate"](d if isinstance(d, dict) else {}))
                return
            if path == "/api/drive":  # 操作モード：入り切り・止める・確認の答え・印を消す・囲んだ所（RayIsland から）
                try:
                    d = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    d = {}
                self._json(200, to["drive"](d if isinstance(d, dict) else {}))
                return
            if path == "/api/gesture":  # 手で操作するモードの入り切り（画面の G キー・手が見えなくなったとき）
                try:
                    d = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    d = {}
                on = bool(d.get("on")) if isinstance(d, dict) else False
                self._json(200, {"ok": True, "answer": to["gesture"](on)})
                return
            if path == "/api/live/hear":  # 自作のカメラモード：1回分の声（16kHz・モノラル・16ビット）を Mac の Whisper で文字に
                if not to.get("live_hear"):
                    self._json(404, {"ok": False, "error": "使えません"})
                elif not body or len(body) % 2 or len(body) > 16000 * 2 * 31:
                    self._json(400, {"ok": False, "error": "録音の形式を確認してください"})
                else:
                    res = to["live_hear"](body)
                    self._json(200 if res.get("ok") else 503, res)
                return
            if path.startswith("/api/live/"):  # カメラモード（机の Ray の画面から）
                try:
                    d = json.loads(body.decode("utf-8") or "{}")
                except (UnicodeDecodeError, ValueError):
                    d = {}
                d = d if isinstance(d, dict) else {}
                if path == "/api/live/say":  # Gemini の返事の1文を、VOICEVOX の声にして返す
                    made = to["live_say"](guard.call_name(str(d.get("text") or ""))) if to.get("live_say") else None  # 「持ち主」と言わない
                    self._file(*made) if made else self._json(503, {"ok": False})
                    return
                res = to["live"](path.rsplit("/", 1)[1], d)
                self._json(200 if res.get("ok") else 503, res)
                return
            if path == "/api/stop":
                to["stop"]()
                self._json(202, {"ok": True})
                return
            if path == "/api/diag":  # iPhone のマイクなどの失敗の理由を、ログに残す（会話の中身は入れない）
                print("📱 " + re.sub(r"[^\x20-\x7e]", "?", body.decode("utf-8", "replace"))[:600])
                self._json(202, {"ok": True})
                return
            if path == "/api/wake":  # 画面を開いている間の iPhone のマイクの音（16kHz・16ビット）。呼び名を聞くだけ。ためない
                if not to.get("wake"):
                    self._json(404, {"error": "使えません"})
                elif not body or len(body) % 2:
                    self._json(400, {"error": "音の形式を確認してください"})
                else:
                    to["wake"](body)
                    self._json(202, {"ok": True})
                return
            if path == "/api/audio":  # iPhone で録った声（16kHz・モノラル・16ビット）。Mac の Whisper で文字にする
                if not to.get("audio"):
                    self._json(404, {"error": "使えません"})
                elif not body or len(body) % 2 or len(body) > 16000 * 2 * 31:
                    self._json(400, {"error": "録音の形式を確認してください"})
                else:
                    to["audio"](body)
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
            if path.startswith("/api/image/"):
                name = path.rsplit("/", 1)[-1]
                if not re.fullmatch(r"[a-f0-9]{32}\.\.(?:png|jpg|webp)", name):
                    self.send_error(404)
                    return
                f = IMAGE_DIR / name.replace("..", ".")
                if not f.is_file():
                    self.send_error(404)
                    return
                kind = {".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}[f.suffix]
                self._file(kind, f.read_bytes(), 3600)
                return
            try:
                d = json.loads(body.decode("utf-8"))
                from .stt import fix_words
                text = fix_words(str(d.get("text") or "").strip())
                chat = d.get("chat") is True    # チャットの画面（RayChat）から：チャット用の書き方・振り分け
                quiet = d.get("quiet") is True  # 声にせず、文字だけで答える
                pick = str(d.get("pick") or "")
                thread = str(d.get("thread") or "")  # RayChat のチャットの番号（空なら声の Ray と同じ会話）
                redo = d.get("redo") is True  # そのチャットの最後の頼みと答えを消して、頼み直す
                screen = d.get("screen") is True  # 画面の横の窓（RayIsland）のチャットから：いまの画面を添える
            except (UnicodeDecodeError, ValueError, AttributeError):
                text, chat, quiet, pick, thread, redo, screen = "", False, False, "", "", False, False
            if not text:
                self._json(400, {"error": "text が空です"})
                return
            if not re.fullmatch(r"[a-z0-9_-]{0,32}", pick) or (thread and not CHAT_ID_RE.fullmatch(thread)):
                self._json(400, {"error": "選んだ頭かチャットの番号を確認してください"})
                return
            if screen and to is local:
                from . import screenlog  # 机の Ray だけ（iPhone 用の Ray では画面のログを使わない）
                screenlog.hint(coarse_location(text)[:2000])
            if chat and thread and redo:
                to["ask"](coarse_location(text)[:2000], quiet=quiet, chat=True, pick=pick, thread=thread, redo=True)
            elif chat and thread:
                to["ask"](coarse_location(text)[:2000], quiet=quiet, chat=True, pick=pick, thread=thread)
            elif chat:
                to["ask"](coarse_location(text)[:2000], quiet=quiet, chat=True, pick=pick)
            elif quiet:
                to["ask"](coarse_location(text)[:2000], quiet=True)
            else:
                to["ask"](coarse_location(text)[:2000])
            self._json(202, {"ok": True})

        def do_POST(self):
            path = self.path.split("?", 1)[0]
            if path == "/api/location" and (remote or local):
                self._location(remote or local)
                return
            live_paths = ("/api/live/token", "/api/live/memo", "/api/live/todo", "/api/live/recall", "/api/live/end", "/api/live/say",
                          "/api/live/look", "/api/live/look_save", "/api/live/look_last", "/api/live/box", "/api/live/locate",
                          "/api/live/turn", "/api/live/hear", "/api/live/form") if local and local.get("live") else ()
            live_paths += ("/api/gesture",) if local and local.get("gesture") else ()
            live_paths += ("/api/timer",) if local and local.get("timer") else ()
            live_paths += ("/api/screen",) if local and local.get("screen") else ()
            live_paths += ("/api/dictate",) if local and local.get("dictate") else ()
            live_paths += ("/api/drive",) if local and local.get("drive") else ()
            chats_path = (path == "/api/chats" or path.startswith(("/api/chats/", "/api/view/", "/api/push/")))
            if local and not remote and (chats_path or path in ("/api/ask", "/api/stop", "/api/image", "/api/restart", "/api/quit") + live_paths):
                self._local_post(path)
                return
            phone_live = ("/api/live/token", "/api/live/memo", "/api/live/todo", "/api/live/recall", "/api/live/end",
                          "/api/live/say", "/api/live/box", "/api/live/locate", "/api/live/form") if remote and remote.get("live") else ()  # iPhone のカメラモード
            if remote and (chats_path or path in ("/login", "/api/ask", "/api/stop", "/api/image", "/api/audio", "/api/wake", "/api/diag") + phone_live):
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
            if path.startswith("/api/image/") and (remote or local):
                if not self._image_ok():
                    return
                match = re.fullmatch(r"([a-f0-9]{32})\.(png|jpg|webp)", path.rsplit("/", 1)[-1])
                if not match:
                    self.send_error(404)
                    return
                f = IMAGE_DIR / f"{match.group(1)}.{match.group(2)}"
                if not f.is_file():
                    self.send_error(404)
                    return
                kind = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[match.group(2)]
                self._file(kind, f.read_bytes(), 3600)
                return
            if path.startswith("/api/street/") and (remote or local):  # 日記のストリートビュー（Ray が Google から取って渡す）
                if not self._image_ok():
                    return
                m = re.fullmatch(r"([A-Za-z0-9_-]{16})\.jpg", path.rsplit("/", 1)[-1])
                diary = getattr((remote or local).get("views"), "diary", None)
                body = diary.places.street_image(m.group(1)) if m and diary is not None else None
                if not body:
                    self.send_error(404)
                    return
                self._file("image/jpeg", body, 3600)
                return
            if path.startswith("/api/out/") and (remote or local) and not notify_only:  # Ray から送る画像（画面の写真など）
                if not self._image_ok():
                    return
                name = path.rsplit("/", 1)[-1]
                m = outbox.NAME_RE.fullmatch(name)
                f = outbox.OUT_DIR / name
                if not m or not f.is_file():
                    self.send_error(404)
                    return
                self._file(outbox.TYPES[m.group(1)], f.read_bytes(), 3600)
                return
            if notify_only:  # 画面には会話の中身が出るので、外からは見せない
                self.send_error(404)
            elif remote and path in APP_FILES:
                if path.endswith(".png"):
                    self._file("image/png", (PAGE.parent / path[1:]).read_bytes(), 86400)
                else:
                    made = CHAT_MANIFEST if path == "/chat.webmanifest" else MANIFEST
                    self._file("application/manifest+json", json.dumps(made, ensure_ascii=False).encode())
            elif remote and path in ("/", "/login") and not self._authed():
                self._html(200, (LOGIN_PAGE % "").encode())  # 別のアドレスへ移らない（アプリの外と見なされないように）
            elif remote and path == "/chat" and not self._authed():
                self._html(200, (LOGIN_PAGE % "").replace(APP_HEAD, CHAT_HEAD).encode())
            elif remote and not self._authed() and not (path.startswith("/fonts/") or path == "/chat-sw.js"
                                                         or CHAT_ICON_RE.fullmatch(path[len("/chat/"):] if path.startswith("/chat/") else "")):
                self.send_error(401)  # RayChat のアイコンと Service Worker は、ホーム画面に置くときにログインの前でも読まれる（秘密は無い）
            elif path == "/" or (remote and path == "/login"):  # 「/?theme=blueprint」のように見た目を選べる
                body = PAGE.read_bytes()
                if remote:  # iPhone から使う画面（話すボタン・iPhone で読み上げ）にする
                    volume = float(remote.get("volume", 0.5))
                    wake = "true" if remote.get("wake") else "false"  # 画面を開いている間、呼び名を聞く（phonewake.py）
                    body = body.replace(b"</head>", f"<script>window.RAY_REMOTE = true; window.RAY_VOLUME = {volume}; window.RAY_WAKE = {wake};</script>\n{APP_HEAD}</head>".encode(), 1)
                elif local:  # 机の Ray：書いて頼む入力欄を出す
                    body = body.replace(b"</head>", f'<script>window.RAY_TYPING = true; window.RAY_BOOT = "{boot}";</script>\n</head>'.encode(), 1)
                self._html(200, body)
            elif path == "/chat" and (remote or local):  # チャットの Ray（声の Ray と同じ頭・同じ会話）
                page = chat_dir / "index.html" if chat_dir else None
                if not page or not page.is_file():
                    self._html(404, "<p>RayChat が見つかりません。config.toml の [ui] chat_dir に、RayChat のクローンの場所を書いてください</p>".encode())
                    return
                body = page.read_bytes()
                if remote:
                    head = f'<script>window.RAY_REMOTE = true; window.RAY_BOOT = "{boot}";</script>\n{CHAT_HEAD}'
                else:
                    head = f'<script>window.RAY_BOOT = "{boot}";</script>\n'
                self._html(200, body.replace(b"</head>", f"{head}</head>".encode(), 1))
            elif path == "/chat-sw.js" and (remote or local):  # RayChat の Service Worker（働く範囲は /chat）
                f = chat_dir / "sw.js" if chat_dir else None
                self._file("text/javascript; charset=utf-8", f.read_bytes()) if f and f.is_file() else self.send_error(404)
            elif path.startswith("/chat/") and (remote or local) and CHAT_ICON_RE.fullmatch(path[len("/chat/"):]) and not (
                    chat_dir and (chat_dir / path[len("/chat/"):]).is_file()):  # RayChat のアイコンが無い：Ray のアイコン
                n = CHAT_ICON_RE.fullmatch(path[len("/chat/"):])[1]
                f = PAGE.parent / f"icon-{'180' if n == '180' else '512'}.png"
                self._file("image/png", f.read_bytes(), 86400)
            elif path.startswith("/chat/") and (remote or local) and chat_dir:  # RayChat の部品（同じフォルダのファイルだけ）
                name = path[len("/chat/"):]
                f = chat_dir / name
                kind = CHAT_FILES.get(Path(name).suffix.lower())
                if not name or "/" in name or ".." in name or name.startswith(".") or not kind or not f.is_file():
                    self.send_error(404)
                    return
                self._file(kind, f.read_bytes())
            elif (path == "/api/chats" or path.startswith("/api/chats/")) and (remote or local):  # RayChat のチャット
                if remote and self.headers.get("X-Ray") != "1":
                    self._json(401, {"error": "ログインしてください"})
                elif remote or self._from_screen():
                    self._chats(remote or local, path, None)
            elif path == "/api/tasks" and (remote or local):  # RayChat のタスクカード（頼みごとの記録）
                if remote and self.headers.get("X-Ray") != "1":
                    self._json(401, {"error": "ログインしてください"})
                elif remote or self._from_screen():
                    tasks = (remote or local).get("tasks")
                    self._json(200, tasks.list()) if tasks is not None else self._json(404, {"error": "タスクは使えません"})
            elif (path.startswith("/api/view/") or path == "/api/push") and (remote or local):  # RayChat のタブ・知らせ
                if remote and self.headers.get("X-Ray") != "1":
                    self._json(401, {"error": "ログインしてください"})
                elif remote or self._from_screen():
                    (self._views if path.startswith("/api/view/") else self._push)(remote or local, path, None)
            elif path == "/api/brains" and (remote or local):  # チャットで選べる頭
                to = remote or local
                if remote and self.headers.get("X-Ray") != "1":
                    self._json(401, {"error": "ログインしてください"})
                elif remote or self._from_screen():
                    pick = to.get("brains")
                    self._json(200, {"brains": pick() if pick else [{"id": "auto", "name": "おまかせ", "ready": True}]})
            elif path == "/api/log" and remote and remote.get("log"):  # チャットの画面の会話（サーバーの Ray）
                if self.headers.get("X-Ray") != "1":
                    self._json(401, {"error": "ログインしてください"})
                else:
                    after = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("after", ["0"])[0]
                    self._json(200, {"boot": boot, **remote["log"](int(after) if after.isdecimal() else 0)})
            elif remote and path.startswith("/voice/"):  # 文の声（できあがるまで待つ）。無ければ iPhone の声で読む
                made = remote["voice"](path[len("/voice/"):]) if remote.get("voice") else None
                self._file(*made) if made else self._file("", b"", code=404)
            elif remote and path.startswith("/sfx/"):  # 効果音
                f = remote["sfx"](path[len("/sfx/"):]) if remote.get("sfx") else None
                self._file("audio/wav", f.read_bytes(), 86400) if f and f.exists() else self.send_error(404)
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
            elif vision is not None and path.startswith("/vision/"):  # カメラモードの見つける枠（MediaPipe）
                got = vision.file(path[len("/vision/"):])
                if not got:
                    self.send_error(404)
                    return
                body, kind = got
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "max-age=604800")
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
