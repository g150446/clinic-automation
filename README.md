# clinic-automation

クリニック業務の自動化用スクリプト集。

## fetch_lolipop_mail.py

ロリポップの IMAP 受信トレイから、指定日（日本時間）に受信したメールまたは添付 PDF を保存します。

```sh
python3 fetch_lolipop_mail.py 2026-11-20            # ./mail/2026-11-20/*.eml
python3 fetch_lolipop_mail.py 2026-11-20 --pdf-only # ./mail/2026-11-20/pdf/*.pdf
```

認証情報はスクリプトと同じ場所の `info.txt`（`--credentials` で変更可）から読み込みます。
`info.txt.example` をコピーして作成してください（1行目: メールアドレス、2行目: パスワード）。

## fetch_recent_fax.py（直近の FAX のうち未保存分だけ取得）

受信トレイから、受信日（日本時間）が今日から指定日数前以降の FAX（PDF 添付メール）のうち、まだローカルにないものだけを `./mail/YYYY-MM-DD/pdf/` に保存します。`fax/` と `mail/` の下に同じメール（`{UIDVALIDITY}-{UID}-*.pdf`）の PDF があれば、保存済みとして取得しません。メールは既読にしません。Slack 通知・文字起こし・`fax/state.json` の更新はしません。

```sh
python3 fetch_recent_fax.py --dry-run   # 未保存のメールを表示するだけ
python3 fetch_recent_fax.py             # 過去7日分の未保存 PDF を保存
python3 fetch_recent_fax.py --days 14   # 期間を変える
```

## transcribe_fax.py（FAX の PDF を Markdown に文字起こし）

`mail/` の下にある PDF のうち、同名の `.md` がまだないものを OpenRouter のモデルで文字起こしし、PDF の隣に `.md` として保存します。`.env` の `OPENROUTER_API_KEY` を使います。Slack 通知・モバカル登録はしません。

```sh
python3 transcribe_fax.py --dry-run        # 変換対象を表示するだけ
python3 transcribe_fax.py --days 7         # 受信日フォルダーが直近7日の PDF だけ
python3 transcribe_fax.py                  # mail/ の下ですべて
python3 transcribe_fax.py path/to/a.pdf    # 指定した PDF だけ（--force で既存の .md も作り直す）
```

出力は fax_watcher の `.md` と同じ見出し形式（`# FAX YYYY-MM-DD 受信`、ページごとに `## ページ N`）です。表は Markdown の表で、結合セルがある表だけ HTML の `<table>`（`rowspan`/`colspan`）で書きます。チェックボックスは ☑/□ で表します。1件失敗しても残りを続け、失敗があれば終了コード 1 を返します。

## read_pdf_with_gemini.py

OpenRouter 経由のモデルで PDF を全文文字起こしし、標準出力に出力します。

```sh
export OPENROUTER_API_KEY=...
python3 read_pdf_with_gemini.py path/to/file.pdf [--model MODEL_ID]
```

## fax_watcher.py（FAX 監視の常駐スクリプト）

1分ごとに受信トレイを確認し、PDF が添付された新着メール（FAX）を見つけたら次を行います。

1. PDF を `fax/YYYY-MM-DD/` に保存
2. LLM（OpenRouter）で全文を文字起こしし、同じ名前の `.md` に保存
3. 文字起こしを LLM で要約し、Slack の #FAX チャンネルに投稿

- 初めて起動したときは、その時点を起点にします（過去のメールは処理しません）。読み取り位置は `fax/state.json` に保存します。
- メールは既読にしません（読み取り専用で開きます）。
- 処理に失敗したメールは次の周回でやり直します。同じメールが3回続けて失敗したら、#FAX に失敗を知らせて次へ進みます。

```sh
cp .env.example .env   # OPENROUTER_API_KEY / SLACK_BOT_TOKEN / SLACK_CHANNEL_ID を記入
python3 fax_watcher.py --once   # 1回だけ確認
python3 fax_watcher.py          # 常駐（Ctrl+C で終了）
```

### Slack の準備（初回のみ）

1. https://api.slack.com/apps で「Create New App」→「From a manifest」を選び、次を貼り付けます。

   ```yaml
   display_information:
     name: FAX 通知
   features:
     bot_user:
       display_name: fax-bot
   oauth_config:
     scopes:
       bot: [chat:write]
   settings:
     org_deploy_enabled: false
     socket_mode_enabled: false
   ```

2. 「Install to Workspace」でインストールし、「OAuth & Permissions」の Bot User OAuth Token（`xoxb-…`）を `.env` の `SLACK_BOT_TOKEN` に設定します。
3. #FAX で `/invite @fax-bot` を実行します。チャンネル名を右クリック →「リンクをコピー」で得られる URL の末尾の `C…` を `SLACK_CHANNEL_ID` に設定します。

要約には患者名などが含まれることがあるため、#FAX はプライベートチャンネルにすることをおすすめします。

同じ bot は、電話の要約の #tel への投稿にも使っています（`asterisk-voice-ai` の `bridge/call-notifier.js`。投稿するのは電話サーバー dev-g3plus のブリッジで、トークンを `/etc/default/voice-ai-bridge` の `SLACK_BOT_TOKEN` にも設定します）。bot の名前は「Basic Information → Display Information」と「App Home」で変えられ、トークンは変わりません。

### モバカルへの文書カルテ登録（オプション）

FAXから患者を照合できたときは、日本時間の受信日で「文書」のカルテを新規作成します。所見には受信日時と対象患者分の全文文字起こしを記載し、画像化した該当ページまたは切り出した範囲を添付します。氏名が完全一致する患者が1人で、FAXにある生年月日・患者番号と矛盾しない場合に登録します。同姓同名は追加情報で1人に絞れた場合に登録します。

**文書カルテ登録時の指示**。保存前に、新規の文書カルテに前回から自動コピーされた院外・院内処方とレセプト算定オーダーを削除する。対象は今回の未保存の文書カルテに限る。処方欄と算定・行為欄が空であることを確認してから、FAXの所見と添付画像を保存する。空欄を確認できない場合は保留する。

1. [agent-browser と Chromium](https://agent-browser.dev/installation) をローカルに用意します。`cargo build --release --locked --manifest-path ../ehr-browser/Cargo.toml` で `ehr-browser` をビルドし、モバカル画面に表示される医院名と実行ファイルの絶対パスを `.env` に設定します。`agent-browser` が常駐時の `PATH` にない場合は `EHR_AGENT_BROWSER_PATH` も指定します。
2. FAX botと同じmacOSユーザーで `ehr-browser mobacal login` を実行し、専用ブラウザのウィンドウで手動ログインしてからターミナルで Enter を押します。実行ファイルのパスを `.env` で指定した場合は、手動実行時も同じ実行ファイルと環境変数を使います。`FAX_MOVACAL_URL` を変更した場合は `login --url` に同じURLを指定します。ログインの失効時や専用ブラウザの終了後は、同じコマンドで再ログインします。
3. 同じユーザーで Codex CLI にログインし、常駐に使うPythonに `python3 -m pip install PyMuPDF` で画像化の依存関係を入れます。既存のSlack通知には従来どおりOpenRouterを使います。カルテ登録用の画像と全文の抽出にはCodexを使います。
4. 既存サービスを再起動する前に `FAX_MOVACAL_FROM` に今後の開始日時を設定し、常駐と同じPythonで `python3 fax_watcher.py --movacal-check` を実行します。このコマンドは受信、Slack投稿、カルテ保存をせず、Codexの認証とモバカルのログインを確認します。許可済みのテスト用カルテでフォーム入力・画像添付・保存後の再表示まで検証してから、常駐を切り替えます。

`FAX_MOVACAL_FROM` が空ならモバカル登録は無効です。設定時刻より前のFAXは、モバカルへ遡及登録しません。カルテ登録の進捗は `fax/movacal/` に保存します。登録先・切り出し範囲・保存結果を確認できない場合は、既存の `#FAX` に受信日時と登録識別子を通知します。保存操作中に接続が途切れた場合は次の周回で既存記録を確認し、確認できないときは通知して保留します。

### launchd で常駐させる（macOS）

```sh
cp launchd/jp.clinic.fax-watcher.plist.example ~/Library/LaunchAgents/jp.clinic.fax-watcher.plist
# plist の /path/to/clinic-automation と python3 のパスを書き換える
mkdir -p fax
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/jp.clinic.fax-watcher.plist
launchctl print gui/$(id -u)/jp.clinic.fax-watcher | grep state   # 動作確認
tail -f fax/watcher.log                                           # ログ
launchctl bootout gui/$(id -u)/jp.clinic.fax-watcher              # 停止
```

## caravan_client.py（訪問予定の取得）

Claude Code に登録している caravan（Open Caravan の MCP サーバー `scripts/mcp.ts`）を子プロセスとして起動し、予定・患者・スタッフ・勤務予定を JSON で取得します。端末証明書と API トークンは Open Caravan 側の `.env.mcp` だけが読みます。`.env` に `CARAVAN_MCP_DIR`（Open Caravan のフォルダー）を設定してください。node が PATH にない場合（launchd など）は `CARAVAN_NODE_PATH` も設定します。Node 24 以降が必要です。

```bash
python3 caravan_client.py appointments --from 2026-12-14 --to 2026-12-21   # to は含まない、最大62日
python3 caravan_client.py patients --month 2026-12
python3 caravan_client.py staff
python3 caravan_client.py shifts --month 2026-12
```

```python
from caravan_client import Caravan
with Caravan.from_env() as caravan:
    appointments = caravan.list_appointments("2026-12-14", "2026-12-21")
```

読み取りだけを提供します。予定の登録・移動・取り消し、希望/NGの更新、勤務予定の修正は、内容を確認して承認してから行う決まりなので、Claude Code から行ってください。

## visit_karte_check.py（訪問カルテの確認）

朝に一度起動すると、caravan から当日の自分の訪問予定（担当が `CARAVAN_STAFF_ID` で、患者のいる予定）を取り、各予定の開始30分後にモバカルを確認します。確認するのは、その患者の当日のカルテ（文書を除く）があるか、行為欄（算定）が1件以上あるか、医事文書タブの当日の処方せんが FAX されたか（FAX送信履歴がある、またはステータスが「FAX済」）です。当日のカルテに院外処方があるのに当日の処方せんがない場合も知らせます。問題があったとき（カルテがない、算定が空、処方せんが未送信・未作成、患者を1人に絞れない、確認できない）だけ Slack に投稿し、最後の確認が終わると終了します。モバカルは読むだけで、カルテや文書の作成・編集・保存・FAX送信はしません。

```bash
python3 visit_karte_check.py --dry-run   # 今日の確認予定を表示するだけ
python3 visit_karte_check.py             # 起動したまま、時刻になったら確認する
```

- `.env` に `CARAVAN_MCP_DIR`、`CARAVAN_STAFF_ID`、モバカルの設定（`FAX_MOVACAL_CLINIC`、`EHR_BROWSER_PATH` など）、Slack の設定が必要です。通知は FAX とは別の #visit-check に送ります。#visit-check をプライベートで作り、`/invite @faxbot` で bot を招き、チャンネルのリンク末尾の `C…` を `VISIT_CHECK_SLACK_CHANNEL_ID` に設定します（未設定なら `SLACK_CHANNEL_ID` に送ります）。通知には患者名が載ります。
- ehr-browser の `visit` 操作を使うため、ehr-browser を作り直す必要があります（FAX 監視と同じ専用セッションとログインを使います。FAX 監視が使用中のときは2分おきに3回まで試します）。
- 予定は起動時に一度だけ取得します。失敗したら1分おきに5回まで試し、それでも取れなければ Slack に知らせて終了します。起動後に予定が変わったら、起動し直してください。起動が遅れて確認時刻を過ぎていた予定は、すぐに確認します。
- 患者は caravan の氏名でモバカルを検索し、氏名が完全に一致する患者が1人だけのときに確認します。
- 予定がある日は起動時にモバカルのログインも確かめ、切れていれば Slack に知らせます。最初の確認までに `ehr-browser mobacal login` で再ログインしてください。

### launchd で毎朝8時に起動する（macOS）

`PY` は Python 3.9 以降、`NODE_BIN` は node と agent-browser があるフォルダーです。

```sh
PY=$(which python3); NODE_BIN=$(dirname "$(which node)")
sed -e "s#/path/to/clinic-automation#$PWD#g" -e "s#/path/to/python3#$PY#" -e "s#/path/to/node/bin#$NODE_BIN#" \
  launchd/jp.clinic.visit-karte-check.plist.example > ~/Library/LaunchAgents/jp.clinic.visit-karte-check.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/jp.clinic.visit-karte-check.plist
tail -f fax/visit-check.log                                       # ログ（患者名を含む）
launchctl bootout gui/$(id -u)/jp.clinic.visit-karte-check        # 停止
```

Mac がスリープしている間（ふたを閉じたときなど）は起動も確認も止まり、復帰後に遅れて行います。時刻どおりに確認するには、電源につないでスリープさせないでください。node を入れ直してフォルダーが変わったら、登録し直してください。

## 注意

`info.txt`・`.env`・`mail/`・`fax/`・PDF・メールファイルは認証情報や患者情報を含むため `.gitignore` で除外しています。
