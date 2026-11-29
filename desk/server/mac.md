# この Mac を iPhone 用のサーバーにする（無料・カード不要）

サーバーを借りずに、ふだんの Mac で iPhone 用の Ray を動かします。机の Ray（マイク・スピーカー、8765）はそのままで、画面だけの Ray（8766）を別に動かします。

## はじめの1回

1. Mac に Tailscale を入れて、ログインする（https://tailscale.com/download ）。macOS が VPN の許可を聞いてきたら許可する
2. iPhone にも Tailscale を入れて、同じアカウントでログインする
3. Tailscale の管理画面 → DNS で、**MagicDNS** と **HTTPS Certificates** をオンにする
4. Mac で `bash desk/server/setup-mac.sh`
5. iPhone の Safari で、表示された `https://〜.ts.net/` を開き、合言葉（`config.toml` の `[server] token`）を入れる。共有 → ホーム画面に追加

## 気をつけること

- **Mac が眠っている間は使えません。** 電源につないでいれば、放っておいても眠りません（画面は消えてよい）。**ふたを閉じると眠ります**（電源・外の画面・キーボードかマウスをつないでいれば、閉じても動きます）。電池のときは眠らせます
- Mac にログインしている間だけ動きます。再起動したあとは、ログインすると自動で始まります
- 会話の続きは、机の Ray とは別です。Cmd への書き込みは、順番を待って1つずつ行います
- iPhone からは、Ray のコードを書きかえられません
- コードを新しくしたら：`launchctl kickstart -k gui/$(id -u)/local.ray.server`
- ようすを見る：`tail -f ~/Library/Logs/ray-server.log`。やめる：`bash desk/server/setup-mac.sh --remove`
