"""RayChat の知らせ（Web Push）：チャットの答えができたら、ホーム画面のアプリに知らせる

- iPhone は、ホーム画面に置いた RayChat で「知らせる」を入れたときだけ（iOS 16.4 から）
- 知らせの中身は、端末の鍵で暗号にしてから送る（RFC 8291 aes128gcm）。届ける Apple・Google は中身を読めない
- 送る先（購読）と、この Ray の鍵（VAPID）は ~/.ray/ に置く（自分だけが読める）
- 画面を見ている端末には送らない（画面が「見ています」と知らせてきてから少しの間）
- cryptography が無いときは使わない（pip install cryptography）
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import ssl
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from cryptography.hazmat.primitives import hashes, hmac, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:  # pragma: no cover - Mac に入っていないとき
    ec = None

SEEN_SEC = 45          # 画面を見ていると知らせてきてから、知らせを送らない時間
TTL_SEC = 24 * 3600    # 届けられなかったら、これだけ待って捨ててもらう
MAX_SUBS = 10
CONTACT = "mailto:ray@example.com"  # 届ける側（Apple・Google）に渡す連絡先。持ち主の情報は入れない


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _hmac(key: bytes, data: bytes) -> bytes:
    h = hmac.HMAC(key, hashes.SHA256())
    h.update(data)
    return h.finalize()


def _point(pub) -> bytes:
    return pub.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


def encrypt(data: bytes, p256dh: str, auth: str, *, sender=None, salt: bytes | None = None) -> bytes:
    """RFC 8291（Web Push の暗号）と RFC 8188（aes128gcm）。sender と salt は確かめ用"""
    ua_public = unb64u(p256dh)
    auth_secret = unb64u(auth)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    as_public = _point(sender.public_key())
    peer = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    ecdh = sender.exchange(ec.ECDH(), peer)
    prk_key = _hmac(auth_secret, ecdh)
    ikm = _hmac(prk_key, b"WebPush: info\x00" + ua_public + as_public + b"\x01")
    salt = salt or secrets.token_bytes(16)
    prk = _hmac(salt, ikm)
    cek = _hmac(prk, b"Content-Encoding: aes128gcm\x00\x01")[:16]
    nonce = _hmac(prk, b"Content-Encoding: nonce\x00\x01")[:12]
    body = AESGCM(cek).encrypt(nonce, data + b"\x02", None)  # 02：最後の塊のしるし
    return salt + struct.pack("!IB", 4096, len(as_public)) + as_public + body


class Push:
    def __init__(self, folder: str | Path = "~/.ray", send=None, clock=time.time):
        self.dir = Path(folder).expanduser()
        self.file = self.dir / "push.json"
        self.key_file = self.dir / "push-key.pem"
        self.clock = clock
        self.send = send or self._post
        self.lock = threading.Lock()
        self.seen: dict[str, float] = {}  # 画面を見ている端末（endpoint → 知らせてきた時刻）
        self._key = None

    @property
    def ready(self) -> bool:
        return ec is not None

    def why_not(self) -> str:
        return "" if self.ready else "Mac の Ray に cryptography が入っていません（pip install cryptography）"

    # ------------------------------------------------------------ 鍵と購読

    def key(self):
        if self._key is None:
            with self.lock:
                if self.key_file.exists():
                    self._key = serialization.load_pem_private_key(self.key_file.read_bytes(), None)
                else:
                    self._key = ec.generate_private_key(ec.SECP256R1())
                    self._write(self.key_file, self._key.private_bytes(
                        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        return self._key

    def public_key(self) -> str:
        return b64u(_point(self.key().public_key()))

    def _write(self, p: Path, data: bytes) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.dir, 0o700)
        tmp = p.with_suffix(f".{secrets.token_hex(4)}.tmp")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)

    def subs(self) -> list[dict]:
        try:
            d = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []
        return [s for s in d.get("subs", []) if isinstance(s, dict)] if isinstance(d, dict) else []

    def _save(self, subs: list[dict]) -> None:
        self._write(self.file, json.dumps({"subs": subs[-MAX_SUBS:]}, ensure_ascii=False).encode())

    @staticmethod
    def valid(sub) -> bool:
        try:
            u = urllib.parse.urlparse(sub["endpoint"])
            return (u.scheme == "https" and bool(u.hostname) and len(sub["endpoint"]) < 1024
                    and len(unb64u(sub["keys"]["p256dh"])) == 65 and len(unb64u(sub["keys"]["auth"])) == 16)
        except (KeyError, TypeError, ValueError, AttributeError):
            return False

    def subscribe(self, sub: dict) -> bool:
        if not self.ready or not self.valid(sub):
            return False
        with self.lock:
            subs = [s for s in self.subs() if s.get("endpoint") != sub["endpoint"]]
            subs.append({"endpoint": sub["endpoint"], "keys": {"p256dh": sub["keys"]["p256dh"], "auth": sub["keys"]["auth"]},
                         "added": int(self.clock())})
            self._save(subs)
        return True

    def unsubscribe(self, endpoint: str) -> bool:
        with self.lock:
            subs = self.subs()
            left = [s for s in subs if s.get("endpoint") != endpoint]
            if len(left) == len(subs):
                return False
            self._save(left)
        return True

    def has(self, endpoint: str) -> bool:
        return any(s.get("endpoint") == endpoint for s in self.subs())

    def visible(self, endpoint: str, on: bool) -> None:
        if on:
            self.seen[endpoint] = self.clock()
        else:
            self.seen.pop(endpoint, None)

    # ------------------------------------------------------------ 送る

    def vapid(self, endpoint: str) -> str:
        u = urllib.parse.urlparse(endpoint)
        head = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode())
        claims = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(self.clock()) + 12 * 3600, "sub": CONTACT},
                                 separators=(",", ":")).encode())
        r, s = decode_dss_signature(self.key().sign(f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256())))
        sig = b64u(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return f"vapid t={head}.{claims}.{sig}, k={self.public_key()}"

    def _post(self, endpoint: str, body: bytes, headers: dict) -> int:
        try:
            import certifi
            ctx = ssl.create_default_context(cafile=certifi.where())
        except ImportError:
            ctx = ssl.create_default_context()
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10, context=ctx) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code
        except (OSError, ValueError):
            return 0

    def notify(self, title: str, body: str, url: str = "/chat", tag: str = "raychat") -> int:
        """画面を見ていない端末に知らせる。送れた数を返す"""
        if not self.ready:
            return 0
        payload = json.dumps({"title": title[:60], "body": body[:140], "url": url, "tag": tag}, ensure_ascii=False).encode()
        now, sent, gone = self.clock(), 0, []
        for s in self.subs():
            ep = s.get("endpoint", "")
            if now - self.seen.get(ep, -1e9) < SEEN_SEC:
                continue  # いま画面を見ている
            try:
                data = encrypt(payload, s["keys"]["p256dh"], s["keys"]["auth"])
                code = self.send(ep, data, {"Content-Encoding": "aes128gcm", "Content-Type": "application/octet-stream",
                                            "TTL": str(TTL_SEC), "Urgency": "normal", "Authorization": self.vapid(ep)})
            except Exception as e:  # noqa: BLE001 知らせの失敗で、会話は止めない
                print(f"知らせを送れませんでした：{e}")
                continue
            if code in (404, 410):
                gone.append(ep)  # アプリが消された・知らせを切られた
            elif 200 <= code < 300:
                sent += 1
            else:
                print(f"知らせを送れませんでした（{code}）")
        for ep in gone:
            self.unsubscribe(ep)
        return sent

    def notify_later(self, *args, **kw) -> None:
        threading.Thread(target=self.notify, args=args, kwargs=kw, daemon=True).start()
