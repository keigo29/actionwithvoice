#!/bin/bash
# この Mac に、iPhone から使う Ray（python -m ray --server）を常駐させる。何度動かしても大丈夫
#   bash desk/server/setup-mac.sh            # 入れる・入れ直す
#   bash desk/server/setup-mac.sh --remove   # やめる（Tailscale と合言葉は残る）
# 先に済ませておくこと（mac.md）：Tailscale のアプリを入れてログインする
set -euo pipefail
DESK="$(cd "$(dirname "$0")/.." && pwd)"
PY="$DESK/.venv/bin/python"
LABEL="local.ray.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/ray-server.log"
DOMAIN="gui/$(id -u)"

TS="$(command -v tailscale || true)"
[[ -n "$TS" ]] || TS="/Applications/Tailscale.app/Contents/MacOS/Tailscale"

if [[ "${1:-}" == "--remove" ]]; then
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  [[ -x "$TS" ]] && "$TS" serve --https=443 off 2>/dev/null || true
  echo "✅ 止めて、常駐をやめました"
  exit 0
fi

[[ -x "$PY" ]] || { echo "❗ $PY がありません。desk/README.md の「はじめの設定」をしてください" >&2; exit 1; }
if [[ ! -x "$TS" ]] || ! "$TS" status >/dev/null 2>&1; then
  echo "❗ Tailscale につながっていません。アプリを入れてログインしてから、もう一度動かしてください" >&2
  exit 1
fi

# 合言葉とポート（机の Ray の 8765 とぶつからないようにする）
cd "$DESK"
if ! grep -q '^\[server\]' config.toml; then
  TOKEN="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(24))')"
  printf '\n# iPhone から使う Ray（server/mac.md）。token は iPhone で開くときの合言葉\n[server]\nport = 8766\ntoken = "%s"\n' "$TOKEN" >> config.toml
fi
chmod 600 config.toml
PORT="$("$PY" -c 'from ray import config; print(config.load(None)["server"]["port"])')"
UI_PORT="$("$PY" -c 'from ray import config; print(config.load(None)["ui"]["port"])')"
[[ "$PORT" != "$UI_PORT" ]] || { echo "❗ config.toml の [server] port を、机の Ray（$UI_PORT）と違う番号にしてください" >&2; exit 1; }

# チャットの Ray（RayChat）：無ければクローンする（/chat で出す。iPhone のホーム画面に「Ray チャット」で置ける）
CHAT_DIR="$("$PY" -c 'from ray import config; import os; print(os.path.expanduser(config.load(None)["ui"]["chat_dir"]))')"
if [[ ! -d "$CHAT_DIR" ]]; then
  git clone -q https://github.com/keigo29/RayChat.git "$CHAT_DIR" || echo "⚠️  RayChat をクローンできませんでした（チャットの画面は出ません）。あとで git clone https://github.com/keigo29/RayChat.git $CHAT_DIR"
fi

# caffeinate -s：電源につないでいる間は、放っておいても眠らない
mkdir -p "$(dirname "$PLIST")" "$(dirname "$LOG")"
cat > "$PLIST" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/caffeinate</string><string>-s</string>
    <string>$PY</string><string>-m</string><string>ray</string><string>--server</string>
  </array>
  <key>WorkingDirectory</key><string>$DESK</string>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>LANG</key><string>ja_JP.UTF-8</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>10</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict></plist>
PLIST
plutil -lint -s "$PLIST"
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
for _ in 1 2 3 4 5; do launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null && break; sleep 1; done

for _ in $(seq 20); do
  curl -s -o /dev/null -m 1 "http://127.0.0.1:$PORT/login" && break
  sleep 1
done
curl -s -o /dev/null -m 2 "http://127.0.0.1:$PORT/login" || { echo "❗ Ray が起動しません。$LOG を見てください" >&2; exit 1; }

# Tailscale の中だけに https で開く（インターネットには開かない）
"$TS" serve --bg "$PORT"
echo "✅ できました。iPhone（Tailscale をつないだ状態）の Safari で、上の https のアドレスを開いてください"
echo "   チャットの Ray（RayChat）は、同じアドレスの最後に /chat をつけて開く。共有 → ホーム画面に追加 で「Ray チャット」になります"
echo "   合言葉を見る：grep -A3 '^\[server\]' $DESK/config.toml"
echo "   ようすを見る：tail -f $LOG"
