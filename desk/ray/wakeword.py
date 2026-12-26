"""呼び名「オーケーレイ」「レイ、起きて」のモデルを作る（Kaggle で学習する。2026-12-15。長い呼び名にしたのは 2026-12-16）

  python -m ray --wake-record             持ち主の声で呼び名を録る（~/.ray/wake/voice。1回3.5秒×40回）
  python -m ray --kaggle run wakeword     Mac の声で作った音と、持ち主の声（5回に4回分）を非公開の Dataset に上げて、Kaggle で学習を始める
  python -m ray --kaggle status wakeword  様子を見る
  python -m ray --kaggle fetch wakeword   できたモデルを取ってきて、学習に使っていない Mac の声で試験する
  python -m ray --kaggle use wakeword     試験に通ったモデルを ~/models/ray.onnx に置く（前のものは残す）

決まり
- 上げるのは、Mac の読み上げの声（say）で作った音と、--wake-record で録った持ち主の呼び名の声（本人がよいと言った。2026-12-17）だけ。
  持ち主の声は5回に1回分を上げずに残し、試験に使う。ほかの記録・特徴は上げない
- Kaggle では、Piper の読み上げ（英語 904人・日本語 2人）で「OK Ray」「オーケーレイ」「レイ、起きて」を足し、openWakeWord が公開している
  「呼び名ではない音」の特徴と見比べて学ぶ（kaggle/wakeword/train_body.py）
- 試験に使う Mac の声（TEST_VOICES）は上げない。取ってきたモデルは、その声で呼び名に反応するか・似た言葉に反応しないかを見る
- 取ってきたものは信用しない：大きさ・入出力の形を確かめてから使う
"""

from __future__ import annotations

import io
import itertools
import shutil
import subprocess
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

SR = 16000
JA_VOICES = ["Eddy", "Flo", "Grandma", "Grandpa", "Kyoko", "Reed", "Rocko", "Sandy", "Shelley"]
EN_VOICES = ["Albert", "Daniel", "Fred", "Junior", "Karen", "Kathy", "Ralph", "Samantha"]
TEST_VOICES = {"Reed", "Sandy", "Karen"}  # Kaggle に上げず、取ってきたモデルの試験だけに使う
RATES = [130, 160, 190, 220, 250]

# 「レイ」だけだと1音節で短く、「メイ」「プレイ」「永遠」にも反応した（2026-12-16 の試験）。2つの言い方のどちらでも起きる
POS_JA = ["オーケー、レイ", "オーケーレイ", "オッケーレイ", "オッケー、レイ。", "レイ、起きて", "レイ起きて", "れい、おきて。"]
POS_EN = ["OK Ray", "Okay, Ray.", "Okay Ray!"]
# 呼び名ではない言葉。呼び名の一部だけ（レイ・オーケー・起きて）、音が近いもの（冷蔵庫・きれい・プレイ）、ふだん Ray に言うこと
NEG_JA = """レイ れい ねえレイ ヘイレイ オーケー オッケー 起きて おきて 早く起きて ねえ起きて もう起きた オーケーです
オッケーです 了解 冷蔵庫開けて レイアウト変えて 礼を言う 例を挙げて ケイ起きて メイ起きて オーケーベイ
冷蔵庫 きれい きれいだね 例えば プレイ レイアウト 零点 礼儀 令和 幽霊 冷静に 冷たい 冷房
エイ ケイ セイ メイ ベイ ヘイ デイ ネイ テイ ゲイ レー レン レモン 練習 連絡 レース レシピ レベル
はい いいえ ええと うん そうだね なるほど ありがとう おはよう おやすみ こんにちは お疲れ様です
今日の天気は 明日の予定を教えて 音楽をかけて タイマーを三分 電気を消して 何時ですか
カメラで見て ブラウザを開いて ユーチューブを再生して ちょっと待って もう一回言って
ジャービス ヘイジャービス アレクサ ヘイシリ オッケーグーグル
グレイ スプレー トレイ ブレイク ドレイン クレイ フレーズ レイヤー レーダー レート
例の件 お礼 失礼します 整列 霊感 零度 冷凍 冷やし 励ます 麗しい 鈴木
きれいな夜景ですね 冷蔵庫に牛乳ある プレイリストを流して レイアウトを直して
それでいいよ 例のやつ見せて 冷めちゃった 部屋がきれいになった 野球のプレイ
ラーメン 来週 ライト ルール ロード リスト レジ 列車 歴史 恋愛 連休 れんこん
声 映画 英語 営業 永遠 計画 経験 成績 制度 名刺 明治 平成 定時 丁寧""".split()
NEG_EN = """ray okay wake up play pray grey gray tray rain raise race rate rail radio relay replay array okay
hello hey today maybe they way say stay day alexa computer weather music""".split() + ["hey jarvis"]

MAX_ONNX_BYTES = 2 * 1024 * 1024
MIN_RECALL = 0.8     # 試験の合格ライン：試験の声の呼び名に、この割合以上反応する
MAX_FALSE = 0.1      # 試験の声の似た言葉・ふだんの言葉に反応する割合が、これ以下
THRESHOLD = 0.5      # 試験で「反応した」とみなす点（[wake] threshold の既定と同じ）
KEEP_OLD = 3
VOICE_PHRASES = [("ok", "オーケーレイ"), ("okite", "レイ、起きて")]
VOICE_STYLES = ["ふつうに", "早口で", "小さめの声で", "ゆっくり", "少し離れて"]
VOICE_SEC = 3.5      # 1回の録音の長さ
VOICE_HOLD = 5       # 持ち主の声の、この数に1つは Kaggle に上げずに試験に回す
MAX_CANDIDATES = 6   # Kaggle から取ってきて試す候補の数の上限


def models_dir() -> Path:
    return Path("~/models").expanduser()


def target_path() -> Path:
    return models_dir() / "ray.onnx"


# ------------------------------------------------------------ Mac の声で音を作る
def clip_jobs(test: bool = False):
    """(名前, 声, 速さ, 言葉)。test=True で試験の声だけ、False で上げる声だけ"""
    def keep(v):
        return (v in TEST_VOICES) == test
    for v, r, (i, t) in itertools.product(JA_VOICES, RATES, enumerate(POS_JA)):
        if keep(v):
            yield f"pos__{v}_{r}_{i}", v, r, t
    for v, r, (i, t) in itertools.product(EN_VOICES, RATES, enumerate(POS_EN)):
        if keep(v):
            yield f"pos__{v}_{r}_e{i}", v, r, t
    for v, r, (i, t) in itertools.product(JA_VOICES, (150, 220), enumerate(NEG_JA)):
        if keep(v):
            yield f"neg__{v}_{r}_{i}", v, r, t
    for v, r, (i, t) in itertools.product(EN_VOICES, (150, 220), enumerate(NEG_EN)):
        if keep(v):
            yield f"neg__{v}_{r}_e{i}", v, r, t


def read_wav(data: bytes):
    import numpy as np
    with wave.open(io.BytesIO(data)) as w:
        if w.getframerate() != SR or w.getsampwidth() != 2 or w.getnchannels() != 1:
            raise ValueError("16kHz・16bit・モノラルではない音です")
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


def say_clip(voice: str, rate: int, text: str, run=subprocess.run):
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "a.wav"
        run(["say", "-v", voice, "-r", str(rate), "-o", str(p), "--data-format=LEI16@16000", text],
            check=True, capture_output=True, timeout=30)
        return read_wav(p.read_bytes())


def make_clips(test: bool = False, workers: int = 8) -> dict:
    """{名前: int16 の音}。声が入っていない Mac では、その声を飛ばす"""
    jobs = list(clip_jobs(test))

    def one(job):
        name, v, r, t = job
        try:
            return name, say_clip(v, r, t)
        except (subprocess.SubprocessError, OSError, ValueError):
            return name, None
    with ThreadPoolExecutor(workers) as ex:
        out = dict(ex.map(one, jobs))
    clips = {k: a for k, a in out.items() if a is not None and len(a) > SR // 10}
    if not any(k.startswith("pos__") for k in clips):
        raise ValueError("Mac の読み上げの声で音を作れませんでした（say が使えるか確かめてください）")
    return clips


def voice_dir() -> Path:
    return Path.home() / ".ray" / "wake" / "voice"


def trim_speech(a, pad_sec: float = 0.25):
    """声のあるところだけ（前後に pad_sec 足す）。声が無い・長すぎる・割れているときは None"""
    import numpy as np
    a = np.asarray(a, dtype=np.int16)
    f = 320  # 20ms
    n = len(a) // f
    if n == 0:
        return None
    lv = np.sqrt(np.mean(a[:n * f].reshape(n, f).astype(np.float64) ** 2, axis=1))
    floor = max(300.0, float(np.percentile(lv, 20)) * 4)
    loud = np.flatnonzero(lv > floor)
    if len(loud) < 5:  # 0.1 秒も声が無い
        return None
    s, e = loud[0] * f, (loud[-1] + 1) * f
    if (e - s) / SR > 2.5 or np.abs(a[s:e]).max() >= 32700:
        return None
    pad = int(pad_sec * SR)
    return a[max(0, s - pad):min(len(a), e + pad)]


def save_voice(path: Path, a) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(a.tobytes())


def record_voice(n: int = 20, rec=None, say=print) -> int:
    """持ち主の声で呼び名を n 回ずつ録る。言い方を少しずつ変えてもらう。録れた数を返す"""
    import time
    if rec is None:
        import sounddevice as sd

        def rec(sec):
            a = sd.rec(int(sec * SR), samplerate=SR, channels=1, dtype="int16")
            sd.wait()
            return a[:, 0]
    d = voice_dir()
    d.mkdir(parents=True, exist_ok=True)
    kept = 0
    say("Ray を止めてから録ってください（Ray が返事をすると、その声も入ります）。")
    for key, text in VOICE_PHRASES:
        for i in range(n):
            style = VOICE_STYLES[i * len(VOICE_STYLES) // n]
            for _ in range(3):  # 録れなかったら2回まで言い直してもらう
                say(f"（{i + 1}/{n}）{style}「{text}」と言ってください")
                a = trim_speech(rec(VOICE_SEC))
                if a is not None:
                    save_voice(d / f"{key}-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.wav", a)
                    kept += 1
                    break
                say("  うまく録れませんでした（声が小さい・長い・大きすぎる）。もう一度どうぞ")
            time.sleep(0.3)
    say(f"{kept}回分を {d} に残しました。python -m ray --kaggle run wakeword で学習に使います")
    return kept


def user_clips(test: bool) -> dict:
    """持ち主の声 {名前: int16}。test=True は試験に回す分（Kaggle に上げない）、False は学びに上げる分"""
    out = {}
    for i, p in enumerate(sorted(voice_dir().glob("*.wav"))):
        if (i % VOICE_HOLD == 0) != test:
            continue
        try:
            out[p.stem] = read_wav(p.read_bytes())
        except (OSError, ValueError, wave.Error):
            continue
    return out


def oww_resource(name: str) -> Path:
    import openwakeword
    p = Path(openwakeword.__file__).parent / "resources" / "models" / name
    if not p.is_file():
        raise ValueError(f"openWakeWord の {name} がありません（python -c 'import openwakeword.utils as u; u.download_models()'）")
    return p


def prepare_dataset(d: Path, slug: str, user: str) -> int:
    """Dataset のフォルダ：Mac の声の音（mac_clips.npz）と、特徴を作るモデル2つ（Mac とそろえる）"""
    import json

    import numpy as np
    clips = make_clips(test=False)
    clips.update({f"upos__{k}": a for k, a in user_clips(test=False).items()})  # 持ち主の声（Kaggle で何度も混ぜて増やす）
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    np.savez_compressed(d / "mac_clips.npz", **clips)
    for name in ("melspectrogram.onnx", "embedding_model.onnx"):
        shutil.copy(oww_resource(name), d / name)
    meta = {"title": slug, "id": f"{user}/{slug}", "licenses": [{"name": "other"}]}
    (d / "dataset-metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return len(clips)


# ------------------------------------------------------------ 取ってきたモデルを確かめる・試す
def check_onnx(path: Path) -> None:
    """大きさと入出力の形（1×16×96 → 1×1）を確かめる。違えば ValueError"""
    if not path.is_file() or path.is_symlink():
        raise ValueError("model.onnx がありません")
    if path.stat().st_size > MAX_ONNX_BYTES:
        raise ValueError("model.onnx が大きすぎます")
    import numpy as np
    import onnxruntime as ort
    try:
        s = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    except Exception as e:  # noqa: BLE001  onnxruntime は自分の例外を出す
        raise ValueError(f"model.onnx を読めません：{str(e)[:120]}") from e
    inp, out = s.get_inputs(), s.get_outputs()
    if len(inp) != 1 or list(inp[0].shape)[1:] != [16, 96] or len(out) != 1 or list(out[0].shape)[1:] != [1]:
        raise ValueError("model.onnx の形が openWakeWord の呼び名のモデルと違います")
    try:
        y = s.run(None, {inp[0].name: np.zeros((1, 16, 96), dtype=np.float32)})[0]
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"model.onnx を動かせません：{str(e)[:120]}") from e
    if y.shape != (1, 1) or not (0 <= float(y[0, 0]) <= 1):
        raise ValueError("model.onnx の出す点が 0〜1 ではありません")


def score_clip(model, audio, pad_sec: float = 1.0) -> float:
    """前後に静かな音を足して、少しずつ流したときの一番高い点（Ray が聞くときと同じ流し方）"""
    import numpy as np
    rng = np.random.default_rng(0)
    pad = (rng.normal(0, 30, int(SR * pad_sec))).astype(np.int16)
    x = np.concatenate([pad, audio, pad])
    model.reset()
    best = 0.0
    for i in range(0, len(x) - 1280 + 1, 1280):
        best = max(best, max(model.predict(x[i:i + 1280]).values(), default=0.0))
    model.reset()
    return float(best)


def test_model(path: Path, clips: dict | None = None, threshold: float = THRESHOLD) -> dict:
    """試験の声（Kaggle に上げていない）で：呼び名に反応した割合・それ以外に反応した割合"""
    from openwakeword.model import Model
    clips = clips if clips is not None else make_clips(test=True)
    model = Model(wakeword_models=[str(path)], inference_framework="onnx")
    pos = [score_clip(model, a) for k, a in clips.items() if k.startswith("pos__")]
    mine = [score_clip(model, a) for k, a in clips.items() if k.startswith("you__")]
    neg = {k: score_clip(model, a) for k, a in clips.items() if k.startswith("neg__")}
    recall = sum(s >= threshold for s in pos) / max(1, len(pos))
    false = sum(s >= threshold for s in neg.values()) / max(1, len(neg))
    worst = sorted(neg.items(), key=lambda kv: -kv[1])[:5]
    return {"recall": round(recall, 3), "false_rate": round(false, 3), "pos": len(pos), "neg": len(neg),
            "threshold": threshold,
            "passed": recall >= MIN_RECALL and false <= MAX_FALSE and (not mine or sum(s >= threshold for s in mine) >= MIN_RECALL * len(mine)),
            "your_recall": round(sum(s >= threshold for s in mine) / len(mine), 3) if mine else None, "yours": len(mine),
            "worst_neg": [[k, round(v, 3)] for k, v in worst]}


def choose(results: dict) -> tuple[str, dict]:
    """候補の試験結果 {ファイル名: test_model の結果} → 使うもの。合格のうち一番よく反応するもの。
    合格が無ければ、反応の割合からほかの言葉への反応の割合を引いた値が一番大きいもの"""
    if not results:
        raise ValueError("試せるモデルがありません")
    passed = {k: v for k, v in results.items() if v["passed"]}
    pool = passed or results

    def hit(v):  # 持ち主の声の試験があれば、Mac の声と半々で見る
        return v["recall"] if v.get("your_recall") is None else (v["recall"] + v["your_recall"]) / 2
    return max(pool.items(), key=lambda kv: (hit(kv[1]) - (0 if passed else kv[1]["false_rate"]),
                                              -kv[1]["false_rate"]))


def neg_text(name: str) -> str:
    """neg__Reed_150_12 → 言葉（試験の結果を読みやすく）"""
    try:
        idx = name.rsplit("_", 1)[1]
        return NEG_EN[int(idx[1:])] if idx.startswith("e") else NEG_JA[int(idx)]
    except (IndexError, ValueError):
        return name


def describe(r: dict, report: dict | None = None) -> str:
    lines = [f"試験（学習に使っていない Mac の声）：呼び名に {r['recall']:.0%} 反応（{r['pos']}件。合格は{MIN_RECALL:.0%}以上）・"
             f"ほかの言葉に {r['false_rate']:.0%} 反応（{r['neg']}件。合格は{MAX_FALSE:.0%}以下）"]
    if r.get("your_recall") is not None:
        lines.append(f"あなたの声（学びに上げていない {r['yours']}件）：呼び名に {r['your_recall']:.0%} 反応")
    hot = [f"{neg_text(k)}（{v:.2f}）" for k, v in r["worst_neg"] if v >= r["threshold"]]
    if hot:
        lines.append("反応してしまった言葉：" + "、".join(hot))
    if report:
        fp = report.get("fp_per_hour")
        if fp is not None:
            lines.append(f"Kaggle の試験：英語の会話や雑音など約11時間で、空耳 {fp} 回/時（しきい値 {THRESHOLD}）")
    lines.append("合格です。--kaggle use wakeword で ~/models/ray.onnx に置きます" if r["passed"]
                 else "不合格なので、置き換えません")
    return "\n".join(lines)


def install(src: Path) -> str:
    """~/models/ray.onnx に置く。前のものは ~/models/old/ に KEEP_OLD 個まで残す"""
    check_onnx(src)
    dst = target_path()
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        old = dst.parent / "old"
        old.mkdir(exist_ok=True)
        shutil.copy2(dst, old / f"ray-{datetime.now().strftime('%Y%m%d-%H%M%S')}.onnx")
        for p in sorted(old.glob("ray-*.onnx"))[:-KEEP_OLD]:
            p.unlink()
    shutil.copy2(src, dst)
    return str(dst)
