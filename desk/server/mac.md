# この Mac を iPhone 用のサーバーにする（無料・カード不要）

サーバーを借りずに、ふだんの Mac で iPhone 用の Ray を動かします。机の Ray（マイク・スピーカー、8765）はそのままで、画面だけの Ray（8766）を別に動かします。

## はじめの1回

1. Mac に Tailscale を入れて、ログインする（https://tailscale.com/download ）。macOS が VPN の許可を聞いてきたら許可する
2. iPhone にも Tailscale を入れて、同じアカウントでログインする
3. Tailscale の管理画面 → DNS で、**MagicDNS** と **HTTPS Certificates** をオンにする
4. Mac で `bash desk/server/setup-mac.sh`
5. iPhone の Safari で、表示された `https://〜.ts.net/` を開き、合言葉（`config.toml` の `[server] token`）を入れる。共有 → ホーム画面に追加
6. チャットの Ray（RayChat）も使うときは、`https://〜.ts.net/chat` を開いて、共有 → ホーム画面に追加（アイコンは吹き出しの「Ray」、名前は「Ray チャット」）。RayChat は `setup-mac.sh` が `~/RayChat` にクローンします

## 気をつけること

- **Mac が眠っている間は使えません。** 電源につないでいれば、放っておいても眠りません（画面は消えてよい）。**ふたを閉じると眠ります**（電源・外の画面・キーボードかマウスをつないでいれば、閉じても動きます）。電池のときは眠らせます
- ふたを閉じても使いたいとき：`sudo bash desk/server/lid-mac.sh`（**電源につないでいる間だけ**、閉じても眠らない。電源を抜くと15秒ほどで元に戻り、閉じたままなら眠る）。やめる：`--remove`。**電源につないだままバッグに入れない**（熱がこもる）
- Mac にログインしている間だけ動きます。再起動したあとは、ログインすると自動で始まります
- 声は、机の Ray と同じ VOICEVOX の声です（Mac で作って iPhone に送る）。VOICEVOX が止まっていれば自動で起動し、それまでは iPhone の声で読みます。効果音も鳴ります
- 起動の音は、開いて最初に画面に触れたときに鳴ります（iPhone は、触れる前には音を鳴らせない）
- 使える残りは、待機中に円の下に1行だけ出ます（Claude と Gemini。Codex と Tavily は残り2割を切ったとき）。押すと全部と、戻る時刻が開きます
- iPhone からも、コードの話は Codex が受けます（自己改善が入っているとき。下の `self_improve`）
- 会話の記録（`Data/ray/`）には `via: iphone` と残ります（机の Ray は `desk`）。`ray-server.log` には日付と時刻がつきます
- 話すボタンは入力バーの中の右。準備中＝点線、聞いている間だけ緑。いまの状態は、ボタンの上の行に文字でも出ます
- ホーム画面のアプリと、iPhone の音声認識が使えないときは、録音して Mac の Whisper で文字にします。マイクが断られたときは、アプリを完全に閉じて開き直し、許可してください（それでもだめなら、設定 → アプリ → Safari → マイク）。理由は Mac の `~/Library/Logs/ray-server.log` に「📱 mic」で残ります（Mac のメモリを使うのは、その機能を使ったときだけ）
- **2026-11-29 23時30分より前にホーム画面へ追加したアイコンは、消して追加し直す**（アプリとして開く設定は、追加したときに決まる）
- 画面を新しくしたら、ホーム画面のアプリを一度完全に閉じて開き直す
- RayChat の「チャット」（話ごとに分けたもの）は、机の Ray と同じ場所（Cmd の `Data/ray/chats/`）に残るので、Mac で始めたチャットの続きを iPhone で書けます。RayChat の「声の Ray と共有」は、この iPhone 用の Ray の会話です
- 会話の続きは、机の Ray とは別です。Cmd への書き込みは、順番を待って1つずつ行います
- iPhone のチャットからも、Ray のコード（actionwithvoice と RayChat）を書きかえられます。push は「確認です」に「はい」と返してから。iPhone からは書きかえさせないときは、`config.toml` の `[server]` に `self_improve = false` と書いて起動し直す
- コードを新しくしたら：`launchctl kickstart -k gui/$(id -u)/local.ray.server`
- ようすを見る：`tail -f ~/Library/Logs/ray-server.log`。やめる：`bash desk/server/setup-mac.sh --remove`
