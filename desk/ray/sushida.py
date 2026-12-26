"""寿司打（https://sushida.net/）を、Ray が代わりに打って遊ぶ（2026-12-26 けいごさんの頼み）

- AI は使わない。お題のローマ字を Mac の中（Vision）で読み、そのまま打つ。1語ごとに AI に聞くと約10秒かかり、間に合わない
- ブラウザは、ほかのブラウザの頼みと同じもの（pcops.mcp_args の Playwright MCP）。ここで動かすコードは、下に書いた決まったものだけ
  （AI には run_code を渡さない。pcops.BROWSER_DENY のまま）
- 押すのは、ゲームの絵（canvas）の中のスタートとコースだけ。広告・ランキングの登録・共有は押さない
- 「止めて」で止まる（stop が立ったら、次の語を打たずにやめる）
"""

from __future__ import annotations

import base64
import json
import re
import select
import subprocess
import threading
import time
from dataclasses import dataclass

from . import pcops

URL = "https://sushida.net/play.html"
PLAY_RE = re.compile(r"寿司打.*(?:プレイ|play|遊|やって|打って|始めて|スタート|タイピング|クリア|挑戦)", re.I)
NOT_RE = re.compile(r"(?:コツ|とは|って何|教えて|方法|やり方|記録|スコアは|けど|たい[。！!]?$|[？?]$)")
# コース：言い方, 名前, canvas の中の縦の位置, 制限時間（秒）
COURSES = [(re.compile(r"お?手軽|3[,，]?000|三千"), "3,000円", 181, 60), (re.compile(r"高級|10[,，]?000|一?万円"), "10,000円", 325, 120)]
NORMAL = ("5,000円", 253, 90)
WIDTH = 1600   # ゲームの全体が入る幅
MAX_SEC = 420  # 連打で時間が延びても、ここで終える


def wants(text: str) -> bool:
    return bool(PLAY_RE.search(text)) and not NOT_RE.search(text)


def course_of(text: str) -> tuple[str, int, int]:
    return next(((name, y, sec) for rx, name, y, sec in COURSES if rx.search(text)), NORMAL)


def romaji(lines: list[str]) -> str:
    """読み取った行から、打つ文字だけを残す"""
    s = "".join(lines).lower().translate(str.maketrans("ー—–−，．！？", "----,.!?"))
    s = re.sub(r"[^a-z0-9\-,.!?]", "", s)
    return s if re.search(r"[a-z]", s) else ""


# ---------------------------------------------------------------- 文字の読み取り（Mac の中だけ）

_VISION: dict = {}


def box_of(gray: bytes, w: int, h: int, stride: int) -> tuple[int, int] | None:
    """お題の黒い箱の左右の内側。箱の白いふち（上から下まで白い列）を、まん中から外へ探す。箱が無ければ None"""
    def edge(x: int) -> bool:
        return all(gray[y * stride + x] > 200 for y in range(h))
    mid = w // 2
    if sum(gray[y * stride + x] < 90 for y in range(0, h, 4) for x in range(mid - 40, mid + 40, 4)) < h // 4 * 20 * 0.4:
        return None  # まん中が黒くない：お題が出ていない
    left = next((x for x in range(mid, -1, -1) if edge(x)), None)
    right = next((x for x in range(mid, w) if edge(x)), None)
    return None if left is None or right is None or right - left < 60 else (left + 3, right - 3)


def _handler(image: bytes):
    import objc
    from Foundation import NSData
    if not _VISION:
        objc.loadBundle("Vision", _VISION, bundle_path="/System/Library/Frameworks/Vision.framework")
    return NSData.dataWithBytes_length_(image, len(image)), _VISION["VNImageRequestHandler"].alloc()


def _read(handler, langs: tuple[str, ...]) -> list[str]:
    r = _VISION["VNRecognizeTextRequest"].alloc().init()
    r.setRecognitionLevel_(0)
    r.setUsesLanguageCorrection_(False)
    r.setRecognitionLanguages_(list(langs))
    # 専用の回路（ANE）を使うと、準備に30秒かかることがあり、遊んでいる途中で読めなくなった。CPU だけでも速さは同じ（0.03秒）
    r.setUsesCPUOnly_(True)
    handler.performRequests_error_([r], None)
    return [str(o.topCandidates_(1)[0].string()) for o in r.results() or []]


def ocr(image: bytes, langs: tuple[str, ...] = ("ja-JP", "en-US")) -> list[str]:
    data, h = _handler(image)
    return _read(h.initWithData_options_(data, None), langs)


def read_word(image: bytes) -> str | None:
    """お題の行の写真 → 打つローマ字。お題の箱が出ていなければ None、箱はあるが読めなければ ""。
    箱の外（皿の札・お茶）と、箱に透けて見える背景は、読む前に消す
    （残すと、文字を上下逆さに読んで空になることがあった）"""
    import Quartz as Q
    data, h = _handler(image)
    img = Q.CGImageSourceCreateImageAtIndex(Q.CGImageSourceCreateWithData(data, None), 0, None)
    w, ht = Q.CGImageGetWidth(img), Q.CGImageGetHeight(img)
    space = Q.CGColorSpaceCreateDeviceGray()
    ctx = Q.CGBitmapContextCreate(None, w, ht, 8, 0, space, Q.kCGImageAlphaNone)
    Q.CGContextDrawImage(ctx, ((0, 0), (w, ht)), img)
    made = Q.CGBitmapContextCreateImage(ctx)
    stride = Q.CGImageGetBytesPerRow(made)
    gray = bytes(Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(made)))
    box = box_of(gray, w, ht, stride)
    if box is None:
        return None
    keep = bytes(255 - v if v > 130 else 255 for v in range(256))  # 白い字だけを、白地に黒で残す
    pad, bw = 40, box[1] - box[0]
    blank = b"\xff" * (bw + pad * 2)
    rows = [b"\xff" * pad + gray[y * stride + box[0]:y * stride + box[1]].translate(keep) + b"\xff" * pad for y in range(ht)]
    raw = b"".join([blank] * pad + rows + [blank] * pad)
    H = ht + pad * 2
    clean = Q.CGImageCreate(len(blank), H, 8, 8, len(blank), space, Q.kCGImageAlphaNone,
                            Q.CGDataProviderCreateWithCFData(raw), None, False, Q.kCGRenderingIntentDefault)
    return romaji(_read(h.initWithCGImage_options_(clean, None), ("en-US",)))


# ---------------------------------------------------------------- ブラウザ（Playwright MCP と直接話す）

class Page:
    def __init__(self, cfg: dict):
        pcops.start_browser(cfg)
        self.p = subprocess.Popen(["npx"] + pcops.mcp_args(cfg), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, bufsize=0)
        self.n, self.buf = 0, b""
        try:
            self._call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "ray", "version": "1"}}, 60)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except Exception:
            self.close()
            raise

    def _send(self, d: dict) -> None:
        self.p.stdin.write((json.dumps(d) + "\n").encode())

    def _line(self, until: float) -> bytes:
        while b"\n" not in self.buf:
            if not select.select([self.p.stdout], [], [], max(0, until - time.monotonic()))[0]:
                raise TimeoutError("ブラウザから返事がありません")
            got = self.p.stdout.read(1 << 20)
            if not got:
                raise OSError("ブラウザの道具が終わりました")
            self.buf += got
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def _call(self, method: str, params: dict, timeout: float) -> dict:
        self.n += 1
        self._send({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params})
        until = time.monotonic() + timeout
        while True:
            d = json.loads(self._line(until))
            if d.get("id") == self.n:
                if "error" in d:
                    raise OSError(str(d["error"])[:200])
                return d["result"]

    def tool(self, name: str, timeout: float = 40, **args) -> str:
        r = self._call("tools/call", {"name": "browser_" + name, "arguments": args}, timeout)
        text = "".join(c.get("text", "") for c in r.get("content", []))
        if r.get("isError"):
            raise OSError(text[:200])
        return text

    def run(self, body: str):
        """決まったコードを動かし、返した値を読む"""
        text = self.tool("run_code_unsafe", code="async (page) => {" + body + "}")
        m = re.search(r"### Result\n(.*?)(?:\n### |\Z)", text, re.S)
        return json.loads(m[1]) if m else None

    def close(self) -> None:
        self.p.terminate()
        try:
            self.p.wait(5)
        except subprocess.TimeoutExpired:
            self.p.kill()

    # --- 寿司打 ---
    def open(self) -> None:
        self.tool("navigate", url=URL)
        self.tool("resize", width=WIDTH, height=1200)  # 窓が小さくても、ゲームの全体が入るように
        self.tool("wait_for", time=6)

    def click(self, x: int, y: int) -> None:
        """canvas の中の位置を押す"""
        self.run(f"const b = await page.locator('canvas').first().boundingBox(); await page.mouse.click(b.x + {x}, b.y + {y});"
                 "await page.waitForTimeout(700);")

    def press(self, key: str) -> None:
        self.run(f"await page.keyboard.press({json.dumps(key)});")

    def shot(self, x: int, y: int, w: int, h: int, typed: str = "", wait: int = 0) -> bytes:
        """typed を打ってから、canvas の中の四角を撮る（1回の呼び出しで済ませる。往復に約0.5秒かかるため）"""
        out = self.run(f"await page.keyboard.type({json.dumps(typed)}, {{delay: 6}}); await page.waitForTimeout({wait});"
                       "const b = await page.locator('canvas').first().boundingBox();"
                       # resize のあとの写真は、押す位置の数え方の何倍か（Retina では2倍）。切り取る位置だけ、写真の数え方に合わせる
                       f"const r = {WIDTH} / await page.evaluate(() => innerWidth);"
                       f"const s = await page.screenshot({{type: 'png', clip: {{x: (b.x + {x}) * r, y: (b.y + {y}) * r, width: {w} * r, height: {h} * r}}}});"
                       "return s.toString('base64');")
        return base64.b64decode(out or "")


# ---------------------------------------------------------------- 遊ぶ

@dataclass
class Played:
    words: int = 0
    keys: int = 0
    result: str = ""
    stopped: bool = False
    lost: bool = False  # 途中で画面が見えなくなった


LINE = (40, 228, 420, 30)     # お題のローマ字の行
WHOLE = (0, 0, 500, 420)


def begin(page, y: int, stop: threading.Event, read_all=ocr, tries: int = 16) -> bool:
    """いまの画面の字を見ながら、スタート → コース → スペースと進む。始められたら True"""
    for _ in range(tries):
        if stop.is_set():
            return False
        seen = "".join(read_all(page.shot(*WHOLE, wait=300)))
        if "コースを選" in seen:
            page.click(259, y)
        elif "Enter" in seen or "スペース" in seen:
            page.press("Space")
            return True
        elif "遊び方" in seen or "スタート" in seen:
            page.click(250, 256)
    return False


def play(page, y: int, stop: threading.Event, read=read_word, read_all=ocr, clock=time.monotonic, log=lambda s: None) -> Played:
    out = Played()
    if not begin(page, y, stop, read_all):
        out.stopped = stop.is_set()
        return out
    try:
        _type_all(page, out, stop, read, clock, log)
    except (OSError, TimeoutError) as e:  # 終わりぎわに、ゲームの絵がページから消えることがあった（2026-12-26）
        if not out.words:
            raise
        print(f"寿司打：途中で画面が見えなくなりました：{str(e)[:80]}")
        out.lost = True
        return out
    if out.stopped:
        return out
    page.run("await page.waitForTimeout(3500);")
    out.result = " ".join(read_all(page.shot(*WHOLE)))
    return out


def _type_all(page, out: Played, stop: threading.Event, read, clock, log) -> None:
    """お題を読んで打つのを、お題が出なくなるまでくり返す"""
    begun = clock()
    word, same, empty = "", 0, 0
    img = page.shot(*LINE, wait=1500)
    while clock() - begun < MAX_SEC:
        if stop.is_set():
            out.stopped = True
            return
        new = read(img)
        if not new:
            empty += 1
            if empty >= (8 if new is None else 40):  # 箱が出なくなったら終わり。箱があるのに読めないときは、次のお題まで待つ
                break
            img = page.shot(*LINE, wait=200)
            continue
        empty = 0
        same = same + 1 if new == word else 0
        if same > 12:         # 進まない：止まっている
            break
        if new != word:
            out.words += 1
            out.keys += len(new)
            log(new)
        word = new
        img = page.shot(*LINE, typed=new, wait=120)


def answer(p: Played, name: str) -> str:
    if p.stopped:
        return f"寿司打を止めました。{p.words}語打ったところです。"
    if not p.words:
        return "寿司打は開きましたが、お題を読めず、打てませんでした。"
    if p.lost:
        return f"寿司打を{p.words}語打ったところで、画面が見えなくなりました。最後まで打てたかは確かめられていません。"
    return f"寿司打の{name}コースを、お題が出なくなるまで打ちました。{p.words}語です。結果は画面に出ています。"


def run(cfg: dict, text: str, stop: threading.Event, log=lambda s: None) -> tuple[Played, str]:
    name, y, _sec = course_of(text)
    warm = threading.Thread(target=lambda: ocr(base64.b64decode(_DOT), ("en-US",)), daemon=True)  # 初回の準備を、開いている間に済ませる
    warm.start()
    page = Page(cfg)
    try:
        page.open()
        while warm.is_alive() and not stop.is_set():
            warm.join(0.5)
        p = play(page, y, stop, log=log)
    finally:
        page.close()
    return p, answer(p, name)


_DOT = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
