"""設定の読み込み（config.toml。無ければ既定値）"""

from __future__ import annotations

import copy
import os
import tomllib
from pathlib import Path

DEFAULTS: dict = {
    # Claude Code が作業するフォルダ（Cmd のローカルクローン）
    "cmd_dir": "~/Cmd",
    # 押している間だけ聞き取るキー（pynput の Key の名前か1文字）
    "hotkey": "alt_r",
    # 最後のやり取りからこの秒数以内なら、前の話の続きとして聞く
    "conversation_timeout": 300,
    # Claude・Codex が答えたあとは、読んでから聞き直すことが多いので、もっと長く続きとみなす秒数
    # （2026-12-26：Codex の答えの13分あとの「他のプロンプトは？」が、新しい話になって groq に回った）
    "work_timeout": 1800,
    "follow_sec": 10,  # 「続きを話しましょうか？」のあと、ボタンなしで聞き続ける秒数（0 でやめる）
    # 聞き取りモード（「ずっと聞いて」）：キーもウェイクワードも使わずに、話すたびに聞き取って答える。声は Mac の中で文字にする
    # idle_minutes：だれも話さないと終わる分。name：空なら全部に答える。「レイ」にすると、その名前が入った話だけに答える
    "listen": {"enabled": True, "idle_minutes": 10, "silence_sec": 1.0, "max_sec": 30, "threshold": 500, "name": ""},
    # 声で書く（dictate.py）：上のまん中の窓の「声で書く」か、key を押している間に話すと、整えた文を、いま使っているアプリのカーソルの所に入れる
    # key：空ならキーでは始めない（右 ⌘ "cmd_r" は、かなの切り替えとぶつかるのでやめた。2026-12-27）
    # polish：学習に使わない無料枠（no_training = true）で句読点などを仕上げる。words：聞き違いを直す辞書（聞こえた言葉 = 書く言葉）
    "dictate": {"enabled": True, "key": "", "polish": True, "min_chars": 12, "max_chars": 1500, "timeout": 6,
                "max_sec": 120, "words": {},
                # style：raw（そのまま）/ light（軽め）/ strong（しっかり・書く先のアプリに合わせる）。language："" は [stt] と同じ・"auto" は自動
                # free_max_sec：キーを2回押して両手をあけて話すときの長さ（終わる1分前に知らせ、切れるときは自動で入れる）
                "style": "light", "language": "", "free_max_sec": 1200, "file": "~/.ray/dictate.json"},
    # 画面を見せながら話す（deck.py）：enabled = false で、パネルを残さず1場面ずつ見せる前の形に戻す
    # reuse_days：一般的な説明のプレゼンをとっておき、同じ質問には AI を呼ばずに出す日数（replay.py。0 でやめる）
    "present": {"enabled": True, "reuse_days": 30, "file": "~/.ray/decks.json"},
    # 操作モード（drive.py）：声で Mac をその場で動かす。右 Option を2回押すか「操作モードにして」で入る
    # candidates：画面の部品の名前を送ってよい先だけ（学習に使わない段・Codex）。speed：slow / normal / fast。instructions：いつもの決まり
    "drive": {"enabled": True, "candidates": ["tier:cloudflare:@cf/openai/gpt-oss-20b", "tier:cloudflare:@cf/openai/gpt-oss-120b", "codex"],
              "speed": "normal", "instructions": "", "max_steps": 25, "max_sec": 180, "timeout": 12, "confirm_sec": 60, "idle_minutes": 3,
              "file": "~/.ray/drive.json"},
    # 頭（Groq・Gemini・Claude・Codex など）が切り替わっても話を引き継ぐ：Claude と Cmd の Codex の答えも、
    # 問いと答えのどちらにも持ち主のデータらしいもの（予定・お金・体・人の名前など）がなければ、外の無料枠に渡す（2026-12-14）
    "share_answers": True,
    # 返事が6文・決まった場面の数を超えても、「続き」「次」と言わずに最後まで話して見せる
    # （途中で止めたいときはキーを押す）。false で、6文で止めて「続き」を待つ
    "auto_continue": True,
    # 自己改善：頼まれたら Ray が自分のコード（このリポジトリ）を書きかえてよい。
    # dir を空にすると、このリポジトリ。コミット・push は確認してから。desk/config.toml は読み書きさせない
    "self_improve": {"enabled": True, "dir": ""},
    # Cmd と Ray のフォルダのほかに、Codex・Claude が書き込んでよい PC のフォルダ（例 ["~/Desktop", "~/Downloads"]）
    # Git で戻せないので、すでにあるファイルを消す・動かす・上書きするときは、先に確認する
    "files": {"dirs": []},
    # PC の操作（pcops.py）。頼みに「VS Code」「ブラウザで」「フォームに入力」などがあるときだけ、Claude に道具を載せる
    # projects：VS Code の頼みのときに読み書きしてよいフォルダ。profile：Ray 専用の Chrome の置き場
    "vscode": {"enabled": True, "projects": "~/Projects"},
    "browser": {"enabled": True, "package": "@playwright/mcp@0.0.86", "port": 9333, "profile": "~/.ray/chrome",
                "output_dir": "~/.ray/playwright",  # Playwright の写真・記録の置き場（Cmd の外）
                "codex": True},  # codex：ブラウザの頼みは、まず Codex に道具を載せて試す（false で Claude だけ）
    "stt": {
        # auto / mlx / whisper_cpp
        "engine": "auto",
        "mlx_model": "mlx-community/whisper-large-v3-turbo",
        "whisper_cpp_bin": "whisper-cli",
        "whisper_cpp_model": "~/models/ggml-medium.bin",
        "language": "ja",
        # 聞き取りのヒント（よく言う固有名詞）。「クロード」が「黒銅」になるのを防ぐ。空ならヒントなし
        "prompt": "クロード、クロードコード、レイ、ジェミニ、ソースコード、コミット、プッシュ、筋トレ、家計",
    },
    # lipsync：声をいったん書き出して大きさを測り、画面の円の内側の光を発音に合わせて光らせる（false で say に直接）
    # engine：say（Mac の声）／voicevox（VOICEVOX のアプリを入れて使う。起動していなければ Ray が起動し、準備できるまでは say）
    # boost：rate と voicevox の speed に掛ける倍率（読み上げ全体を速くする。1.0 でそのまま）
    "tts": {"voice": "Kyoko", "rate": 240, "boost": 1.15, "lipsync": True, "engine": "say",
            "voicevox": {"url": "http://127.0.0.1:50021", "speaker": 3, "speed": 1.15, "app": "VOICEVOX", "timeout": 20},
            # エコー：delay_ms ずつ遅らせて、decay 倍ずつ小さくした声を repeats 回重ねる（say で直接読むときはかからない）
            "echo": {"enabled": False, "delay_ms": 180, "decay": 0.35, "repeats": 3}},
    # 返事の速さ優先：Sonnet・考える量は少なめ・MCP（Discord や Google Drive など）は読み込まない
    # （Opus の既定より、ひとことで 4.4→2.3 秒、デイリーを読むので 9.2→4.7 秒に縮んだ）
    # tools：Claude に載せる道具。使わない道具（サブエージェントなど）の説明も毎回読まれるので、Ray が使うものだけにする
    # （測ると、毎回読む量が約2.5万→約1.2万トークンに半減。空なら Claude Code の既定の道具を全部載せる）
    "claude": {"bin": "claude", "model": "sonnet", "effort": "low", "mcp": False, "timeout": 180,
               # light：道具の要らない質問は、道具なしの軽い Claude に先に聞く（読む量が約4分の1。2026-12-31）。deep_effort：「じっくり考えて」のときの考える量
               "light": True, "deep_effort": "high",
               "tools": ["Read", "Grep", "Glob", "Edit", "MultiEdit", "Write", "TodoWrite", "Bash", "WebSearch", "WebFetch"],
               # ray_commits：Claude は Cmd の git を使わず、終わったあとに Ray が形を確かめてコミットする（2026-12-12）
               "ray_commits": True},
    # コードの係（Codex CLI・ChatGPT のログインで動く）。コードの生成・修正・レビューを Claude より先に受ける。
    # on_claude_limit：Claude が5時間の上限を返したら、持ち主のデータに関わらない話を受ける（limit_rest_min 分は Claude を起こさない）
    # user_config：~/.codex/config.toml を読むか（false なら読まない。別の用途の既定モデルを持ち込まない）
    # cmd：Cmd の作業・持ち主のデータの話（お金・予定・メモ・体調）も、Claude より先に Codex が Cmd のクローンで受ける（2026-12-04 決定）
    #   決まりは Cmd の AGENTS.md（→ CLAUDE.md）で読む。git は使わせず、書いたファイルは Ray が形を確かめてからコミットする
    #   ChatGPT の設定で「すべての人のためにモデルを改善する」をオフにしてから使う
    # private：Claude が上限のとき、持ち主のデータの話も Codex が受ける。rest_min：Codex が上限を返したら、この分は起こさない
    "codex": {"enabled": False, "bin": "codex", "model": "", "effort": "low", "sandbox": "workspace-write",
              "user_config": False, "timeout": 180, "history": 4, "on_claude_limit": True, "limit_rest_min": 30,
              "cmd": True, "private": True, "rest_min": 60},
    # 一次受けのローカル LLM（Ollama）。2026-12-04 から使わない方針（ローカルはプログラムだけ）。true で前の動きに戻せる
    "local": {
        "enabled": False,
        "url": "http://localhost:11434",
        "model": "qwen2.5:7b",
        # 載せておく時間。-1 は Ray が動いている間ずっと（止めるときに外す）。"1h" などにすると、
        # 外れたあとの次の読み込みに30秒ほどかかる（その間は Claude）
        "keep_alive": -1,
        "timeout": 8,           # この秒数、何も返ってこなければ Claude に回す
        "temperature": 0.3,
        "num_ctx": 4096,
        "history": 6,           # 覚えておく直前のやり取りの数
    },
    # Gemini の無料枠（有料枠は使わない。鍵は課金を設定していないプロジェクトのもの）
    # 鍵は環境変数 GEMINI_API_KEY か、config.toml の api_key（config.toml は Git に入らない）
    "gemini": {
        "enabled": True,
        "api_key": "",
        "model": "gemini-flash-lite-latest",  # Flash-Lite（1日500回）。Flash（1日20回）は温存する
        "search": True,          # 調べものも Google 検索つきで Gemini に任せる
        "search_daily_limit": 0, # 検索つきの1日の上限（別の枠）。分かったら書く。0 は「不明」（上限のエラーで止める）
        "max_sources": 5,        # 調べたときに画面に出すページの数
        "daily_limit": 450,      # 念のため、無料枠（500回）より少し手前で止める
        "reset_hour": 17,        # 無料枠が日本時間の何時に戻るか
        "timeout": 15,
        "temperature": 0.3,
        "history": 6,
    },
    # 無料枠の多段（freetier.py）：Gemini のあとに、OpenAI 互換の無料枠を順に試し、だめなら Claude
    # 鍵は環境変数（key_env）か api_key。鍵かモデルが無い段は飛ばす。daily_limit は無料枠より少し手前（0 は「不明」＝上限のエラーで止める）
    # reset_hour：枠が日本時間の何時に戻るか。voice_max_tiers：声の即答で試す段の数（Gemini を含む。全部落ちると待ちが積み上がるため）
    # first：Gemini より先に試す段の名前。空なら Gemini が先
    # health_outside：体調・健康の記録を Gemini と無料枠に渡すか（2026-12-04 決定で渡さない。Claude が答える）
    # no_training（段ごと）：送った文を学習に使わないと確かめた段だけ true（2026-12-12 決定）。
    #   true の段には、持ち主の話（悩み・身近な人・体の痛みなど。お金・予定・記録・個人を特定できるものは除く）も渡してよい。
    #   Mistral は管理画面の Privacy で学習を切ったら、OpenRouter は設定で「学習する会社に送らない」にしたら true にする
    #   Groq は規約の本文で確かめて true にした（2026-12-31）。不具合や悪用を調べるときだけ最大30日残ることがあり、管理画面の Data Controls で止められる
    # tpm（段ごと）：1分あたりのトークンの上限。記録を渡すとき、これに入りきらなければ送らずに次の段へ
    "free": {
        "enabled": True,
        "voice_max_tiers": 2,    # 3段だと、だめなときに Claude まで最大20秒待った（2026-12-05 に2段へ）
        "health_outside": False,
        # cmd：学習に使わない段（no_training）には、Ray が Cmd から読んだ記録（お金・予定・体・メモ）も渡して答えさせる。
        # 線引きは「無料か」ではなく「学習に使うか」（2026-12-21 決定）。学習に使う段（Gemini・Mistral など）には、これまでどおり見せない
        "cmd": True,
        "cmd_first": ["cloudflare"],  # 学習に使わない段が2つ以上あるとき、先に聞く段（記録の長さに余裕がある Cloudflare が先）
        "cmd_chars": 9000,       # 渡す記録の字数の上限（無料枠の文脈の長さと、1日の枠を食いすぎないため）
        "timeout": 4,            # つながって返事が始まるまでの上限（秒）。だめな段で長く待たない
        "chat_timeout": 10,      # チャット（RayChat）のときの上限（秒）。チャットは段をぜんぶ試す（voice_max_tiers は使わない）
        # Gemini より先に試す段（検索のいらない、ふつうの話だけ）。Groq は出だし約0.5秒（Gemini は1〜6秒。2026-12-05 に測定）
        "first": ["groq"],
        "facts": True,           # 「〇〇について」「〇〇とは」は、ウィキペディアを先に読ませる（facts.py。名前や会社を作らないように。2026-12-31）
        "history": 6,
        "tiers": [
            # Groq：gpt-oss-120b は無料で1日1,000回（llama-3.3-70b は終了予定の一覧に入ったので使わない）。考える量は少なめ（速さ優先）
            {"name": "groq", "url": "https://api.groq.com/openai/v1/chat/completions",
             "model": "openai/gpt-oss-120b", "key_env": "GROQ_API_KEY", "daily_limit": 900, "reset_hour": 9,
             "body": {"reasoning_effort": "low"}, "tpm": 8000, "no_training": True},  # 利用規約 4.2（2026-06-22 版）：許可なしに入力・出力を学習に使わない。2026-12-31 に確認
            # Mistral：無料の Experiment プラン（電話番号の確認が要る。送った内容は学習に使われうる）。1日の上限は公開なし
            {"name": "mistral", "url": "https://api.mistral.ai/v1/chat/completions",
             "model": "mistral-small-latest", "key_env": "MISTRAL_API_KEY", "daily_limit": 0, "reset_hour": 9,
             "no_training": False},
            # Cloudflare Workers AI：無料で1日1万ニューロン（全モデル合わせて。日本時間9時に戻る）。URL のアカウント ID は環境変数から
            {"name": "cloudflare",
             "url": "https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1/chat/completions",
             "model": "@cf/meta/llama-3.3-70b-instruct-fp8-fast", "key_env": "CLOUDFLARE_AI_TOKEN", "daily_limit": 0,
             "reset_hour": 9, "no_training": True,
             # Cmd の記録を渡して答えるときのモデル。Llama 3.3 は貯金の計算を間違え、画面の JSON も崩した（2026-12-21）
             "cmd_model": "@cf/openai/gpt-oss-120b"},  # 公式に「Workers AI が扱った内容で学習しない」とある
            # OpenRouter：名前が「:free」で終わる無料モデル。1日50回（日本時間9時に戻る）。モデル名は自分で選んで入れる
            {"name": "openrouter", "url": "https://openrouter.ai/api/v1/chat/completions",
             "model": "", "key_env": "OPENROUTER_API_KEY", "daily_limit": 45, "reset_hour": 9, "no_training": False},
        ],
    },
    # 声のニュース（news.py）：「ニュース教えて」に、RSS から重要な一般ニュース → 選んだ用語・別の出どころの知らせの順で答える
    "news": {"voice": True},
    # 検索の受け皿（search.py）：検索 API（Tavily）で取り → Gemini 無料枠で要約 → だめなら Claude
    # 鍵は環境変数 TAVILY_API_KEY か、config.toml の api_key（config.toml は Git に入らない）
    "search": {
        "enabled": True,
        "provider": "tavily",
        "api_key": "",
        "depth": "basic",        # basic は1クレジット（advanced は2）
        "max_results": 5,
        "summary_results": 5,    # 要約に渡す上位の数
        "country": "japan",      # 日本のページを優先する
        "near": "",              # 「近く」をこの場所の名前に置き換える（空なら [weather] place）。検索の言葉として外に出る
        "backup_tiers": ["cloudflare"],  # Gemini でまとめられないときに、検索結果をまとめさせる無料枠の段（学習しない段だけ。2026-12-21）
        "wait_sec": 8, "research": True,           # 裏に回す前に待つ秒数。そのうちに調べ終われば、ふつうにその場で答える
        "background": True,      # 声の調べものは「調べておきますね」とすぐ返し、裏で調べて終わったら知らせる（チャットはその場で。2026-12-21）
        "monthly_limit": 1400,   # Tavily の今のプラン（月1,500クレジット）より少し手前で止める（2026-12-07）
        # 公式で確かめる（2026-12-07）：ページの本文も取り、公式のページが無ければ「公式」をつけてもう1回探す
        "verify": True,
        "raw_chars": 1200,       # 1ページの本文から要約に渡す長さ
        "hours": True,           # 店探しは、今（または言われた時刻）に開いているかで答える（hours.py。2026-12-26）
        "timeout": 10,
    },
    # カメラモード（live.py）：「カメラで見て」で、手元の映像と声を Gemini Live に見てもらう。鍵は [gemini] と同じ
    # 共同操作モード（screenlog.py）：Mac の画面を文字で覚えておき、「さっき見てたやつ」「あのエラー」に答える。既定は使わない
    # 撮るのは RayScreen.app（desk/screenlog/build.sh で作る。画面収録の許可はこのアプリだけ）。ログは dir の中だけ（Cmd には置かない）
    "screen": {
        "enabled": False,
        "dir": "~/.ray/screen",            # ログ（screen.db）と、RayScreen とのやり取りのファイル
        "app": "~/.ray/RayScreen.app",
        "keep_days": 3,                    # この日数より古いログは消す
        "min_sec": 5, "max_sec": 30,       # 撮る間隔。変化がなければ max_sec まで広げる
        "battery_min": 20,                 # 電池がこの％を切ったら休む
        "scan_min": 60,                    # 候補（期限・値段・決めたこと・エラー）を拾う間隔（分）
        "max_chars": 2500,                 # 1回の質問で AI に渡す断片の長さの上限
        "hotkey": "<ctrl>+<alt>+s",        # 記録を止める・再開する（pynput の GlobalHotKeys の書き方）
        "start_paused": False,
        # 記録しないもの。アプリは名前か bundle id、ウィンドウは名前の一部、サイトはドメイン（下のドメインも含む）
        "exclude_apps": ["1Password", "com.1password.1password", "com.agilebits.onepassword7", "Bitwarden", "com.bitwarden.desktop",
                         "キーチェーンアクセス", "Keychain Access", "com.apple.keychainaccess", "パスワード", "Passwords", "com.apple.Passwords",
                         "LINE", "jp.naver.line.mac", "Discord", "com.hnc.Discord", "メール", "Mail", "com.apple.mail",
                         "Outlook", "com.microsoft.Outlook", "Spark", "Slack", "com.tinyspeck.slackmacgap",
                         "Microsoft Teams", "com.microsoft.teams2", "メッセージ", "Messages", "com.apple.MobileSMS",
                         "Telegram", "WhatsApp", "Signal", "RayScreen"],
        "exclude_titles": ["Claude Code", "✳ ", "シークレット", "Incognito", "Private Browsing", "プライベートブラウズ",
                           "パスワード", "Password", "暗証番号"],
        "exclude_domains": ["127.0.0.1", "localhost", "ts.net",
                            "mufg.jp", "smbc.co.jp", "mizuhobank.co.jp", "jp-bank.japanpost.jp", "rakuten-bank.co.jp",
                            "netbk.co.jp", "paypay-bank.co.jp", "sonybank.net", "aeonbank.co.jp", "resonabank.co.jp",
                            "sbisec.co.jp", "rakuten-sec.co.jp", "monex.co.jp", "matsui.co.jp", "smbcnikko.co.jp", "nomura.co.jp",
                            "rakuten-card.co.jp", "smbc-card.com", "vpass.ne.jp", "saisoncard.co.jp", "jcb.co.jp", "aeon.co.jp",
                            "americanexpress.com", "paypal.com", "moneyforward.com", "zaim.net", "paypay.ne.jp",
                            "accounts.google.com", "mail.google.com", "outlook.live.com", "outlook.office.com",
                            "web.whatsapp.com", "discord.com", "line.me", "slack.com", "teams.microsoft.com",
                            "1password.com", "bitwarden.com", "claude.ai", "chatgpt.com"],
        "extra_exclude_apps": [], "extra_exclude_titles": [], "extra_exclude_domains": [],  # config.toml で足す分（会社のサービスなど）
        # プライベートかどうかを確かめられないブラウザ（Safari・Firefox）は撮らない。撮ってよいときだけ bundle id を書く
        "allow_browsers": [],
    },
    "live": {
        "enabled": True,
        # 仕組み：gemini_live（声と映像を Gemini Live に流す）／ray（自作。声は Mac の Whisper、話し終えたときの写真1枚を
        # ふつうの画像AIに聞く。時間の上限なし・安い・AI を選べる。返事は少し遅く、話の途中で割りこめない）。AI は [live.own]
        "engine": "gemini_live",
        "own": {
            "provider": "gemini",  # gemini（generateContent）／openai（OpenAI 互換の chat/completions。Groq など）
            "model": "",           # 空なら [gemini] の model
            "url": "",             # openai のとき：例 "https://api.groq.com/openai/v1/chat/completions"
            "key_env": "",         # openai のとき：鍵の環境変数の名前（例 "GROQ_API_KEY"）
            "api_key": "",
            "turns": 8,            # 覚えておく話しかけの数（写真は最新の1枚だけ送る）
            "timeout": 30,
            "temperature": 0.4,
        },
        "model": "gemini-3.1-flash-live-preview",  # Gemini API の Live のモデル（試作版は入れ替わるので、ここで変える）
        "speaker": "",           # 話す声：voicevox（ふだんの Ray の声）／gemini。空なら [tts] engine に合わせる
        "voice": "",             # Gemini の声の名前（speaker が gemini のとき。空なら Gemini の既定）
        "language": "",          # 例 "ja-JP"。空なら言葉は Gemini に任せる（話す言葉は指示文で日本語にしている）
        "media_resolution": "MEDIA_RESOLUTION_LOW",  # 映像の細かさ。低いほど長く続けられる
        "fps": 1,                # 1秒に送る映像の枚数
        "idle_sec": 180,         # この秒数だれも話さなければ終わる
        "max_minutes": 30,       # 1回の長さの上限
        "mirror": True,          # 映像を鏡のように左右反転して見せる（カメラを上から机に向けるときは false）
        "camera": "",            # Mac で使うカメラの名前の一部（例 "iPhone"・"デスクビュー"）。空なら Mac の既定。画面の「切替」で選んだものが先
        "vision_model": "lite2",  # 物の見分け役：lite2（似た物を見分けやすい）／lite0（軽い）
        "vision": True,          # 画面の中で物と手を見つけて枠を出す（MediaPipe。最初に約30MB取ってくる。映像は外に送らない）
        "photo": True,           # 「メモして」のとき、そのときの映像を1枚、写真としてノートに添える（Cmd の中に置く）
        "recall": False,
        # 1日の目安（状態の画面の「GEMINI LIVE」に出す）。Gemini は残りを教えてくれないので Ray が数える。0 は目安なし（使った分だけ出す）
        "tpm_limit": 65000,      # Live の無料枠の上限：1分あたりのトークン（AI Studio の Rate limits。1日の回数は無制限）
        "daily_minutes": 0,
        "daily_tokens": 0,
        "usage_file": "~/.ray/live-usage.json",  # 数えた分の置き場（机の Ray と iPhone 用の Ray で同じにする）
        # 枠の取り直し：Gemini Live の位置は粗いので、示したときに細かい写真1枚をふつうの Gemini に見せて位置を聞き直す
        "locate": True,
        "locate_model": "gemini-flash-lite-latest",
        # 身だしなみチェック（looks.py）：髪・服を見てもらう。look_check の道具で、天気・今日の予定・持っている服を Gemini に渡す
        "looks": True,
        "look_context": True,    # 天気・今日の予定・クローゼットの台帳を渡す（持ち主が許可した。false で渡さない）
        "look_dir": "~/.ray/looks",  # OK だった写真の置き場（この Mac の中。Cmd には入れない）
        "look_keep": 30,         # 残す枚数（新しいものから）
        "photo_store": "local",  # メモの写真の置き場：local（この Mac の中・既定）／cmd（Cmd のその日のフォルダ。リポジトリがふくらむ）
        "photo_dir": "~/.ray/photos",
        "photo_keep": 200,       # メモの写真を残す枚数（新しいものから）         # true にすると、過去の「カメラで相談.md」の行を Google に渡して思い出せる（既定は渡さない）
    },
    # 手で操作するモード：「手で操作して」で、カメラで手の形を見て Ray を動かす（👍 はい・👎 いいえ・✋ 止める・左右に払って次／前）
    # カメラは Mac の中だけで使う（映像は外に送らない）。手が見えないまま idle_minutes 分たつと止まる
    "gesture": {"enabled": True, "idle_minutes": 10},
    # 顔チェック（facecheck.py）：「顔チェック」で、カメラに顔を映して心拍数を測る。10秒続けて映れば測れ、はっきり取れないときは seconds 秒まで続ける。既定は、言われたときだけ。auto = true なら、言わなくても、画面の前に顔が映れば測る（測れたら every_hours 時間は休み、カメラも切る）。映像は残さず、外にも送らない
    "face": {"enabled": True, "seconds": 45, "auto": False, "every_hours": 3},
    "wake": {
        "enabled": False,
        # openWakeWord のモデル（.onnx / .tflite）。「レイ」は自分で学習させたものを指定
        "model": "",
        "threshold": 0.5,
        # 呼ばれたあと、この秒数黙ったら聞き取りを終える
        "silence_sec": 1.2,
        "max_sec": 15,
        # 空耳を減らす（2026-12-14）。quiet_before：呼ぶ前のひと息（秒）。文の途中の「レイ」（冷蔵庫など）には反応しない。0 で見ない
        # word_sec：呼び名を言い終わるまでの長さの目安（秒）。「ヘイ、レイ」のように長い呼び名で反応しにくければ上げる
        "quiet_before": 0.3,
        "word_sec": 1.2,
        # confirm：反応したら、その音を手元の Whisper で文字にし、names のどれかが1語として入っているときだけ呼ばれたとみなす
        # confirm_after：反応したあと、何秒分の音を足して聞き直すか（呼び名の終わりが切れないように）
        "confirm": True,
        "names": ["レイ", "Ray"],
        "confirm_after": 0.3,
        # cue_first：反応したらすぐ「ポン」（聞き直して違えば取り消す）。false なら画面だけすぐ出し、音は確かめてから鳴らす（空耳では鳴らないが、音は1〜3秒遅れる。2026-12-27 から既定）
        "cue_first": False,
        "confirm_hint": "",  # 1回目の聞き直しで呼び名が無く、何か話していたとき、これをヒントにもう一度聞く（「。」で区切った呼び名のどれかそのものなら通す）
        # 空耳から学び直す（段階1。ray/wakelog.py）：反応したときの点数・聞き直しの結果・特徴の数字を ~/.ray/wake/ にためる（Mac の外に出さない）
        # keep_audio：生の音も keep_days 日だけ残す（仕分けを耳で確かめたいとき）。daily_max：1日に種類ごとためる上限
        "collect": True, "keep_audio": False, "keep_days": 7, "daily_max": 30,
        # 段階2（ray/wakemodel.py）：見分け役の試験の合格ライン。本物の呼びかけを min_recall 以上通し、空耳を min_cut 以上止める
        "min_recall": 0.95, "min_cut": 0.3,
    },
    # usage：Claude（Pro の枠）と Gemini（無料枠）の残りを画面の隅に出す
    # theme：画面の見た目。neon（暗い背景・オレンジの光）／blueprint（明るい設計図風）／blueprint-dark（同じ形の暗い色）
    # browser：起動時に画面を開くブラウザ（Mac のアプリ名。"Safari"・"Google Chrome" など）。"" ならふだん使うブラウザ
    "ui": {"enabled": True, "port": 8765, "open_browser": True, "usage": True, "theme": "blueprint", "browser": "Safari",
           "island": True, "island_app": "~/.ray/RayIsland.app",  # 上のまん中に出る小さな窓（desk/island/build.sh で作る）。false で出さない
           "chat_dir": "~/RayChat",  # チャットの Ray（RayChat のクローン）。/chat で出す
           "chats_dir": "",  # RayChat のチャットを残す場所。空なら Cmd の Data/ray/chats（コミットする。2026-12-12 から）
           "ray_dir": "~/.ray"},  # Cmd に入れないもの（通知の鍵・頼みごとの記録・リマインダー）
    # 天気の場所（open-meteo）
    "weather": {"place": "横浜", "latitude": 35.44, "longitude": 139.64},
    # 会話の記録。Data/voice/ にすると Cmd の Actions がデイリーに書き足すので、別の場所に置く
    # 決まった頼みごと（やることの追加・体の記録・予定の確認）を、Claude を呼ばずに Ray が片づける（actions.py）
    # jot：予定・その日のメモを足す頼みを、学習に使わない無料枠に読み取らせて Ray が書く（jot.py）。false なら Codex → Claude
    "actions": {"enabled": True, "push": True, "jot": True},
    # サーバーの Ray（python -m ray --server。iPhone から使う）。listen は 127.0.0.1 のまま tailscale serve で開く
    # self_improve：iPhone のチャットからも、Ray のコード（actionwithvoice・RayChat）を直せる。false で iPhone からは書きかえさせない
    # phone_wake：iPhone の Ray の画面を開いている間も、呼び名で呼べる（[wake] が使えるとき。2026-12-21）
    "server": {"listen": "127.0.0.1", "port": 8765, "token": "", "self_improve": True, "phone_wake": True},
    # Ray から声をかける（routine.py）。机にいないとき・会話の途中・「今日は静かに」のあとは話さない
    # タイマー：鳴ったとき、止めるまでアラームの音をくり返す（alarm.py）。「アラームなしで3分タイマー」で、その回だけ切れる
    "timer": {"alarm": True, "alarm_sec": 60},
    "routine": {"enabled": True, "present_sec": 180, "sleep_question": True, "create_daily": True, "expect_sec": 180,
                "morning": {"enabled": True, "from": "05:00", "until": "11:00"},
                "remind": {"enabled": True, "lead_min": 10},
                "evening": {"enabled": True, "at": "22:00", "until": "23:59"}},
    "log": {"enabled": True, "push": True, "dir": "Data/ray", "push_delay": 60},
    # 振り分けの分類モデル（段階1：見るだけ。2026-12-14）。true にすると、モデルの当て（intent・intent_p）を記録に足す。振り分けは変えない
    # model：重みの JSON（python -m ray --intent-train で作る）。空なら ~/.ray/intent/model.json
    # 段階2（2026-12-14）：use = true で、ルールで決まらない質問だけモデルの当てを使う（外に出さない側へ寄せる・検索を先に）
    # min_p：これより確からしくない当ては使わない。search = false で、検索の当ては使わない
    # 段階3：override = true で、ルールが外に出す側（天気・調べもの・雑談）と決めても、モデルがお金・体調・予定・Cmd の話と
    # override_min_p 以上で当てたら外に出さない（外へ出す向きの上書きはしない）
    "intent": {"enabled": False, "model": "", "use": False, "min_p": 0.85, "search": True,
               "override": False, "override_min_p": 0.9},
    # Ray から Kaggle を動かす（段階1：python -m ray --kaggle ...）。username：Kaggle のユーザー名（Dataset と Notebook の名前に使う）
    # min_accuracy：取ってきたモデルを入れ替えてよい正解率（Kaggle に出していない記録で試す）。鍵は kaggle auth login（Ray は読まない）
    # voice：声で動かす（「振り分けのモデルを学習し直して」など。ray/kagglevoice.py）。username が無ければ使わない
    # suggest：記録がたまったら、朝のまとめで学習し直すか聞く（前の学習から every_days 日・外に出してよい記録が min_new 件増えたら）
    # auto_use：試験に通ったモデルを、言われる前に入れ替える（既定は言われるまで待つ）
    # 今日の服の提案（ray/outfit.py。2026-12-14）：「今日何着よう？」に、クローゼットの 👍/👎 と天気から選んで答える（Mac の中だけ）
    # outer_below：最高気温がこれより低ければアウターを入れる。brief：朝のまとめにも入れる
    "outfit": {"enabled": True, "outer_below": 18, "brief": False},
    # Ray の手（段階A：読むだけ。ray/hands.py）：RayScreen が前面の窓の部品の一覧を読む。送り先の試験は --hands-bench
    "hands": {"dir": "~/.ray/hands", "max_elements": 150, "ocr": True, "timeout": 60, "max_tokens": 2000,
              # 試す AI。tier:名前[:モデル] は [free] tiers の no_training = true の段だけ。Gemini などは断る
              "candidates": ["tier:cloudflare:@cf/openai/gpt-oss-120b", "codex", "claude"]},
    # Cmd への書きこみの試験（--write-bench。ray/writebench.py）：candidates は、何も書かずに流したときに比べる AI
    "writebench": {"dir": "~/.ray/write", "candidates": ["ray", "codex", "claude"]},
    # compe：朝のまとめで、compe_words で探した新しいコンペを知らせる（1日1回・同じものは1回だけ。送るのは探す言葉だけ）
    "kaggle": {"username": "", "min_accuracy": 0.8, "voice": True,
               "suggest": True, "every_days": 7, "min_new": 30, "auto_use": False,
               "compe": True, "compe_words": ["speech", "audio", "voice"]},
    # Ray からの声かけ（調べもの・Kaggle の知らせなど）。wait_sec：会話の途中なら終わるまで待つ。これより長く待ったら捨てる
    "notify": {"wait_sec": 600},
    # 見守り（heartbeat.py）：数分ごとに Cloudflare（actionwithvoice の /ray/alive）へ「生きている」と知らせる。
    # 止まったら Cloudflare がスマホ（ntfy）に知らせる。url は https://actionwithvoice.〜.workers.dev、token は ACCESS_KEY と同じ
    # 食事記録アプリの写真（mealphoto.py）：サーバーの Ray が、Cmd の Data/shokuji-photos を見張り、Codex に見せて栄養の下書きを作る
    "mealphoto": {"enabled": True, "every_sec": 60, "branch": "main"},
    "watch": {"url": "", "token": "", "every_sec": 300},
    # RayChat の日記（diary.py）。token：iPhone の Overland が位置を送るときの合言葉（空なら Ray が作る）
    # places：名前をつける場所（{ 家 = "35.45, 139.63" }）。その場所は Google に送らず、Cmd にも緯度経度を書かない
    "diary": {"token": "", "places": {}},
    # 効果音（起動・終了・聞き取り開始・完了・失敗などの大事な出来事だけ）。Mac の afplay で鳴らす
    # night の時間は night_volume まで下げる（0 なら夜は無音。night を空にすると、いつも同じ音量）
    "sfx": {"enabled": True, "volume": 0.5, "pitch": 0.5, "night": "22:00-07:00", "night_volume": 0.25},
}


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in extra.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


KEYS_FILE = Path(__file__).resolve().parent.parent / "keys.env"  # API の鍵（Git に入らない）


def load_keys(path: str | Path = KEYS_FILE, env=None) -> list[str]:
    """keys.env の `export 名前="鍵"` を環境変数に入れる。空の行は飛ばし、書いてある鍵はシェルの値より優先する
    （Ray は自分で起動し直すとき前の環境を引き継ぐので、シェルを開き直さなくても新しい鍵が効くように）"""
    env = os.environ if env is None else env
    path = Path(path).expanduser()
    if not path.exists():
        return []
    names = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        name, eq, value = line.partition("=")
        name, value = name.strip(), value.split(" #")[0].strip()
        if not eq or not name.isidentifier():
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value:
            env[name] = value
            names.append(name)
    return names


def load(path: str | Path | None = None) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    if path is None:
        path = Path(__file__).resolve().parent.parent / "config.toml"
    path = Path(path).expanduser()
    if path.exists():
        with path.open("rb") as f:
            cfg = _merge(cfg, tomllib.load(f))
    cfg["cmd_dir"] = str(Path(cfg["cmd_dir"]).expanduser())
    for key in ("whisper_cpp_model",):
        cfg["stt"][key] = str(Path(cfg["stt"][key]).expanduser())
    if cfg["wake"]["model"]:
        cfg["wake"]["model"] = str(Path(cfg["wake"]["model"]).expanduser())
    return cfg
