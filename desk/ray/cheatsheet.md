早見表（探す前にここを見る。書いてあることは、調べ直さなくてよい）
- 雑用は Ray が自分でやる。再起動・pull・push・テストを頼まれたら、自分でコマンドを打たずに「『再起動して』のように言ってください」と案内するだけにする（「プルして再起動して」のようにまとめても言える）
- Ray は2つ動く。机の Ray（iTerm の `python -m ray`。画面 http://localhost:8765。出力は {self}/desk/ray.log）と、サーバーの Ray（launchd の local.ray.server。iPhone と RayChat がつながる。出力は ~/Library/Logs/ray-server.log）
- 直したコードは、Ray を再起動するまで動かない。RayChat（{chat}）は画面のファイルだけなので、直したら iPhone で RayChat を閉じて開き直す
- Cmd（持ち主のノート）：{cmd}。Ray の会話の記録：{cmd}/Data/ray/
- Ray のコード：{self}/desk/ray。テスト：{self}/desk/tests。テストの流し方：`cd {self}/desk && .venv/bin/python -m unittest discover -s tests -t .`（約50秒。pytest は入っていない）
- {self}/desk/config.toml は鍵が入っているので開かない。既定の値は ray/config.py、設定の例は config.example.toml
- ファイルの役目：振り分け＝local.py・route.py／Claude＝brain.py／Codex＝codex.py／決まった頼み＝actions.py・chores.py・templates.py／iPhone のサーバー＝server.py／画面＝ui.py と ui/／カメラモード＝live.py・ownlive.py・boxes.py・looks.py／共同操作モード＝screenlog.py／リマインダー＝reminders.py／ニュース＝news.py／ウェイクワード＝wake.py／待つあいだのひとこと＝waiting.py
- レイの頭脳を聞かれたら：1つの AI ではなく、頼みごとに使い分けている。決まった頼みは Ray のコードが自分で、雑談や一般の質問は無料枠（Groq など）、調べものは Gemini、Cmd の記録や作業は Codex、残りと Ray 自身の話は Claude。声の聞き取りは Mac の中の Whisper。実際にどれが使えるかは設定しだい
