"""Ray から n8n を呼ぶ（SwitchBot などの機器・Muse）。逆向き（n8n から話させる）は /notify

- 機器：config.toml の [[n8n.commands]] に書いた言葉と、ぴったり同じときだけ動かす（言い換えの推測はしない。LLM は使わない）
- Muse：「ミューズに聞いて、…」と名指ししたときだけ。持ち主のデータ（PRIVATE_RE・Cmd にある自分の話）は渡さない
- 解錠は、呼び名が聞こえれば誰でもできてしまうので、書いてあっても受け付けない
SwitchBot や Muse の鍵は n8n が持つ。Ray が持つのは n8n の合言葉だけ。
"""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.error
import urllib.request

from .actions import Done

BLOCKED = {"unlock", "deadbolt"}  # 声では開けない鍵
MIN_TOKEN = 16
MAX_ANSWER = 1000
_TAIL = re.compile(r"(?:を?お願い(?:します|いたします)?|ください|下さい|ね|よ)$")
MUSE_RE = re.compile(r"^(?:ミューズ|muse)\s*(?:に|へ)\s*(?:聞いて|きいて|訊いて|質問して|質問)[、,。:：\s]*(.+)$", re.I | re.S)


def norm(text: str) -> str:
    t = re.sub(r"[\s、。,.!！?？・]", "", unicodedata.normalize("NFKC", text)).lower()
    return _TAIL.sub("", t) or t


def plain(text: str) -> str:
    """外から来た文から、画面の指示・振り分けの合図の行を落とす（話す文としてだけ使う）"""
    lines = [l for l in text.splitlines() if not unicodedata.normalize("NFKC", l).strip().startswith("@")]
    return "\n".join(lines).strip()[:MAX_ANSWER]


class N8n:
    def __init__(self, cfg: dict, urlopen=urllib.request.urlopen):
        self.cfg = cfg
        self.c = cfg.get("n8n", {})
        self.urlopen = urlopen
        self.commands: dict[str, dict] = {}
        if not self.c.get("enabled"):
            return
        if len(self.c.get("token") or "") < MIN_TOKEN:
            print(f"⚠️  [n8n] token が{MIN_TOKEN}文字より短いので、n8n は呼びません")
            return
        for cmd in self.c.get("commands", []):
            if not (cmd.get("device") and cmd.get("command") and cmd.get("say")):
                print(f"⚠️  [[n8n.commands]] に say・device・command のどれかがありません：{cmd.get('name', '')}")
            elif str(cmd["command"]).lower() in BLOCKED:
                print(f"⚠️  解錠は声では受け付けません：{cmd.get('name', '')}")
            else:
                for say in cmd["say"]:
                    self.commands[norm(say)] = cmd

    @property
    def enabled(self) -> bool:
        return bool(self.c.get("enabled")) and len(self.c.get("token") or "") >= MIN_TOKEN

    def run(self, question: str) -> Done | None:
        """n8n の仕事なら、その返事。違えば None（これまでの流れへ）"""
        if not self.enabled:
            return None
        from .rewrite import tidy
        text = tidy(question)
        cmd = self.commands.get(norm(text))
        if cmd:
            return self._device(cmd)
        m = MUSE_RE.match(text)
        if m and self.c.get("muse"):
            return self._muse(m[1].strip())
        return None

    def _device(self, cmd: dict) -> Done:
        name = cmd.get("name") or cmd["say"][0]
        log = {"name": "n8n", "flow": "switchbot", "command": name}
        body = {"device": cmd["device"], "command": cmd["command"], "parameter": cmd.get("parameter", "default"),
                "commandType": cmd.get("type", "command")}
        reply, error = self._post("switchbot", body, self.c.get("timeout", 10))
        if not error and reply.get("ok") is not True:
            error = str(reply.get("error") or "機器が受け付けませんでした")
        if error:
            return Done(f"{name}は、できませんでした。{self._reason(error)}", {**log, "error": error})
        return Done(cmd.get("reply") or f"{name}、やりました。", log)

    def _muse(self, text: str) -> Done:
        from .local import PRIVATE_RE, owns  # 外に出さない線引きは、Gemini・Codex と同じもの
        log = {"name": "n8n", "flow": "muse"}
        if PRIVATE_RE.search(text) or owns(text, self.cfg["cmd_dir"]):
            return Done("それはあなたの記録に関わるので、ミューズには渡しません。", {**log, "skipped": "private"})
        reply, error = self._post("muse", {"text": text}, self.c.get("muse_timeout", 60))
        answer = "" if error else plain(str(reply.get("text") or ""))
        if not error and not answer:
            error = str(reply.get("error") or "返事が空でした")
        if error:
            return Done(f"ミューズに聞けませんでした。{self._reason(error)}", {**log, "error": error})
        return Done(answer, log)

    @staticmethod
    def _reason(error: str) -> str:
        return {"unreachable": "n8nにつながりません。", "auth": "n8nの合言葉が違います。",
                "missing": "n8nのワークフローが動いていません。"}.get(error, "詳しくはログを見てください。")

    def _post(self, flow: str, body: dict, timeout: float) -> tuple[dict, str]:
        url = self.c["url"].rstrip("/") + f"/ray-{flow}"
        req = urllib.request.Request(url, json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "X-Ray-Token": self.c["token"]})
        try:
            with self.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            error = {401: "auth", 403: "auth", 404: "missing"}.get(e.code, f"http {e.code}")
        except ValueError:
            error = "n8n の返事が JSON ではありません"
        except OSError as e:  # つながらない・時間切れ
            error = "unreachable"
            print(f"n8n につながりません：{e}")
        else:
            if isinstance(data, dict):
                return data, ""
            error = "n8n の返事の形が違います"
        print(f"（n8n の {flow}：{error}）")
        return {}, error
