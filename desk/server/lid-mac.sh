#!/bin/bash
# 電源につないでいる間だけ、ふたを閉じても眠らないようにする（電池のときは、ふつうに眠る）
#   sudo bash desk/server/lid-mac.sh            # 入れる
#   sudo bash desk/server/lid-mac.sh --remove   # やめる（元の設定に戻る）
# pmset の disablesleep は電源と電池で分けられないので、15秒ごとに電源を見て切りかえる
set -euo pipefail
LABEL="local.ray.lid"
TOOL="/Library/PrivilegedHelperTools/$LABEL.sh"
PLIST="/Library/LaunchDaemons/$LABEL.plist"

[[ $EUID -eq 0 ]] || { echo "❗ sudo をつけて動かしてください：sudo bash $0" >&2; exit 1; }
launchctl bootout "system/$LABEL" 2>/dev/null || true
if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$PLIST" "$TOOL"
  /usr/bin/pmset -a disablesleep 0
  echo "✅ やめました。ふたを閉じると、いつでも眠ります"
  exit 0
fi

mkdir -p /Library/PrivilegedHelperTools
cat > "$TOOL" <<'TOOL'
#!/bin/sh
# 電源につないでいれば眠らない、電池なら眠る（local.ray.lid）
PATH=/usr/bin:/bin:/usr/sbin:/sbin
case "$(pmset -g batt | head -1)" in
  *"'AC Power'"*) want=1 ;;
  *) want=0 ;;   # 電池・わからないときは、眠れるようにしておく
esac
now="$(pmset -g | awk '$1 == "SleepDisabled" { print $2 }')"
[ "${now:-0}" = "$want" ] && exit 0
pmset -a disablesleep "$want" || exit 1
# ふたを閉じたまま電源を抜いたとき：もう閉じているので、ここで眠らせる（バッグの中で動き続けないように）
if [ "$want" = 0 ] && ioreg -r -k AppleClamshellState -d 1 | grep -q '"AppleClamshellState" = Yes'; then
  sleep 2
  pmset sleepnow
fi
TOOL
chown root:wheel "$TOOL"
chmod 755 "$TOOL"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$TOOL</string></array>
  <key>RunAtLoad</key><true/>
  <key>StartInterval</key><integer>15</integer>
</dict></plist>
PLIST
chown root:wheel "$PLIST"
chmod 644 "$PLIST"
plutil -lint -s "$PLIST"
launchctl bootstrap system "$PLIST"
sleep 2
echo "✅ 入れました。電源につないでいる間だけ、ふたを閉じても動き続けます"
pmset -g batt | head -1
pmset -g | grep SleepDisabled || echo " SleepDisabled		0"
