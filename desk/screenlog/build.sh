#!/bin/sh
# RayScreen.app（共同操作モードの「撮って読む」係）を作る。置き場所は ~/.ray/RayScreen.app（変えるときは1つめの引数）
# 画面収録とアクセシビリティ（Ray の手）の許可は、このアプリだけに出す（ターミナルや Python には出さない）。
# 自分用の証明書（make-signing.sh）で署名していれば、作り直しても許可は続く。無ければ作り直すたびに許可をもう一度出す
set -eu
here=$(cd "$(dirname "$0")" && pwd)
app=${1:-$HOME/.ray/RayScreen.app}
mkdir -p "$app/Contents/MacOS"
cp "$here/Info.plist" "$app/Contents/Info.plist"
swiftc -O -parse-as-library "$here/RayScreen.swift" -o "$app/Contents/MacOS/RayScreen" \
  -framework ScreenCaptureKit -framework Vision -framework AppKit -framework IOKit -framework ApplicationServices
# 署名：screenlog/make-signing.sh で作った自分用の証明書があれば、それで（作り直しても許可が続く）。無ければ前のとおり
kc=$HOME/.ray/signing/ray-sign.keychain-db
if [ -f "$kc" ] && [ -f "$HOME/.ray/signing/pass" ]; then
  security unlock-keychain -p "$(cat "$HOME/.ray/signing/pass")" "$kc"
  codesign --force -s "Ray Local Signing" --keychain "$kc" --identifier local.ray.screen "$app" >/dev/null
else
  codesign --force -s - --identifier local.ray.screen "$app" >/dev/null
  echo "（作り直すたびに許可が外れる署名です。screenlog/make-signing.sh を1回動かすと、外れなくなります）"
fi
echo "作りました：$app"
