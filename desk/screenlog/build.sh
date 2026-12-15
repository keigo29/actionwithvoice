#!/bin/sh
# RayScreen.app（共同操作モードの「撮って読む」係）を作る。置き場所は ~/.ray/RayScreen.app（変えるときは1つめの引数）
# 画面収録とアクセシビリティ（Ray の手）の許可は、このアプリだけに出す（ターミナルや Python には出さない）。作り直すと署名が変わるので、許可をもう一度出す
set -eu
here=$(cd "$(dirname "$0")" && pwd)
app=${1:-$HOME/.ray/RayScreen.app}
mkdir -p "$app/Contents/MacOS"
cp "$here/Info.plist" "$app/Contents/Info.plist"
swiftc -O -parse-as-library "$here/RayScreen.swift" -o "$app/Contents/MacOS/RayScreen" \
  -framework ScreenCaptureKit -framework Vision -framework AppKit -framework IOKit -framework ApplicationServices
codesign --force -s - --identifier local.ray.screen "$app" >/dev/null
echo "作りました：$app"
