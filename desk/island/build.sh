#!/bin/sh
# RayIsland.app（上のまん中に出る Ray の小さな窓）を作る。置き場所は ~/.ray/RayIsland.app（変えるときは1つめの引数）
# 許可は、顔チェックのカメラだけ（作り直すと、macOS がもう1回聞く）。カーソルは位置を見るだけで、キーの入力は見ない
set -eu
here=$(cd "$(dirname "$0")" && pwd)
app=${1:-$HOME/.ray/RayIsland.app}
mkdir -p "$app/Contents/MacOS"
cp "$here/Info.plist" "$app/Contents/Info.plist"
swiftc -O -parse-as-library "$here/RayIsland.swift" -o "$app/Contents/MacOS/RayIsland" -framework AppKit -framework SwiftUI -framework WebKit
codesign --force -s - --identifier local.ray.island "$app" >/dev/null 2>&1
echo "作りました：$app"
