# 空耳から学び直す（段階2）：Kaggle で動く部分（python -m ray --kaggle run wake で Ray が送る）
# 読むのは Ray が上げた非公開の Dataset の model.onnx（いまの呼び名のモデル）だけ。持ち主の音・特徴は上げていない。
# openWakeWord が公開している「呼び名ではない音」の特徴を取ってきて、いまのモデルに通し、反応しかけたもの（点の高いもの）を
# hard_neg.npy に集める。見分け役は Mac で、これと持ち主の記録から学ぶ。結果は hard_neg.npy と report.json
import glob
import json
import os
import subprocess
import sys
import urllib.request

INPUT = os.environ.get("RAY_KAGGLE_INPUT", "/kaggle/input")
OUTPUT = os.environ.get("RAY_KAGGLE_OUTPUT", "/kaggle/working")
TMP = os.environ.get("RAY_KAGGLE_TMP", "/tmp")
# openWakeWord の学習の Notebook が使っている、公開の特徴（huggingface.co/datasets/davidscripka/openwakeword_features）
URLS = os.environ.get("RAY_WAKE_SOURCES", "https://huggingface.co/datasets/davidscripka/openwakeword_features/"
                      "resolve/main/validation_set_features.npy").split()
FRAMES, DIMS = 16, 96
STRIDE = 4          # 続いた特徴から16コマずつ切り出すときのずらし幅
TOP = 15000         # 点の高い順に残す数
RANDOM = 5000       # ほかに、ばらばらに残す数（いろいろな音を混ぜる）
BATCH = 512

import numpy as np  # noqa: E402

try:
    import onnxruntime as ort
except ImportError:
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", "onnxruntime"], check=True)
    import onnxruntime as ort

models = sorted(glob.glob(os.path.join(INPUT, "**", "model.onnx"), recursive=True))
if not models:
    sys.exit("model.onnx が見つかりません（Dataset がつながっていない）")
sess = ort.InferenceSession(models[0], providers=["CPUExecutionProvider"])
name = sess.get_inputs()[0].name


def score(x):
    """(B, 16, 96) → (B,)。一度に通せないモデルなら1つずつ"""
    try:
        return np.asarray(sess.run(None, {name: x.astype(np.float32)})[0]).reshape(len(x), -1)[:, 0]
    except Exception:  # noqa: BLE001
        return np.array([np.asarray(sess.run(None, {name: w[None].astype(np.float32)})[0]).ravel()[0] for w in x])


def windows(arr):
    """公開の特徴 → 16コマずつの窓を少しずつ返す（(N,16,96) ならそのまま、(コマ,96) なら切り出す）"""
    if arr.ndim == 3 and arr.shape[1:] == (FRAMES, DIMS):
        for i in range(0, len(arr), BATCH):
            yield np.asarray(arr[i:i + BATCH], dtype=np.float32)
    elif arr.ndim == 2 and arr.shape[1] == DIMS:
        starts = np.arange(0, len(arr) - FRAMES, STRIDE)
        for i in range(0, len(starts), BATCH):
            yield np.stack([np.asarray(arr[s:s + FRAMES], dtype=np.float32) for s in starts[i:i + BATCH]])
    else:
        print(f"形が違うので飛ばします：{arr.shape}")


kept, scores, total, sources = [], [], 0, []
rng = np.random.default_rng(0)
for url in URLS:
    path = os.path.join(TMP, os.path.basename(url))
    try:
        if not os.path.exists(path):
            urllib.request.urlretrieve(url, path)
        arr = np.load(path, mmap_mode="r", allow_pickle=False)
    except Exception as e:  # noqa: BLE001
        print(f"取ってこられませんでした：{url}：{e}")
        continue
    sources.append(os.path.basename(url))
    for x in windows(arr):
        s = score(x)
        total += len(x)
        keep = s >= 0.05
        rand = rng.random(len(x)) < RANDOM / 200000
        pick = keep | rand
        if pick.any():
            kept.append(x[pick].astype(np.float16))
            scores.append(s[pick])
if not kept:
    sys.exit("公開の特徴を取ってこられませんでした（Notebook のインターネットが ON か、ログを見てください）")
X, S = np.concatenate(kept), np.concatenate(scores)
order = np.argsort(-S)
top = order[:TOP]
rest = order[TOP:]
if len(rest) > RANDOM:
    rest = rng.choice(rest, RANDOM, replace=False)
pick = np.concatenate([top, rest])
np.save(os.path.join(OUTPUT, "hard_neg.npy"), X[pick], allow_pickle=False)
report = {"windows": int(total), "kept": int(len(pick)), "sources": sources,
          "above_half": int((S >= 0.5).sum()), "max_score": float(S.max())}
with open(os.path.join(OUTPUT, "report.json"), "w", encoding="utf-8") as f:
    json.dump(report, f)
print(report)
