"""声から動くまでを通しで試す（画面は動かさない）：Mac の say で作った声を、話す速さで流し、本物の Whisper で文字にする"""

import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from ray import config, drive, stt  # noqa: E402
from ray.ui import StateHub  # noqa: E402

LINES = ["システム設定を開いて、外観を押して、それから、下にスクロールして", "検索に、かべがみ、と入力して", "止まって"]


def main() -> int:
    cfg = config.load(str(Path(__file__).resolve().parents[2] / "config.toml"))
    cfg["drive"]["file"], cfg["drive"]["candidates"] = "/nonexistent/d.json", []
    stt.warm(cfg)
    acts, end = [], [0.0]

    class Hand:
        def ask(self, op, timeout=0, **m):
            if op == "apps":
                return {"ok": True, "apps": [["System Settings", "システム設定"]]}
            acts.append((time.time() - end[0], op, m.get("n") or m.get("text") or m.get("keys") or m.get("amount")))
            return {"ok": True}
    snap = {"id": "a" * 32, "app": "試し", "title": "窓", "elements": [{"n": 1, "role": "TextField", "title": "検索", "x": 0, "y": 0, "w": 9, "h": 9}, {"n": 2, "role": "Row", "title": "外観", "x": 0, "y": 9, "w": 9, "h": 9}]}
    ok = True
    for line in LINES:
        with tempfile.TemporaryDirectory() as t:
            subprocess.run(["say", "-v", "Kyoko", "-o", f"{t}/a.wav", "--data-format=LEI16@16000", line], check=True)
            with wave.open(f"{t}/a.wav") as w:
                pcm = w.readframes(w.getnframes())
        d = drive.Driver(cfg, StateHub(), look=lambda: dict(snap), hand=Hand(), transcribe=stt.transcribe)
        d.app_names()
        turns = [1]

        def listen(wait, stop, part):
            if not turns:
                while not stop():
                    time.sleep(0.02)
                return b""
            turns.pop()
            end[0] = time.time() + len(pcm) / 32000
            for i in range(1, int(len(pcm) / 32000 / 0.7) + 1):
                time.sleep(0.7)
                part(pcm[:int(i * 0.7 * 32000)])
            full = pcm + bytes(int(0.9 * 32000) // 2 * 2)  # 黙ったのを待つ分
            for k in (0.35, 0.35, 0.2):
                time.sleep(max(0, end[0] - time.time()) + k)
                part(full[:len(pcm) + int(0.35 * 32000)])
            return full
        acts.clear()
        d.listen = listen
        gen = d.gen
        d.set_on(True)
        time.sleep(len(pcm) / 32000 + 4)
        print(f"「{line}」（{len(pcm) / 32000:.1f}秒）聞こえた：{d.state['heard']}")
        for at, op, what in acts:
            print(f"   話し終わりから {at:+.1f}秒：{op} {what}")
        ok = ok and (bool(acts) if line != "止まって" else d.gen > gen)
        d.set_on(False)
    print("○" if ok else "×")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
