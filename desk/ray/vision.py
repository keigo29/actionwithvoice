"""カメラモードの「見つける枠」に使う MediaPipe（画面の中で動く物体・手の検出）を、Mac に1回だけ取ってくる

- 物を見つける（EfficientDet。コップ・ハサミ・スマホなど約80種類）と、手を見つける（Hand Landmarker）
  物の見分け役は [live] vision_model で選ぶ：lite2（既定。少し重いが、スマホとリモコンのような似た物を見分けやすい）／lite0（軽い）
- 動くのは画面（ブラウザ）の中だけ。カメラの映像はどこにも送らない
- 置き場所は ~/.cache/ray/vision。Ray の画面は /vision/<名前> で読む（決まった名前だけ）
- 取ってくるのは最初の1回だけ（約40MB）。取れなかったときは、枠なしでカメラモードを続ける
"""

from __future__ import annotations

import io
import tarfile
import threading
import urllib.request
from pathlib import Path

VERSION = "1.2.3"  # @mediapipe/tasks-vision（変えるときは、画面の使い方が同じか確かめる）
NPM = f"https://registry.npmjs.org/@mediapipe/tasks-vision/-/tasks-vision-{VERSION}.tgz"
MODELS = "https://storage.googleapis.com/mediapipe-models"
DIR = Path.home() / ".cache" / "ray" / "vision"

# 置く名前 → npm のパッケージの中の場所
FROM_NPM = {
    "vision_bundle.mjs": "package/vision_bundle.mjs",
    "vision_wasm_internal.js": "package/wasm/vision_wasm_internal.js",
    "vision_wasm_internal.wasm": "package/wasm/vision_wasm_internal.wasm",
}
# 物の見分け役（[live] vision_model）→ 置く名前
OBJECT_MODELS = {"lite0": "efficientdet_lite0.tflite", "lite2": "efficientdet_lite2.tflite"}
# 置く名前 → モデルの URL
FROM_URL = {
    "efficientdet_lite0.tflite": f"{MODELS}/object_detector/efficientdet_lite0/float16/1/efficientdet_lite0.tflite",
    "efficientdet_lite2.tflite": f"{MODELS}/object_detector/efficientdet_lite2/float16/1/efficientdet_lite2.tflite",
    "hand_landmarker.task": f"{MODELS}/hand_landmarker/hand_landmarker/float16/1/hand_landmarker.task",
    # 手の形（👍・👎・✋ など）を見分ける。手で操作するモード（ジェスチャー）に使う
    "gesture_recognizer.task": f"{MODELS}/gesture_recognizer/gesture_recognizer/float16/1/gesture_recognizer.task",
    # 体の形（頭・肩・足首など）を見つける。身だしなみチェックで「全身が入っているか」を案内する（約6MB）
    "pose_landmarker_lite.task": f"{MODELS}/pose_landmarker/pose_landmarker_lite/float16/1/pose_landmarker_lite.task",
    # 体の形をくわしく見る。筋トレのフォームチェックに使う（約9MB）
    "pose_landmarker_full.task": f"{MODELS}/pose_landmarker/pose_landmarker_full/float16/1/pose_landmarker_full.task",
}
# 顔の点（顔チェック。約4MB）。カメラモードには要らないので needed に入れない（取れなくても、ほかは動く）
FACE_MODEL = "face_landmarker.task"
FROM_URL[FACE_MODEL] = f"{MODELS}/face_landmarker/face_landmarker/float16/1/{FACE_MODEL}"
FILES = {**{k: "npm" for k in FROM_NPM}, **{k: "url" for k in FROM_URL}}


def needed(model: str = "lite2") -> list[str]:
    """選んだ見分け役で要るもの（本体・wasm・物のモデル・手のモデル）"""
    return [*FROM_NPM, OBJECT_MODELS.get(model, OBJECT_MODELS["lite2"]), "hand_landmarker.task", "gesture_recognizer.task",
            "pose_landmarker_lite.task", "pose_landmarker_full.task"]
TYPES = {".mjs": "text/javascript; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".wasm": "application/wasm",
         ".tflite": "application/octet-stream", ".task": "application/octet-stream"}


def ready(d: Path = DIR, model: str = "lite2") -> bool:
    return all((d / name).is_file() and (d / name).stat().st_size > 0 for name in needed(model))


def _write(d: Path, name: str, data: bytes) -> None:
    tmp = d / f".{name}.part"
    tmp.write_bytes(data)
    tmp.replace(d / name)  # 途中で止まっても、壊れたファイルを残さない


def ensure(d: Path = DIR, urlopen=urllib.request.urlopen, timeout: float = 120, model: str = "lite2") -> bool:
    """足りないものだけ取ってくる（選んだ見分け役の分だけ）。全部そろえば True"""
    d.mkdir(parents=True, exist_ok=True)
    if not all((d / n).is_file() for n in FROM_NPM):
        with urlopen(NPM, timeout=timeout) as r:
            blob = r.read()
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            for name, member in FROM_NPM.items():
                f = tar.extractfile(member)
                if f is None:
                    raise ValueError(f"{member} がパッケージにありません")
                _write(d, name, f.read())
    for name in needed(model):
        if name in FROM_URL and not (d / name).is_file():
            with urlopen(FROM_URL[name], timeout=timeout) as r:
                _write(d, name, r.read())
    return ready(d, model)


class Vision:
    """裏で1回だけ取ってくる係。画面は status を見て、そろっていれば枠を出す"""

    def __init__(self, d: Path = DIR, urlopen=urllib.request.urlopen, model: str = "lite2"):
        self.dir = d
        self.urlopen = urlopen
        self.model = model if model in OBJECT_MODELS else "lite2"
        self.object_model = OBJECT_MODELS[self.model]  # 画面が読む物のモデルの名前
        self.status = "ready" if ready(d, self.model) else "missing"
        self.lock = threading.Lock()
        self.face_loading = False

    @property
    def face_ready(self) -> bool:
        """顔チェックに要るもの（本体と顔のモデル）がそろっているか"""
        p = self.dir / FACE_MODEL
        return self.status == "ready" and p.is_file() and p.stat().st_size > 0

    def start_face(self) -> None:
        """顔のモデルが無ければ、裏で取ってくる"""
        with self.lock:
            if self.face_loading or (self.dir / FACE_MODEL).is_file():
                return
            self.face_loading = True

        def work():
            try:
                self.dir.mkdir(parents=True, exist_ok=True)
                with self.urlopen(FROM_URL[FACE_MODEL], timeout=120) as r:
                    _write(self.dir, FACE_MODEL, r.read())
            except Exception as e:  # 取れなくても、ほかの機能は続ける
                print(f"顔のモデルを取ってこられませんでした（顔チェックは使えません）：{e}")
            finally:
                self.face_loading = False

        threading.Thread(target=work, daemon=True).start()

    def start(self) -> None:
        with self.lock:
            if self.status in ("ready", "downloading"):
                return
            self.status = "downloading"
        threading.Thread(target=self._work, daemon=True).start()

    def _work(self) -> None:
        try:
            ok = ensure(self.dir, urlopen=self.urlopen, model=self.model)
            self.status = "ready" if ok else "failed"
            if ok:
                print("カメラモードの「見つける枠」の準備ができました（MediaPipe）")
        except Exception as e:  # 取れなくても、カメラモードは枠なしで続ける
            self.status = "failed"
            print(f"MediaPipe を取ってこられませんでした（枠なしで動きます）：{e}")

    def file(self, name: str) -> tuple[bytes, str] | None:
        """/vision/<name> で渡す中身と種類。決まった名前でなければ None"""
        if name not in FILES or self.status != "ready":
            return None
        p = self.dir / name
        if not p.is_file():
            return None
        return p.read_bytes(), TYPES.get(Path(name).suffix, "application/octet-stream")
