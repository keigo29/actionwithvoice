"""無料枠の多段（Cmd の Notes/音声連携.md「多段ルーティング（2026-12-04 決定）」）

Gemini 無料枠のあとに、OpenAI 互換の無料枠（Groq・Mistral・Cloudflare Workers AI・OpenRouter の無料モデル）を
順に試し、だめなら Claude へ回す。（Cerebras は 2026-07 に無料枠が終わり、GitHub Models は 2026-07-30 に終了したので外した）Claude のトークンは最終手段として温存する。

決まり
- 段は「上限エラー（429）・つながらない・自分では無理（@クロード）なら次へ」だけの単純な仕組み
- 鍵かモデルが無い段は飛ばす。上限に当たった段は、その日（reset_hour で切り替え）は試さない
- 使った回数は store に残す（Ray を起動し直しても数え直さない）。daily_limit の手前で止める
- 機微な内容（お金・仕事・予定・メモ・体調）は渡さない（振り分けは local.py が決める）
- 段の追加・削除は config.toml の [[free.tiers]] で変える。無料枠は突然終わるため
"""

from __future__ import annotations

import json
import time
import os
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import progress

JST_RESET_DEFAULT = 9
USER_AGENT = "ray-desk-assistant/1.0"  # 多くの無料枠は UTC 0時（日本時間9時）に戻る


# 憶測で話しがちな段に足す決まり（Groq が知らない製品を作って説明した。2026-12-11）
# 段の strict = true / false で変える。書いていなければ Groq だけにつける
STRICT_RULES = """
いちばん大事な決まり（ほかの指示より優先する）：憶測で答えないこと。
- 固有名詞（製品、サービス、会社、人、作品、店、場所）についての事実を聞かれたら、答えずに「@検索」とだけ書く
- 数字、日付、料金、仕様、できるできないは、確かでなければ「@検索」とだけ書く
- 持ち主の言うことが正しいか確かめる聞き方（「〜だよね」）には、確かでなければ同意せず「@検索」とだけ書く
- 前の会話にある自分の答えは、正しいとは限らない。それを根拠にしない
- 「おそらく」「一般的には」で穴を埋めて説明を作らない
- あなたは持ち主の記録を1つも持っていない。持ち主本人の様子・習慣・お金・体・睡眠・予定・前に言ったこと・したことを聞かれたら（「最近寝れてる？」「今月ピンチかな？」「前に言ってた店どこだっけ」）、想像で答えず、聞き返しもせず「@クロード」とだけ書く。持ち主が気持ちや出来事を話しているだけなら、これまでどおり話し相手になる"""

# 自分の話を、記録を渡さずに学習しない段へ聞くとき（local._private_outside）。「@クロード」と返れば、要る記録を選ぶ段へ進む
# （2026-12-31：「私はマーベルのキャラで誰に近い？」に、記録を見ずに「特徴は何ですか」と聞き返した）
KNOW_ME_RULES = """
あなたには、持ち主の記録（性格・得意なこと・好み・予定・お金・体・したこと）が渡されていません。レイは別に持っています。
- 持ち主がどんな人か・何をしてきたかを知らないと答えられない質問（「私は誰に似てる？」「俺に向いてる仕事は？」「私の強みは？」）は、聞き返さず、想像もせず、「@クロード」とだけ書く
- 悩み・気持ち・出来事を話しているだけのときと、だれにでも当てはまる助言で足りる相談には、「@クロード」と書かず、これまでどおり自分で答える"""

# 「〇〇とは」「〇〇と〇〇の違い」と聞かれたとき（route.explain_ask）に足す決まり。上の決まりで、よく知られた言葉まで「@検索」にしない
EXPLAIN_RULES = """
この質問は、言葉の説明です（上の決まりより、こちらを優先する）
- 広く知られた言葉・サービス・道具・言語で、確かに知っているものは「@検索」にせず、自分で答える
- 1文で終わらせない。何のためのものか・何ができるか・どんなときに使うかを話す
- 最初の行に、画面の指示をかならず書く。かならず改行し、その下に話す文を書く（画面の指示だけで終わらない）
- 人の名前・会社・作品・日付・出来事は、確かに知っているものだけを言う。少しでもあやしければ言わずに済ませる（枚数を増やすために作らない）
- 値段・版・日付・最新の数は言わない。知らない名前や、似た名前のものと迷うときは、作らずに「@検索」とだけ書く"""

WAIT_HERE = 6.0   # 上限がこの秒数以下で戻るなら、その場で待ってもう一度聞く（Codex に回すと12秒かかり、答えも短い。2026-12-31）
SHORT_REST = 3600 # 429 の retry-after がこの秒数以下なら、その日は止めずに少し休むだけ


def retry_after(e: urllib.error.HTTPError) -> float | None:
    """429 の「何秒後に戻るか」。書いていなければ None"""
    try:
        v = (e.headers or {}).get("retry-after")
        return max(0.0, float(v)) if v is not None else None
    except (TypeError, ValueError):
        return None


def tokens(messages: list[dict]) -> int:
    """だいたいのトークンの数（多めに見積もる）：英数字は4字で1、日本語は1字で0.8"""
    text = "".join(m["content"] for m in messages)
    ascii_ = sum(ch < "\x80" for ch in text)
    return int(ascii_ / 4 + (len(text) - ascii_) * 0.8)


class FreeTierBrain:
    """OpenAI 互換の chat/completions を、段の順に試す。答えた段の名前は last_by に残す"""

    def __init__(self, cfg: dict, urlopen=urllib.request.urlopen, now=None, env: dict | None = None,
                 store: Path | None = None):
        from .local import JST, _Cancelable  # 循環 import を避ける

        self._cancel = _Cancelable()
        self.cfg = cfg
        self.c = cfg.get("free", {})
        self.urlopen = urlopen
        self.now = now or (lambda: datetime.now(JST))
        self.env = os.environ if env is None else env
        self.store = store
        self.state: dict[str, dict] = {}  # 段の名前 → {"day", "count", "exhausted"}
        self.rest: dict[str, datetime] = {}  # 段の名前 → この時刻まで休む（1分あたりの上限。ファイルには残さない）
        self.last_by: str | None = None
        self.last_usage: dict | None = None
        self.tried: list[dict] = []       # 最後に試した段と結果（ログ用）
        self._load()

    # ------------------------------------------------------------ 段と枠

    def tiers(self) -> list[dict]:
        return [t for t in self.c.get("tiers", []) if t.get("enabled", True) and t.get("name")]

    def key(self, tier: dict) -> str:
        return tier.get("api_key") or (self.env.get(tier["key_env"], "") if tier.get("key_env") else "")

    def url(self, tier: dict) -> str:
        """URL の {名前} は環境変数で埋める（Cloudflare のアカウント ID など）。足りなければ空"""
        try:
            return tier.get("url", "").format_map(self.env)
        except (KeyError, ValueError):
            return ""

    def _day(self, tier: dict):
        hour = tier.get("reset_hour", JST_RESET_DEFAULT)
        return (self.now() - timedelta(hours=hour)).date().isoformat()

    def _st(self, tier: dict) -> dict:
        st = self.state.setdefault(tier["name"], {})
        day = self._day(tier)
        if st.get("day") != day:
            st.clear()
            st.update(day=day, count=0, exhausted=False)
        return st

    def ready(self, tier: dict) -> bool:
        if not (self.c.get("enabled", True) and self.key(tier) and tier.get("model") and self.url(tier)):
            return False
        if tier["name"] in self.rest and self.now() < self.rest[tier["name"]]:
            return False  # 1分あたりの上限で、少し休んでいる
        st = self._st(tier)
        limit = tier.get("daily_limit", 0)
        return not st["exhausted"] and not (limit and st["count"] >= limit)

    def no_training(self) -> list[str]:
        """送った文を学習に使わないと確かめた段の名前（[free] tiers の no_training = true）。試す順（[free] cmd_first が先）"""
        first = self.c.get("cmd_first", [])
        names = [t["name"] for t in self.tiers() if t.get("no_training") is True]
        return sorted(names, key=lambda n: first.index(n) if n in first else len(first))  # 同じ順位なら、段の並びのまま

    def available(self) -> list[dict]:
        self._load()  # 別に動いている Ray（iPhone 用）が使った分も数える
        return [t for t in self.tiers() if self.ready(t)]

    def _load(self) -> None:
        if not (self.store and self.store.exists()):
            return
        try:
            data = json.loads(self.store.read_text())
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            for name, st in data.items():
                if isinstance(st, dict) and "day" in st:
                    self.state[name] = {"day": st["day"], "count": int(st.get("count", 0)),
                                        "exhausted": bool(st.get("exhausted"))}

    def _save(self) -> None:
        if not self.store:
            return
        try:
            self.store.write_text(json.dumps(self.state, ensure_ascii=False))
        except OSError:
            pass

    def usage(self) -> list[dict]:
        """画面やチェック用：段ごとの今日の回数"""
        out = []
        for t in self.tiers():
            st = self._st(t)
            out.append({"name": t["name"], "count": st["count"], "limit": t.get("daily_limit", 0),
                        "exhausted": st["exhausted"], "ready": self.ready(t)})
        return out

    # ------------------------------------------------------------ 聞く

    def handed_off(self) -> bool:
        """最後に試した段が「自分では無理」と返したか"""
        return bool(self.tried) and self.tried[-1]["result"] == "handoff"

    def ask(self, history: list[tuple[str, str]], text: str, on_text: Callable[[str], None],
            max_tiers: int | None = None, data: str = "", cut=None, only=None, skip=None,
            timeout: float | None = None, screen: bool = False, facts: str = "") -> str | None:
        """screen：Cmd の記録を渡して答えさせる（local._stage_safe_cmd）。Codex と同じ画面の決まり（予定・体重・筋トレ・家計の
        画面は Ray が記録から描く）を渡し、段に cmd_model があればそのモデルを使う（雑談の速いモデルより確かなもの）"""
        """答えた文をつないで返す。どの段も答えなければ None（まだ何も話していない）
        timeout：返事が始まるまで待つ秒数（段ごとの timeout が無いとき。チャットは声より長く待つ）"""
        from . import facts as wiki
        from .local import GEMINI_PROMPT, brief_ask, chatting, explain_title, for_chat, length_rules, lengthen, now_line, screen_lite, speak_rules

        self.last_by, self.last_usage, self.tried = None, None, []
        self.wants_search = False  # 最後の段が「@検索」（今の情報を調べないと答えられない）と返した
        system = GEMINI_PROMPT.format(rules=speak_rules(), data=(
            f"\n持ち主の記録（これを元に答える。数は書いてあるものをそのまま使い、自分で計算しない。無いことは無いと言う）：\n{data}"
            if data else ""))
        # Gemini と同じく、説明や手順には画面（手順・表・図）をつける
        if screen and self.cfg.get("ui", {}).get("enabled", True):
            from .brain import SCREEN_PROMPT
            system += "\n" + SCREEN_PROMPT + ("" if data else KNOW_ME_RULES)
        else:
            system += screen_lite(self.cfg, data)
        explain = "" if data else explain_title(text)
        # 記録を渡した答え・自分の話（screen）は、それぞれの決まりのまま。「手短に」だけはどれにも効かせる
        length = length_rules(self.cfg, text) if brief_ask(text) or not (data or screen) else ""
        if facts == wiki.NONE:
            length = ""
        title = explain if self.cfg.get("ui", {}).get("enabled", True) and not chatting() else ""
        messages = [{"role": "system", "content": for_chat(system)}]
        for q, a in history[-self.c.get("history", 6):]:
            messages += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        messages.append({"role": "user", "content": text})
        tiers = [t for t in self.available()
                 if (only is None or t["name"] in only) and (skip is None or t["name"] not in skip)]
        if only is not None:
            tiers.sort(key=lambda t: list(only).index(t["name"]))  # 渡された順に試す
        for tier in tiers[: max_tiers if max_tiers is not None else None]:
            if cut is not None and cut.is_set():
                break
            progress.step(f"{tier['name'].capitalize()} に聞いています")
            sent = messages
            if tier.get("strict", tier["name"] == "groq") and not data:  # 記録を渡したときは「記録を1つも持っていない」が逆になる
                sent = [{"role": "system", "content": messages[0]["content"] + STRICT_RULES}] + messages[1:]
            if explain and facts != wiki.NONE:
                sent = [{"role": "system", "content": sent[0]["content"] + for_chat(EXPLAIN_RULES)}] + sent[1:]
            if facts:  # ウィキペディアの資料（facts.py）
                note = wiki.NONE_RULES if facts == wiki.NONE else wiki.RULES + facts
                sent = [{"role": "system", "content": sent[0]["content"] + note}] + sent[1:]
            if length:
                system, ask = lengthen(sent[0]["content"], text, length)
                sent = [{"role": "system", "content": system}, *sent[1:-1], {"role": "user", "content": ask}]
            # 時刻はいちばん後ろ：その前の決まりが毎回同じになり、Groq のキャッシュが効く（効いた分は1分あたりの上限に数えない）
            sent = [{"role": "system", "content": sent[0]["content"] + now_line(self.now())}, *sent[1:]]
            if "gpt-oss" in tier["model"] and not chatting():
                tier = {**tier, "max_tokens": max(2048, tier.get("max_tokens", 1024))}  # 何枚かのプレゼンは、考える分も入れると 1024 では切れる
            if screen and tier.get("cmd_model"):
                tier = {**tier, "model": tier["cmd_model"]}
                if "gpt-oss" in tier["model"]:
                    # 記録が長いと、考えるだけで字数を使い切り、答えが空になった（2026-12-31：家計2か月分で15〜22秒かけて何も出なかった）
                    tier["body"] = {"reasoning_effort": "low", **tier.get("body", {})}
                    tier["max_tokens"] = max(2048, tier.get("max_tokens", 1024))
            if data and tier.get("tpm") and tokens(sent) + tier.get("max_tokens", 1024) > tier["tpm"]:
                # 1分あたりの上限に入りきらない：記録を切って渡すと、足りないまま答えてしまう。送らずに次へ
                print(f"{tier['name']} には記録が長すぎるので、次に回します")
                self.tried.append({"name": tier["name"], "result": "too_long"})
                continue
            answer = self._run(tier, sent, on_text, timeout, title)
            rest = self.rest.get(tier["name"])
            left = (rest - self.now()).total_seconds() if self._last_result == "limit" and rest else 0
            if not answer and 0 < left <= WAIT_HERE:
                progress.step(f"{tier['name'].capitalize()} を{left:.0f}秒待っています")
                if not self._pause(left, cut):
                    self.rest.pop(tier["name"], None)
                    answer = self._run(tier, sent, on_text, timeout, title)
            if not answer:
                progress.step(f"{tier['name'].capitalize()} は答えられませんでした")
            self.tried.append({"name": tier["name"], "result": "ok" if answer else self._last_result})
            if answer:
                self.last_by = tier["name"]
                return answer
            if self._spoke:
                return None  # 途中まで話したら、次の段で言い直さない
        return None

    def summarize(self, system: str, history: list[tuple[str, str]], text: str, on_text: Callable[[str], None],
                  only: list[str] | None = None, cut=None) -> str | None:
        """検索結果の要約（search.py の予備。Gemini が止まったとき）。system は検索結果入りの指示。答えなければ None"""
        self.last_by, self.tried = None, []
        messages = [{"role": "system", "content": system}]
        for q, a in history[-self.c.get("history", 6):]:
            messages += [{"role": "user", "content": q}, {"role": "assistant", "content": a}]
        messages.append({"role": "user", "content": text})
        for tier in [t for t in self.available() if only is None or t["name"] in only]:
            if cut is not None and cut.is_set():
                break
            progress.step(f"{tier['name'].capitalize()} でまとめています")
            answer = self._run(tier, messages, on_text)
            self.tried.append({"name": tier["name"], "result": "ok" if answer else self._last_result})
            if answer:
                self.last_by = tier["name"]
                return answer
            if self._spoke:
                return None
        return None

    def _pause(self, sec: float, cut=None) -> bool:
        """少し待つ。待つ間に止められたら True"""
        if cut is not None:
            return cut.wait(sec)
        time.sleep(sec)
        return False

    def _run(self, tier: dict, messages: list[dict], on_text: Callable[[str], None],
             timeout: float | None = None, title: str = "") -> str | None:
        from .local import _read_stream, _Sentences

        self._last_result, self._spoke = "error", False
        st = self._st(tier)
        st["count"] += 1
        self._save()
        body = {"model": tier["model"], "messages": messages, "stream": True,
                "temperature": tier.get("temperature", 0.1 if tier["name"] == "groq" else 0.3), "max_tokens": tier.get("max_tokens", 1024)}
        body.update(tier.get("body", {}))  # 段ごとの追加（Groq の gpt-oss の考える量など）
        # User-Agent：Groq は Python の既定（Python-urllib）を Cloudflare で弾く（403・error code 1010）
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.key(tier)}",
                   "User-Agent": USER_AGENT}
        headers.update(tier.get("headers", {}))
        req = urllib.request.Request(self.url(tier), json.dumps(body).encode(), headers=headers)
        try:
            resp = self.urlopen(req, timeout=tier.get("timeout", timeout or self.c.get("timeout", 10)))
        except urllib.error.HTTPError as e:
            wait = retry_after(e)
            if e.code == 429 and wait is not None and wait <= SHORT_REST:
                # 1分あたりの上限（Groq は1分8,000トークン）：すぐ戻るので、その間だけ休む。その日は止めない
                self.rest[tier["name"]] = self.now() + timedelta(seconds=wait + 1)
                print(f"{tier['name']} の1分あたりの上限に当たりました（{wait:.0f}秒休みます）")
                self._last_result = "limit"
            elif e.code == 429:
                print(f"{tier['name']} の無料枠の上限に当たりました（今日はこの段を飛ばします）")
                st["exhausted"] = True
                self._save()
                self._last_result = "limit"
            else:
                print(f"{tier['name']} がエラーを返しました（{e.code}）")
                self._last_result = f"http_{e.code}"
            return None
        except (OSError, ValueError) as e:
            print(f"{tier['name']} につながりません：{e}")
            return None
        self._cancel._hold(resp)
        usage = None

        def piece_of(line: str) -> str | None:
            nonlocal usage
            if not line.startswith("data:"):
                return ""
            payload = line[5:].strip()
            if payload == "[DONE]":
                return None
            ev = json.loads(payload)
            if ev.get("usage"):
                usage = ev["usage"]
            choice = (ev.get("choices") or [{}])[0]
            content = (choice.get("delta") or {}).get("content")
            # Cloudflare は、数だけの切れはし（「190000」など）を、文字でなく数として返すことがある（2026-12-21：
            # 家計の答えの途中で「str に int は足せない」で止まった）
            return "" if content is None else str(content)

        out = _Sentences(on_text, title)
        try:
            answer = _read_stream(resp, out, piece_of, f"{tier['name']} ")
        finally:
            self._cancel._hold(None)
        self._spoke = bool(out.spoken)
        self.wants_search = out.wants_search
        if usage:
            self.last_usage = {"input": usage.get("prompt_tokens", 0), "output": usage.get("completion_tokens", 0),
                               "tier": tier["name"]}
        self._last_result = "ok" if answer else "handoff"
        return answer

    def plain(self, prompt: str, max_tokens: int = 700, timeout: float = 6, tiers: int = 2) -> str:
        """会話ではない短い頼み（値の読み取りなど）を、学習に使わない段だけに聞く。答えられなければ空"""
        ok = self.no_training()
        for tier in sorted((t for t in self.available() if t["name"] in ok), key=lambda t: ok.index(t["name"]))[:tiers]:
            body = {"model": tier.get("cmd_model") or tier["model"], "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0, "max_tokens": max_tokens, **tier.get("body", {})}
            if "gpt-oss" in body["model"]:
                body["reasoning_effort"] = "low"  # 考えこむと6秒を超えた。少なくしても、ログの言い方20件の読み取りは全部合った（2026-12-31）
            req = urllib.request.Request(self.url(tier), json.dumps(body).encode(), headers={
                "Content-Type": "application/json", "Authorization": f"Bearer {self.key(tier)}", "User-Agent": USER_AGENT,
                **tier.get("headers", {})})
            self.count(tier)
            try:
                with self.urlopen(req, timeout=timeout) as r:
                    choice = json.loads(r.read())["choices"][0]
                out = str(choice["message"].get("content") or "").strip()
            except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as e:
                print(f"（{tier['name']} で読み取れませんでした：{getattr(e, 'code', type(e).__name__)}）")
                continue
            if out:
                return out
        return ""

    def count(self, tier: dict) -> None:
        """1回使ったことを数える（声で書く dictate.py など、ask を通らない頼み）"""
        self._st(tier)["count"] += 1
        self._save()

    def cancel(self) -> None:
        self._cancel.cancel()
