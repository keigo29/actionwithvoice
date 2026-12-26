#!/bin/sh
# RayScreen を作り直しても「画面収録」「アクセシビリティ」の許可が続くように、Mac の中だけで使う署名の証明書を作る（1回だけ）
#
# ふつうの build.sh の署名（-s -）は「中身の指紋」で決まるので、作り直すたびに別のアプリ扱いになり、許可が外れる。
# 自分用の証明書で署名すると、macOS は「この証明書で署名した local.ray.screen」として覚えるので、作り直しても同じアプリになる。
#
# - 置き場所：~/.ray/signing/（自分だけ読める）。ログインのキーチェーンには入れない（専用の ray-sign.keychain-db）
# - 証明書は外に出さない・Apple には登録しない。この Mac の中の署名にだけ使う
# - すでにあれば何もしない
set -eu
dir=$HOME/.ray/signing
kc=$dir/ray-sign.keychain-db
name="Ray Local Signing"
if [ -f "$kc" ]; then
  echo "もうあります：${kc}"
  exit 0
fi
mkdir -p "$dir"
chmod 700 "$dir"
umask 077
pass=$(openssl rand -hex 24)
printf '%s' "$pass" > "$dir/pass"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/cfg" <<EOF
[req]
distinguished_name = dn
prompt = no
x509_extensions = ext
[dn]
CN = $name
[ext]
basicConstraints = critical, CA:false
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
EOF
openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -keyout "$tmp/key.pem" -out "$tmp/cert.pem" -config "$tmp/cfg" 2>/dev/null
openssl pkcs12 -export -legacy -inkey "$tmp/key.pem" -in "$tmp/cert.pem" -name "$name" -out "$tmp/id.p12" -passout "pass:$pass" 2>/dev/null \
  || openssl pkcs12 -export -inkey "$tmp/key.pem" -in "$tmp/cert.pem" -name "$name" -out "$tmp/id.p12" -passout "pass:$pass"
security create-keychain -p "$pass" "$kc"
security set-keychain-settings "$kc"  # 自動でロックしない
security unlock-keychain -p "$pass" "$kc"
security import "$tmp/id.p12" -k "$kc" -P "$pass" -T /usr/bin/codesign >/dev/null
security set-key-partition-list -S apple-tool:,apple: -s -k "$pass" "$kc" >/dev/null
echo "作りました：${kc}（証明書「${name}」）"
