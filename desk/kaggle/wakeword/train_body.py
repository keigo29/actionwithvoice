# 呼び名「オーケーレイ」「レイ、起きて」のモデルを学ぶ：Kaggle で動く部分（python -m ray --kaggle run wakeword で Ray が送る）
# 読むのは Ray が上げた非公開の Dataset だけ：Mac の読み上げの声（say）で作った音（mac_clips.npz）と、特徴を作るモデル2つ。
# mac_clips.npz の upos__ は持ち主が録った呼び名の声（本人がよいと言った。2026-12-17）。何度も混ぜて増やす。ほかの記録は上げていない。
# ここで足すもの（どれも公開）：
# - Piper の読み上げ（huggingface.co/rhasspy/piper-voices）：英語 libritts_r（904人）で「Ray」、日本語 hi_fi_captain（2人）で「レイ」
# - openWakeWord の「呼び名ではない音」の特徴（huggingface.co/datasets/davidscripka/openwakeword_features）：
#   ACAV100M（約2000時間。16コマずつの窓）の一部を学びに、validation_set（約10.7時間の続いた流れ）を空耳の試験に使う
# 結果は model.onnx（openWakeWord の呼び名のモデル。1×16×96 → 1×1）と report.json
import json
import os
import subprocess
import sys
import time
import urllib.request

INPUT = os.environ.get("RAY_KAGGLE_INPUT", "/kaggle/input")
OUTPUT = os.environ.get("RAY_KAGGLE_OUTPUT", "/kaggle/working")
TMP = os.environ.get("RAY_KAGGLE_TMP", "/tmp/ray")
SMALL = os.environ.get("RAY_WAKEWORD_SMALL") == "1"   # Mac で筋道だけ試すとき（数を減らす）
T0 = time.time()

HF = "https://huggingface.co"
VOICES = {"en": "rhasspy/piper-voices/resolve/main/en/en_US/libritts_r/medium/en_US-libritts_r-medium",
          "ja": "rhasspy/piper-voices/resolve/main/ja/ja_JP/hi_fi_captain/medium/ja_JP-hi_fi_captain-medium"}
FEATS = HF + "/datasets/davidscripka/openwakeword_features/resolve/main/"
ACAV = FEATS + "openwakeword_features_ACAV100M_2000_hrs_16bit.npy"
VALID = FEATS + "validation_set_features.npy"
FRAME_SEC = 0.08                    # 特徴の1コマの長さ（validation_set は (コマ, 96) の続いた流れ）
ACAV_CHUNKS = 2 if SMALL else 8     # ACAV のあちこちから取ってくる塊の数
ACAV_CHUNK_ROWS = 5000 if SMALL else 150_000   # 1つの塊の行数（1行 = 16×96 の float16 = 3072 バイト）

POS_EN = ["OK Ray", "Okay Ray", "Okay, Ray.", "OK, Ray!", "Okay Ray?"]
POS_JA = ["オーケー、レイ", "オーケーレイ", "オッケーレイ", "オッケー、レイ。", "オーケー、レイ？",
          "レイ、起きて", "レイ起きて", "れい、おきて。", "レイ、起きて！", "レイ、起きてー"]
NEG_EN = """ray okay wake up play pray grey gray tray rain raise race rate rail radio relay replay array okay hello hey today maybe
they way say stay day alexa computer weather music player prayer greatest railway raven rays rayon
""".split() + ["hey jarvis", "what time is it", "turn on the lights", "play some music", "I'm going to bed",
               "the rain in spain", "a ray of light", "everyday", "okay google", "hey siri"]
# 呼び名の一部だけ（レイ・オーケー・起きて）も、呼び名ではない側に入れる
NEG_JA = """レイ れい レイ。 ねえレイ ヘイレイ おいレイ オーケー オッケー 起きて おきて 早く起きて ねえ起きて もう起きた
オーケーです オッケーです 了解 冷蔵庫開けて レイアウト変えて 礼を言う 例を挙げて ケイ起きて メイ起きて オーケーベイ
冷蔵庫 きれい きれいだね 例えば プレイ レイアウト 零点 礼儀 令和 幽霊 冷静に 冷たい 冷房
エイ ケイ セイ メイ ベイ ヘイ デイ ネイ テイ ゲイ レー レン レモン 練習 連絡 レース レシピ レベル
はい いいえ ええと うん そうだね なるほど ありがとう おはよう おやすみ こんにちは お疲れ様です
今日の天気は 明日の予定を教えて 音楽をかけて タイマーを三分 電気を消して 何時ですか
カメラで見て ブラウザを開いて ユーチューブを再生して ちょっと待って もう一回言って
ジャービス ヘイジャービス アレクサ ヘイシリ オッケーグーグル
グレイ スプレー トレイ ブレイク ドレイン クレイ フレーズ レイヤー レーダー レート
例の件 お礼 失礼します 整列 霊感 零度 冷凍 冷やし 励ます 麗しい 鈴木 プレイリスト
きれいな夜景ですね 冷蔵庫に牛乳ある プレイリストを流して レイアウトを直して
それでいいよ 例のやつ見せて 冷めちゃった 部屋がきれいになった 野球のプレイ
ラーメン 来週 ライト ルール ロード リスト レジ 列車 歴史 恋愛 連休 れんこん
声 映画 英語 営業 永遠 計画 経験 成績 制度 名刺 明治 平成 定時 丁寧 ゼロ ねえ おい ちょっと
""".split() + ["今日はいい天気ですね", "冷蔵庫の中を見て", "それはきれいだ", "例えばこういうこと",
               "ゲームをプレイする", "オーケー、わかった", "朝だよ起きて", "レイちゃん", "そのレイアウトでオーケー", "ありがとうございました", "明日は雨が降るかな", "ちょっと静かにして"]

N_EN_POS = 600 if SMALL else 6000
N_JA_POS = 200 if SMALL else 4000
N_EN_NEG = 300 if SMALL else 4000
N_JA_NEG = 300 if SMALL else 4000
USER_AUG = 5 if SMALL else 150     # 持ち主の声1つを、何通りに混ぜて増やすか
CLIP = 32000              # 2秒。特徴にすると16コマ（openWakeWord の呼び名のモデルが見る長さ）
STEPS = 1500 if SMALL else 60000
MAX_NEG_WEIGHT = 1000     # 学びの終わりに向けて、呼び名ではない音の重みをここまで上げる（openWakeWord の学習と同じ考え方）
FP_LIMIT = 3.0            # model.onnx に選ぶところの空耳の上限（回/時）。Ray は反応のあと Whisper で聞き直すので、少しの空耳は止められる
CAND_LIMITS = (1.0, 3.0, 10.0, 30.0)   # ほかに候補として書き出す上限（Mac の試験で選ぶ）
SEED = 1234


def log(*a):
    print(f"[{time.time() - T0:7.0f}s]", *a, flush=True)


def pip(*pkgs, no_deps=False):
    subprocess.run([sys.executable, "-m", "pip", "install", "-q", *(["--no-deps"] if no_deps else []), *pkgs],
                   check=True)


try:
    import piper_tts  # noqa: F401
except ImportError:
    pip("piper-tts[ja]==1.9.1")
try:
    import openwakeword  # noqa: F401
except ImportError:
    pip("openwakeword==0.6.0", no_deps=True)   # 本体の依存の tflite-runtime は新しい Python に無いので入れない
try:
    import onnxruntime  # noqa: F401
except ImportError:
    pip("onnxruntime")
try:
    import onnx  # noqa: F401  torch.onnx.export が使う
except ImportError:
    pip("onnx")

import numpy as np  # noqa: E402
import torch  # noqa: E402
from scipy.signal import resample_poly  # noqa: E402

rng = np.random.default_rng(SEED)
torch.manual_seed(SEED)
os.makedirs(TMP, exist_ok=True)
os.makedirs(OUTPUT, exist_ok=True)
report = {"small": SMALL}


def find(name):
    for root, _, files in os.walk(INPUT):
        if name in files:
            return os.path.join(root, name)
    sys.exit(f"{name} が見つかりません（Dataset がつながっていない）")


def fetch(url, path, start=None, length=None):
    if start is None and os.path.exists(path):
        return path
    req = urllib.request.Request(url)
    if start is not None:
        req.add_header("Range", f"bytes={start}-{start + length - 1}")
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as f:
                while True:
                    b = r.read(1 << 22)
                    if not b:
                        break
                    f.write(b)
            return path
        except OSError as e:
            log("取り直し", url, e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError(f"取ってこられませんでした：{url}")


# ------------------------------------------------------------ 1. 読み上げで音を作る
def piper_clips(lang, texts, n, held):
    """Piper で n 個作る → [(int16 16kHz, 試験に回すか)]。held(spk) が True の話者は試験だけに使う"""
    from piper_tts import PiperVoice, SynthesisConfig
    base = os.path.join(TMP, f"voice-{lang}.onnx")
    if not os.path.exists(base):
        fetch(f"{HF}/{VOICES[lang]}.onnx", base)
        fetch(f"{HF}/{VOICES[lang]}.onnx.json", base + ".json")
    v = PiperVoice.load(base)
    sr, nspk = v.config.sample_rate, max(1, v.config.num_speakers)
    out = []
    for i in range(n):
        spk = int(rng.integers(nspk))
        cfg = SynthesisConfig(speaker_id=spk if nspk > 1 else None,
                              length_scale=float(rng.uniform(0.75, 1.35)),
                              noise_scale=float(rng.uniform(0.4, 1.0)),
                              noise_w_scale=float(rng.uniform(0.5, 1.2)))
        text = texts[int(rng.integers(len(texts)))]
        try:
            a = np.concatenate([c.audio_int16_array for c in v.synthesize(text, cfg)])
        except Exception as e:  # noqa: BLE001
            log("読み上げ失敗", lang, text, e)
            continue
        a = resample_poly(a.astype(np.float32), 16000, sr)
        out.append((np.clip(a, -32768, 32767).astype(np.int16), held(spk, i)))
    return out


t = time.time()
en_held = lambda spk, i: spk % 10 == 0          # noqa: E731  英語は話者の1割を試験だけに
ja_held = lambda spk, i: i % 10 == 0            # noqa: E731  日本語は2人しかいないので、作った音の1割
pos = piper_clips("en", POS_EN, N_EN_POS, en_held) + piper_clips("ja", POS_JA, N_JA_POS, ja_held)
neg = piper_clips("en", NEG_EN, N_EN_NEG, en_held) + piper_clips("ja", NEG_JA, N_JA_NEG, ja_held)
mac = np.load(find("mac_clips.npz"))
user = []  # 持ち主の声：本物の早口の「オケレイ」は読み上げと違う（2026-12-17）
for k in mac.files:
    a = mac[k].astype(np.int16)
    if k.startswith("upos__"):
        user.append((a, False))
    else:
        (pos if k.startswith("pos__") else neg).append((a, False))
report["clips"] = {"pos": len(pos), "neg": len(neg), "mac": len(mac.files), "user": len(user)}
log("読み上げ", report["clips"], f"{time.time() - t:.0f}s")


# ------------------------------------------------------------ 2. 音を混ぜて増やす（雑音・響き・速さ・大きさ）
def colored_noise(n, kind):
    w = rng.normal(0, 1, n)
    if kind == "white":
        return w
    f = np.fft.rfft(w)
    k = np.arange(len(f)) + 1.0
    f /= np.sqrt(k) if kind == "pink" else k
    x = np.fft.irfft(f, n)
    return x / (np.std(x) + 1e-9)


def reverb(x):
    rt = rng.uniform(0.15, 0.7)
    n = int(16000 * rt)
    ir = rng.normal(0, 1, n) * np.exp(-6.9 * np.arange(n) / n)
    ir[0] = 1.0 / max(rng.uniform(0.2, 1.0), 1e-3)
    y = np.convolve(x, ir)[: len(x)]
    return y / (np.max(np.abs(y)) + 1e-9) * np.max(np.abs(x))


babble = [a for a, _ in neg if len(a) > 4000]


def augment(a, positive):
    x = a.astype(np.float32)
    if rng.random() < 0.5:                                   # 速さ（声の高さも少し変わる）
        f = rng.uniform(0.88, 1.12)
        x = resample_poly(x, 100, int(round(100 * f)))
    x = x / (np.max(np.abs(x)) + 1e-9) * 10 ** rng.uniform(-1.6, -0.1) * 32767
    buf = np.zeros(CLIP, dtype=np.float32)
    if len(x) > CLIP and positive:                           # 長い呼び名は、終わりを残す
        buf[:] = x[-CLIP:]
    elif len(x) > CLIP:                                      # 長い言葉は、どこかを切り出す
        s = int(rng.integers(len(x) - CLIP + 1))
        buf[:] = x[s:s + CLIP]
    else:
        end = CLIP - int(rng.uniform(0.0, 0.25) * 16000) if positive else int(rng.integers(len(x), CLIP + 1))
        if len(x) > end:              # 呼び名は終わりのほうにあるので、頭を落とす
            x = x[len(x) - end:]
        buf[end - len(x):end] = x
    if rng.random() < 0.5:
        buf = reverb(buf)
    level = np.sqrt(np.mean(buf ** 2)) + 1e-9
    snr = rng.uniform(3, 30)
    noise = colored_noise(CLIP, rng.choice(["white", "pink", "brown"])) * level / 10 ** (snr / 20)
    if babble and rng.random() < 0.3:                        # 遠くの話し声
        b = babble[int(rng.integers(len(babble)))].astype(np.float32)
        b = np.resize(b, CLIP)
        noise += b / (np.sqrt(np.mean(b ** 2)) + 1e-9) * level / 10 ** (rng.uniform(10, 25) / 20)
    return np.clip(buf + noise, -32768, 32767).astype(np.int16)


from openwakeword.utils import AudioFeatures  # noqa: E402

feat = AudioFeatures(melspec_model_path=find("melspectrogram.onnx"), embedding_model_path=find("embedding_model.onnx"),
                     inference_framework="onnx", ncpu=os.cpu_count() or 4)


def windows(clips, positive, n_aug):
    """→ (学ぶ分, 試験の分)。それぞれ (N, 16, 96) の float16"""
    sets = {False: [], True: []}
    for a, held in clips:
        for _ in range(1 if held else n_aug):
            sets[held].append(augment(a, positive))
    out = []
    for held in (False, True):
        if not sets[held]:
            out.append(np.zeros((0, 16, 96), dtype=np.float16))
            continue
        e = feat.embed_clips(np.stack(sets[held]), batch_size=256, ncpu=os.cpu_count() or 4)
        out.append(e[:, -16:, :].astype(np.float16))
    return out


t = time.time()
pos_tr, pos_te = windows(pos, True, 3)
if user:  # 1つの声を USER_AUG 通りに混ぜる（速さ・大きさ・響き・雑音・置く位置）
    pos_tr = np.concatenate([pos_tr, windows(user, True, USER_AUG)[0]])
neg_tr, neg_te = windows(neg, False, 2)
noise_only = feat.embed_clips(np.stack([augment(np.zeros(1600, dtype=np.int16), False) for _ in range(2000 if not SMALL else 100)]),
                              batch_size=256)[:, -16:, :].astype(np.float16)
neg_tr = np.concatenate([neg_tr, noise_only])
report["windows"] = {"pos_train": len(pos_tr), "pos_test": len(pos_te), "neg_train": len(neg_tr), "neg_test": len(neg_te)}
log("特徴", report["windows"], f"{time.time() - t:.0f}s")

# ------------------------------------------------------------ 3. 公開の「呼び名ではない音」の特徴
t = time.time()
hdr = os.path.join(TMP, "acav-head.bin")
fetch(ACAV, hdr, 0, 4096)
with open(hdr, "rb") as f:
    version = np.lib.format.read_magic(f)
    read = np.lib.format.read_array_header_1_0 if version == (1, 0) else np.lib.format.read_array_header_2_0
    shape, fortran, dtype = read(f)
    offset = f.tell()
rows = shape[0]
row_bytes = int(np.prod(shape[1:])) * np.dtype(dtype).itemsize
acav = []
for c in range(ACAV_CHUNKS):
    start_row = int((rows - ACAV_CHUNK_ROWS) * c / max(1, ACAV_CHUNKS - 1))
    p = os.path.join(TMP, f"acav-{c}.bin")
    fetch(ACAV, p, offset + start_row * row_bytes, ACAV_CHUNK_ROWS * row_bytes)
    acav.append(np.fromfile(p, dtype=dtype).reshape(-1, *shape[1:]).astype(np.float16))
    os.remove(p)
acav = np.concatenate(acav)
valid_path = fetch(VALID, os.path.join(TMP, "valid.npy"))
valid = np.load(valid_path, mmap_mode="r")
if SMALL:
    valid = valid[:20000]
report["acav_rows"] = len(acav)
report["valid_rows"] = len(valid)
log("公開の特徴", acav.shape, valid.shape, f"{time.time() - t:.0f}s")


# ------------------------------------------------------------ 4. 学ぶ（openWakeWord の呼び名のモデルと同じ形）
class Net(torch.nn.Module):
    def __init__(self, dim=64):
        super().__init__()
        self.flat = torch.nn.Flatten()
        self.l1 = torch.nn.Linear(16 * 96, dim)
        self.n1 = torch.nn.LayerNorm(dim)
        self.l2 = torch.nn.Linear(dim, dim)
        self.n2 = torch.nn.LayerNorm(dim)
        self.out = torch.nn.Linear(dim, 1)

    def forward(self, x):
        x = torch.relu(self.n1(self.l1(self.flat(x))))
        x = torch.relu(self.n2(self.l2(x)))
        return torch.sigmoid(self.out(x))


dev = "cuda" if torch.cuda.is_available() else "cpu"
report["device"] = dev
net = Net().to(dev)
opt = torch.optim.Adam(net.parameters(), lr=1e-3)
sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=1e-3, total_steps=STEPS, pct_start=0.1)
P = torch.from_numpy(pos_tr.astype(np.float32)).to(dev)
N = torch.from_numpy(neg_tr.astype(np.float32)).to(dev)
A = torch.from_numpy(acav).to(dev)  # float16 のまま置き、使うときに float32 に


def batch(t_, n):
    return t_[torch.randint(len(t_), (n,), device=dev)].float()


def scores(x, bs=8192):
    net.eval()
    out = []
    with torch.no_grad():
        for i in range(0, len(x), bs):
            out.append(net(torch.from_numpy(np.asarray(x[i:i + bs], dtype=np.float32)).to(dev)).squeeze(1).cpu().numpy())
    net.train()
    return np.concatenate(out) if out else np.zeros(0)


def fp_per_hour(s, th=0.5):
    """続いた窓は1回と数える"""
    hit = s >= th
    return float(np.sum(hit[1:] & ~hit[:-1]) + (hit[0] if len(hit) else 0)) / (len(valid) * FRAME_SEC / 3600)


def stream_scores(flow, bs=8192):
    """続いた流れを、Ray が聞くときと同じく1コマずつずらした16コマの窓にして点をつける"""
    view = np.lib.stride_tricks.sliding_window_view(flow, (16, flow.shape[1]))[:, 0]
    return scores(view, bs)


bce = torch.nn.BCELoss(reduction="none")
saved, history = [], []
t = time.time()
for step in range(STEPS):
    w = 1 + (MAX_NEG_WEIGHT - 1) * min(1.0, step / (0.7 * STEPS))
    xp, xn, xa = batch(P, 128), batch(N, 128), batch(A, 512)
    x = torch.cat([xp, xn, xa])
    y = torch.cat([torch.ones(len(xp)), torch.zeros(len(xn) + len(xa))]).to(dev)
    wt = torch.cat([torch.ones(len(xp)), torch.full((len(xn) + len(xa),), w)]).to(dev)
    loss = (bce(net(x).squeeze(1), y) * wt).mean() / w ** 0.5
    opt.zero_grad()
    loss.backward()
    opt.step()
    sched.step()
    if (step + 1) % max(1, STEPS // 30) == 0 and step + 1 >= STEPS * 0.3:
        sp, sn, sv = scores(pos_te), scores(neg_te), stream_scores(valid)
        r = {"step": step + 1, "recall": float(np.mean(sp >= 0.5)) if len(sp) else 0.0,
             "tts_false": float(np.mean(sn >= 0.5)) if len(sn) else 0.0, "fp_per_hour": round(fp_per_hour(sv), 3),
             "loss": round(float(loss.detach()), 4)}
        history.append(r)
        log(r)
        saved.append((r, {k: v.detach().cpu().clone() for k, v in net.state_dict().items()}))
log("学び", f"{time.time() - t:.0f}s")


def pick(limit):
    """空耳が limit 回/時以下のうち、一番よく反応するところ。無ければ空耳の一番少ないところ"""
    ok = [x for x in saved if x[0]["fp_per_hour"] <= limit]
    if ok:
        return max(ok, key=lambda x: (x[0]["recall"] - x[0]["tts_false"], -x[0]["fp_per_hour"]))
    return min(saved, key=lambda x: x[0]["fp_per_hour"])


# ------------------------------------------------------------ 5. openWakeWord の形で書き出す
# 空耳の多さを変えた候補をいくつか書き出す（cand-fp<上限>.onnx）。どれを使うかは Mac の試験で決める
# （Ray は反応のあと Whisper で聞き直すので、空耳が少し多くても、よく反応するほうがよいことがある）
import onnxruntime as ort  # noqa: E402

net = net.cpu().eval()
kw = dict(input_names=["input"], output_names=["output"], opset_version=13)


def export(state, path):
    net.load_state_dict(state)
    try:
        torch.onnx.export(net, torch.zeros(1, 16, 96), path, dynamo=False, **kw)
    except TypeError:
        torch.onnx.export(net, torch.zeros(1, 16, 96), path, **kw)
    sess = ort.InferenceSession(path, providers=["CPUExecutionProvider"])
    return float(sess.run(None, {"input": np.zeros((1, 16, 96), np.float32)})[0][0, 0])


cands, done = [], set()
for limit in CAND_LIMITS:
    r, state = pick(limit)
    if r["step"] in done:
        continue
    done.add(r["step"])
    name = f"cand-fp{limit:g}.onnx"
    export(state, os.path.join(OUTPUT, name))
    cands.append({"file": name, "limit": limit, **r})
r, state = pick(FP_LIMIT)
report["onnx_check"] = export(state, os.path.join(OUTPUT, "model.onnx"))
report.update({"chosen": r, "candidates": cands, "history": history, "fp_per_hour": r["fp_per_hour"],
               "recall": r["recall"], "tts_false": r["tts_false"]})
report["seconds"] = round(time.time() - T0)
with open(os.path.join(OUTPUT, "report.json"), "w") as f:
    json.dump(report, f, ensure_ascii=False, indent=2)
log("できました", {k: report[k] for k in ("recall", "tts_false", "fp_per_hour")}, [c["file"] for c in cands])
