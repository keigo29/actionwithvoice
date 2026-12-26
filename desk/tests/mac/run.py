"""操作モードを、本物の Mac で試す（ふだんのテストには入らない）：python tests/mac/run.py [--no-ai]

試し用のアプリ（RayTestApp.swift）を前に出し、本物の RayScreen.app と、本物の AI（作りものの画面の字だけを送る）で動かす。
結果は、アプリ側に残った記録で確かめる。1分ほど、画面の前がこのアプリになる。マウスとキーには触らないで待つ
"""

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from ray import config, dictate, drive, hands, screenlog  # noqa: E402
from ray.ui import StateHub  # noqa: E402


def main() -> int:
    a = argparse.ArgumentParser()
    a.add_argument("--no-ai", action="store_true")
    a.add_argument("--screen-app", default="")
    a = a.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="raydrive-"))
    procs, rows, times = [], [], []
    try:
        app = tmp / "RayTest.app/Contents"
        (app / "MacOS").mkdir(parents=True)
        (app / "Info.plist").write_text('<?xml version="1.0"?><plist version="1.0"><dict><key>CFBundleIdentifier</key><string>local.ray.test</string>'
                                        '<key>CFBundleName</key><string>RayTest</string><key>CFBundleExecutable</key><string>t</string></dict></plist>')
        subprocess.run(["swiftc", "-parse-as-library", str(HERE / "RayTestApp.swift"), "-o", str(app / "MacOS/t")], check=True)
        cfg = config.load(str(HERE.parents[1] / "config.toml"))
        cfg["screen"]["dir"], cfg["screen"]["min_sec"], cfg["screen"]["max_sec"] = str(tmp / "s"), 60, 60
        cfg["drive"].update(file=str(tmp / "d.json"), speed="normal")
        if a.no_ai:
            cfg["drive"]["candidates"] = []
        sl = screenlog.ScreenLog(cfg, StateHub())
        sl.control()
        ctl = threading.Event()
        threading.Thread(target=lambda: [sl.control() for _ in iter(lambda: ctl.wait(20), True)], daemon=True).start()
        subprocess.run(["open", "-n", "-g", a.screen_app or str(Path("~/.ray/RayScreen.app").expanduser()), "--args", "--dir", str(tmp / "s")], check=True)
        log = tmp / "log.txt"
        log.write_text("")

        def lines() -> list[str]:
            return log.read_text().split("\n")[:-1]

        def start(*args):
            for p in procs:
                p.kill()
            log.write_text("")
            procs.append(subprocess.Popen([str(app / "MacOS/t"), str(log), *args]))
            for _ in range(100):
                if "起動" in lines():
                    break
                time.sleep(0.05)
            for _ in range(30):  # 窓が前に出るまで待つ（Mac が忙しいと1秒を超える）
                if not hands.look(cfg).get("error"):
                    break
                time.sleep(0.2)
            time.sleep(0.3)

        for _ in range(100):
            if (tmp / "s/status.json").exists():
                break
            time.sleep(0.05)
        hub = StateHub()
        d = drive.Driver(cfg, hub)
        d.app_names()

        def go(name, text, want, reply=None, sec=20):
            t0, needs, asked = time.time(), reply is not None, False
            d.take(text)
            while time.time() - t0 < sec:
                if d.state["state"] == "confirm" and reply is not None:
                    asked = True
                    reply()
                    reply = None
                if not d.running and d.state["state"] not in ("working", "confirm", "paused"):
                    break
                time.sleep(0.01)
            took = time.time() - t0
            time.sleep(0.25)
            got = lines()
            ok = (want(got) if callable(want) else want in got) and (not needs or asked)
            rows.append((ok, name, took, d.state["state"], d.state["note"]))
            if not ok:
                print("  記録：", got[-6:], d.state["steps"])
            return ok

        start()
        s = hands.look(cfg)
        print("見えた部品：", s.get("error") or len(s["elements"]))
        for _ in range(5):
            t = time.time(); hands.look(cfg); times.append(time.time() - t)
        go("押す（すぐ）", "保存を押して", "押:保存")
        go("打って Enter（検索の欄は確認なし）", "検索に壁紙と入力して、エンターを押して", "検索:壁紙")
        go("続けて2つ", "メッセージにこんにちはと入力して、戻るを押して", lambda g: "文:こんにちは" in g and "押:戻る" in g)
        go("送信は、確認してから押す", "送信を押して", lambda g: any(x.startswith("押:送信") for x in g), reply=lambda: d.answer(True))
        go("送信をやめる", "送信を押して", lambda g: sum(x.startswith("押:送信") for x in g) == 1 and d.state["state"] == "stopped", reply=lambda: d.answer(False))
        go("パスワードの欄には打たない", "パスワードにabcと入力して", lambda g: "漏れ:パスワード" not in g and d.state["state"] == "error")
        rows.append(None)
        r = d._act({"do": "menu", "text": "ファイル > 書き出し"}, d.look(), d.gen, [])
        time.sleep(0.2)
        rows[-1] = (r == "ok" and "メニュー:書き出し" in lines(), "メニューを開かずに選ぶ", 0, r, "")
        snap = d.look()
        n = {drive.label(e) or e.get("value"): e["n"] for e in drive.items_of(snap)}
        r = d._act({"do": "drag", "id": n.get("荷物", 1), "to": n.get("置き場所", 1)}, snap, d.gen, [])
        time.sleep(0.5)
        rows.append(("運んだ" in lines(), "引っぱって運ぶ", 0, r, ""))
        snap = d.look()
        row = next((e["n"] for e in drive.items_of(snap) if (drive.label(e) or e.get("value")) == "行2"), None)
        r = d._act({"do": "scroll", "id": row, "amount": -300} if row else {"do": "scroll", "amount": -300}, snap, d.gen, [])
        time.sleep(0.3)
        rows.append(("送:60" in lines(), "その場所を下へ送る", 0, r, ""))
        t = dictate.Typist(cfg)
        front = t.ask("front")
        rows.append((front.get("bundle") == "local.ray.test" and front.get("pid") == procs[-1].pid, "前のアプリが分かる", 0, "", ""))
        if not a.no_ai:
            go("AI：2つの画面をまたいで", "詳しい設定で、見た目を暗くして", "外観:ダーク")
            go("AI：場所を示すだけ", "自動で更新するかどうかは、どこで変えるの？", lambda g: "自動:true" not in g and len(d.state["marks"]) == 1)
            d.show(marks=[])
        start("--paint")
        go("絵の中のボタン（文字の位置）", "ゲーム開始を押して", "絵:ゲーム開始")
        start()
        d.take("保存を押して")
        d.stop()
        time.sleep(0.5)
        rows.append((d.state["state"] == "stopped" and not d.running and "押:保存" not in lines(), "止めるとすぐ止まる", 0, d.state["state"], ""))
    finally:
        try:
            sl.paused = True
            ctl.set()
            pid = json.loads((tmp / "s/status.json").read_text())["pid"]
            if "--dir " + str(tmp) in subprocess.run(["ps", "-p", str(pid), "-o", "command="], capture_output=True, text=True).stdout:
                subprocess.run(["kill", str(pid)])  # この試しで起動した RayScreen だけを終わらせる
        except (NameError, OSError, ValueError, KeyError):
            pass
        for p in procs:
            p.kill()
        shutil.rmtree(tmp, ignore_errors=True)
    print(f"部品を読む時間：まん中 {sorted(times)[len(times) // 2] * 1000:.0f} ミリ秒")
    for ok, name, took, st, why in rows:
        print("○" if ok else "×", name, f"{took:.2f}秒" if took else "", "" if ok else f"（{st} {why}）")
    print(json.dumps({"ok": sum(r[0] for r in rows), "all": len(rows)}))
    return 0 if all(r[0] for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
