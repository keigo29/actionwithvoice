"""RayIsland を、偽の Ray につないで試す：python tests/mac/island.py [RayIsland の実行ファイル]
窓が出る・消える・印が全部の画面に重なる・フォーカスを取らない、を、画面の窓の一覧で確かめる（10秒ほど）"""

import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
import Quartz  # noqa: E402
from AppKit import NSScreen, NSWorkspace  # noqa: E402
from ray.ui import StateHub, serve  # noqa: E402

OFF = {"on": False, "state": "off", "note": "", "heard": "", "order": "", "speed": "normal", "steps": [], "marks": [], "cursor": None, "confirm": None}


def main() -> int:
    rows = []
    with tempfile.TemporaryDirectory() as tmp:
        exe = sys.argv[1] if len(sys.argv) > 1 else f"{tmp}/isl"
        if len(sys.argv) < 2:
            subprocess.run(["swiftc", "-parse-as-library", str(ROOT / "island/RayIsland.swift"), "-o", exe, "-framework", "AppKit", "-framework", "SwiftUI"], check=True)
        rows.append((subprocess.run([exe, "--selftest"], capture_output=True).returncode == 0, "中の計算（囲む線・印の場所）"))
        hub, got = StateHub(), []

        class Tasks:
            def list(self, *a, **k):
                return []
        srv = serve(hub, 0, local={"ask": lambda *a, **k: got.append(a), "stop": lambda: None, "drive": lambda d: got.append(d) or {"ok": True}, "dictate": lambda d: got.append(d) or {"ok": True}})
        p = subprocess.Popen([exe, "--port", str(srv.server_address[1])])
        screens = len(NSScreen.screens())

        def wins() -> int:
            return sum(w["kCGWindowOwnerPID"] == p.pid for w in Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, 0))

        def see(name, want, **drive):
            hub.set(drive={**OFF, **drive})
            end = time.time() + 2
            while time.time() < end and wins() != want:
                time.sleep(0.05)
            rows.append((wins() == want, f"{name}（窓 {wins()}／{want}）"))
        try:
            front = NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier()
            time.sleep(1.2)
            see("ふだんは何も出さない", 0)
            see("操作モードに入ると出る", 1, on=True, state="listening")
            see("動いている間は、Ray のカーソルを重ねる", 1 + screens, on=True, state="working", cursor=[400, 400], note="押す")
            see("確認", 1 + screens, on=True, state="confirm", cursor=[400, 400], confirm={"what": "「送信」を押す", "why": "送信", "where": "", "text": "本文"})
            see("印を重ねる", 1 + screens, on=True, state="said", note="ここです", marks=[{"x": 300, "y": 300, "w": 80, "h": 24, "text": "ここです"}])
            see("印を消すと、重ねた窓も片づく", 1, on=True, state="listening")
            see("終わると消える", 0)
            hub.set(dictate={"state": "listening", "note": ""})
            time.sleep(0.6)
            rows.append((wins() == 1, "声で書く間は出る"))
            hub.set(dictate={"state": "off", "note": ""})
            rows.append((NSWorkspace.sharedWorkspace().frontmostApplication().processIdentifier() == front, "使っていたアプリのフォーカスを取らない"))
            rows.append((p.poll() is None, "落ちない"))
        finally:
            p.kill()
            srv.shutdown()
    for ok, name in rows:
        print("○" if ok else "×", name)
    return 0 if all(r[0] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
