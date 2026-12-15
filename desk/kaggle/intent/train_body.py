# ---- ここから下が Kaggle で動く部分。上には Ray が ray/intentcore.py の中身を貼る（python -m ray --kaggle run intent）
# 読むのは Ray が上げた非公開の Dataset の data-outside.csv だけ（持ち主の話を除いた行）。結果は model.json と report.json
import csv
import glob
import json
import os
import sys
from datetime import datetime, timezone

INPUT = os.environ.get("RAY_KAGGLE_INPUT", "/kaggle/input")
OUTPUT = os.environ.get("RAY_KAGGLE_OUTPUT", "/kaggle/working")

paths = sorted(glob.glob(os.path.join(INPUT, "**", "data-outside.csv"), recursive=True))
if not paths:
    sys.exit("data-outside.csv が見つかりません（Dataset がつながっていない）")
with open(paths[0], encoding="utf-8-sig", newline="") as f:
    rows = [r for r in csv.DictReader(f) if r.get("label") in LABELS]
if len(rows) < 20:
    sys.exit(f"ラベルのついた行が{len(rows)}件しかありません")
texts, ys = [r["question"] for r in rows], [r["label"] for r in rows]
model, report, n_test = fit_model(texts, ys)
model.meta.update(trained=datetime.now(timezone.utc).isoformat(timespec="seconds"), where="kaggle")
model.save(os.path.join(OUTPUT, "model.json"))
with open(os.path.join(OUTPUT, "report.json"), "w", encoding="utf-8") as f:
    json.dump({"rows": len(ys), "test": n_test, "report": report}, f, ensure_ascii=False)
print(f"学習しました：{len(ys)}件")
print(report)
