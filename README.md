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

`mail/` の下にある PDF のうち、同名の `.md` がまだないものを文字起こしし、PDF の隣に `.md` として保存します。文字起こしには ChatGPT か Antigravity のサブスクリプションを使います（下の「LLM（サブスクリプションのみ）」）。Slack 通知・モバカル登録はしません。

```sh
python3 transcribe_fax.py --dry-run        # 変換対象を表示するだけ
python3 transcribe_fax.py --days 7         # 受信日フォルダーが直近7日の PDF だけ
python3 transcribe_fax.py                  # mail/ の下ですべて
python3 transcribe_fax.py path/to/a.pdf    # 指定した PDF だけ（--force で既存の .md も作り直す）
```

出力は fax_watcher の `.md` と同じ見出し形式（`# FAX YYYY-MM-DD 受信`、ページごとに `## ページ N`）です。表は Markdown の表で、結合セルがある表だけ HTML の `<table>`（`rowspan`/`colspan`）で書きます。チェックボックスは ☑/□ で表します。1件失敗しても残りを続け、失敗があれば終了コード 1 を返します。

## read_pdf_with_llm.py

PDF を全文文字起こしし、標準出力に出力します（各ページを画像にして LLM に渡します）。

```sh
python3 read_pdf_with_llm.py path/to/file.pdf [--llm codex|agy]
```

### LLM（サブスクリプションのみ）

このリポジトリでは OpenRouter など API キーで従量課金されるサービスは使いません。LLM は、この Mac でログインした次の CLI だけを使います（`capture_llm.py`）。

- `codex`（既定）: Codex CLI。ChatGPT のプランでログインします。読み取り専用で動かし、ツール操作があれば中止します。
- `agy`: Antigravity CLI（Google AI Pro でログイン）のヘッドレス実行（`agy -p`）。画像を読めることをサンプルで確認してから使ってください。

受信した FAX の読み取り（`fax_watcher.py` の文字起こし・要約、モバカル登録用の抽出、`register_fax_movacal.py`・`transcribe_fax.py`・`read_pdf_with_llm.py`）は `.env` の `FAX_LLM`（既定は `codex`。`agy` も選べます）で、撮影した書類の振り分けは `CAPTURE_LLM` で選びます。モデルは `FAX_CODEX_MODEL`・`FAX_AGY_MODEL`（省略時は各 CLI の既定）。画像化に PyMuPDF（`python3 -m pip install PyMuPDF`）が必要です。

## fax_watcher.py（FAX 監視の常駐スクリプト）

1分ごとに受信トレイを確認し、PDF が添付された新着メール（FAX）を見つけたら次を行います。

1. PDF を `fax/YYYY-MM-DD/` に保存
2. LLM（ChatGPT か Antigravity のサブスクリプション。`FAX_LLM`）で全文を文字起こしし、同じ名前の `.md` に保存
3. 文字起こしを LLM で要約し、Slack の #FAX チャンネルに投稿

- 初めて起動したときは、その時点を起点にします（過去のメールは処理しません）。読み取り位置は `fax/state.json` に保存します。
- 2回目以降は、既定では前回の位置から続けます（止まっていた間に届いた分もまとめて処理します）。起動時に起点を選び直せます。
  - `--from-now`: 今を起点にし、これから届く分だけを処理します（止まっていた間の分は処理しません）。
  - `--since 2026-12-24` / `--since 2026-12-24T18:00`: その日時（日本時間）以降に受信した分から処理します。前回の位置より前を指定しても、Slack に投稿済みの添付は二度投稿しません。
  - 起点を選び直すのは起動した最初の周回だけです。launchd に登録するときはこのオプションを付けず、起点を選び直したいときだけ手で1回 `--once` と一緒に実行してください（例: `python3 fax_watcher.py --from-now --once`）。
- メールは既読にしません（読み取り専用で開きます）。
- 処理に失敗したメールは次の周回でやり直します。同じメールが3回続けて失敗したら、#FAX に失敗を知らせて次へ進みます。

```sh
cp .env.example .env   # SLACK_BOT_TOKEN / SLACK_CHANNEL_ID を記入し、codex（または agy）にログイン
python3 fax_watcher.py --once   # 1回だけ確認
python3 fax_watcher.py --from-now --once   # 読み取り位置を今に合わせて1回だけ確認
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

同じ bot トークンは、電話の要約の #tel への投稿にも使っています。トークンを作り直したら、電話サーバー側の設定も更新してください。bot の名前は「Basic Information → Display Information」と「App Home」で変えられ、トークンは変わりません。

### モバカルへの文書カルテ登録（オプション）

FAXから患者を照合できたときは、日本時間の受信日で「文書」のカルテを新規作成します。所見には受信日時と対象患者分の全文文字起こしを記載し、画像化した該当ページまたは切り出した範囲を添付します。氏名が完全一致する患者が1人で、FAXにある生年月日・患者番号と矛盾しない場合に登録します。同姓同名は追加情報で1人に絞れた場合に登録します。

**文書カルテ登録時の指示**。保存前に、新規の文書カルテに前回から自動コピーされた院外・院内処方とレセプト算定オーダーを削除する。対象は今回の未保存の文書カルテに限る。処方欄と算定・行為欄が空であることを確認してから、FAXの所見と添付画像を保存する。空欄を確認できない場合は保留する。

1. [agent-browser と Chromium](https://agent-browser.dev/installation) をローカルに用意します。`cargo build --release --locked --manifest-path ../ehr-browser/Cargo.toml` で `ehr-browser` をビルドし、モバカル画面に表示される医院名と実行ファイルの絶対パスを `.env` に設定します。`agent-browser` が常駐時の `PATH` にない場合は `EHR_AGENT_BROWSER_PATH` も指定します。
2. FAX botと同じmacOSユーザーで `ehr-browser mobacal login` を実行し、専用ブラウザのウィンドウで手動ログインしてからターミナルで Enter を押します。ログインは自動にもできます。Mac のキーチェーンに、サービス名 `ehr-browser.mobacal`・アカウントにモバカルのログインID・パスワードにモバカルのパスワード、の項目を1つ作り、`ehr-browser mobacal login --clinic 医院名` を一度手で実行してキーチェーンの確認で「常に許可」を選びます（ehr-browser を作り直したあとも同じ）。以後はログイン画面が出たら ehr-browser が自分でログインします。ログインを拒否されたときは自動ログインを止めるので、キーチェーンの項目を直してから同じコマンドを実行し直してください。実行ファイルのパスを `.env` で指定した場合は、手動実行時も同じ実行ファイルと環境変数を使います。`FAX_MOVACAL_URL` を変更した場合は `login --url` に同じURLを指定します。ログインの失効時や専用ブラウザの終了後は、同じコマンドで再ログインします。
3. 同じユーザーで Codex CLI にログインし、常駐に使うPythonに `python3 -m pip install PyMuPDF` で画像化の依存関係を入れます。Slack 通知用の文字起こし・要約も、カルテ登録用の画像と全文の抽出も、`FAX_LLM` で選んだ CLI（既定は Codex = ChatGPT のプラン）を使います。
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
- 患者は caravan の患者番号（モバカルの患者番号と同じ）でモバカルを探し、その番号の患者が1人だけのときに確認します。caravan に患者番号がない人だけ氏名で検索し、氏名が完全に一致する患者が1人だけのときに確認します。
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


## prescription_fax.py（当日の処方せんを前回と同じ薬局へ FAX）

今日の訪問予定の患者を1人だけ指定し、モバカルの医事文書タブにある当日の処方せんを、前回 FAX した処方せんと同じ薬局へ FAX します。

```bash
python3 prescription_fax.py --patient 123456          # 送信前の画面で止める（送らない）
python3 prescription_fax.py --patient 123456 --send   # 送信まで行う
python3 prescription_fax.py --patient 123456 --resend --send   # FAX 済みの処方せんをもう一度送る
```

- 患者は caravan の今日の予定（担当が `CARAVAN_STAFF_ID`）から、患者番号か氏名で1人を選びます。今日の予定にいない患者は扱いません。
- 送信先は、当日より前で最新の、FAX送信履歴がある処方せん（直近10件まで）の履歴の最新行の送信先です（窓口で渡した処方せんは履歴がないので飛ばします）。FAX 画面の送信先一覧に同じ名前の【薬局】がちょうど1件あるときだけ選びます。
- 当日の処方せんがない・2件以上ある・すでに FAX 済み、前回の送信先が分からない、などのときは送信画面を開く前に止まります。
- `--send` を付けないときは、専用ブラウザに送信先を入れた送信前の画面を出して終わります（送りません）。`--send` のときは続けて送信し、FAX送信履歴にその薬局の行が増えたことを確認します。確認の入力は求めないので、Claude Code などから実行できます。
- `--resend` を付けると、当日の処方せんがすでに FAX 済みでも止まらず、それまでの送信履歴（日時・宛先）を表示して送信前の画面まで進めます。送信の直前に履歴が準備したときから増えていないことを確かめ、送信後はその薬局への当日の行が1行増えたことを確かめます。
- 送信の直前に、画面が準備したときと同じ（同じ文書・送信先・FAX 番号のまま開いている）かを確かめ、FAX 監視などが同じセッションを使って画面が変わっていたら送りません。
- ehr-browser の `prescription_fax_prepare`・`prescription_fax_send` 操作を使うため、ehr-browser を作り直す必要があります。

## movacal_new_patients.py（モバカルの新しい患者を Open Caravan の取込 CSV にする）

モバカルで新しく登録した患者のうち、Open Caravan にまだない人を、Open Caravan の「CSV取込」（患者）で取り込める CSV に書き出します。Open Caravan には直接登録しません。

```sh
python3 movacal_new_patients.py --dry-run             # 新しい患者を表示するだけ
python3 movacal_new_patients.py                       # movacal_patients/新規患者_YYYY-MM-DD_HHMM.csv を書き出す
python3 movacal_new_patients.py --include-outpatient  # 訪問先区分が「外来」の患者も含める
```

- モバカルは ehr-browser の `recent_patients`・`patient_profile`（読み取りだけ）で読みます。FAX 監視と同じ専用セッションとログインを使い、使用中のときは30秒おきに3回まで試します。`.env` の `FAX_MOVACAL_CLINIC`・`EHR_BROWSER_PATH`（`FAX_MOVACAL_URL` は省略可）と、Open Caravan の患者を読むための `CARAVAN_MCP_DIR` が必要です。
- モバカルには登録日がないため、患者一覧を ID の新しい順に読み、Open Caravan に同じ患者番号がない人を集めます。登録済みの患者が20人続いたところで止めます（100人で足りなければ300人まで読みます）。
- 訪問先区分が「外来」の患者は対象にしません（人数だけ表示します）。
- CSV の列は Open Caravan のテンプレートと同じ（患者番号・氏名・ふりがな・住所・施設名・モバカルURL・申し送り）です。ふりがなはモバカルのカナ、住所は訪問先住所（郵便番号を除く）、モバカルURL は患者画面の URL です。申し送りは空欄です。
- 施設名は、モバカルの訪問先名称が Open Caravan の施設名と同じとき（空白と全角・半角の違いは無視）だけ入れます。違うときは空欄にして「施設を確認」と表示するので、取り込んだあとに患者の編集画面で施設を選んでください。
- 取り込むときは、Open Caravan の「CSV取込」で「患者」を選んでファイルを開き、プレビューですべての行が「追加」になっていることを確かめます。「更新」の行があれば取り込まないでください（Open Caravan の有効な患者しか照合できないため、無効にした患者と番号が同じだと、申し送りなどが空で上書きされます）。
- CSV には患者情報が入るので、`movacal_patients/`（権限 700、ファイルは 600）に書き出し、Git の対象外です。取り込んだら削除してください。

## capture_server.py（スマホで撮影した書類の受信・振り分け・Slack 承認）

Android アプリ [clinic-capture-android](../clinic-capture-android) で撮った写真とコメントを Tailscale 経由で受け取ります。LLM が送り先（診療・会計・クリニックの書類）と内容を推測し、プライベートチャンネル #capture-approval に**文字だけ**で投稿します（写真は Slack に上げません）。承認されたものだけを処理します。

- **診療**（`handler: movacal`）：皮膚所見、他院の採血、医療保険・介護保険の書類（介護認定結果通知・保険証など）をモバカルの文書カルテに登録し、写真を添付します。患者は Caravan の名簿と当日の訪問予定から候補を出し、Slack で選びます。FAX と同じ ehr-browser のセッションを使い、ehr-browser は `PHOTO-` の登録識別子に対応した版が必要です。
- **会計**（`handler: accounting`）：`会計関連/<区分>/日付_取引先_金額.jpg` に保存し、隣に freee の取引の下書き（`.json`）を置きます。freee にはまだ登録しません。
- **クリニックの書類**（`handler: archive`）：`~/Documents/clinic/<区分のフォルダー>/日付_題名.jpg` に保存します。

Slack の投稿では、送り先・区分・患者の選択、「修正」（日付・患者名・本文・金額などをモーダルで直す）、「承認」「却下」ができます。操作できるのは `CAPTURE_SLACK_APPROVERS` の人だけです。結果は投稿のスレッドに書きます。却下した写真は30日後、処理済みの写真は30日後に `capture/` から削除します。

### 送り先と保存場所の変更

`capture_destinations.json`（`capture_destinations.example.json` をコピー）で、送り先・区分・LLM 向けの説明・保存先（`root`）・フォルダー（`path`）・ファイル名（`filename`）を変えられます。テンプレートに使える値は `{date} {year} {month} {category} {folder} {title} {vendor} {amount}` です。ファイルは処理のたびに読み直すので、再起動は要りません。書き間違えたときは前の設定のまま動き、Slack に知らせます。

**新規フォルダー**：`"new_folders": true` の送り先（`handler: archive` のみ）では、新しいフォルダーを作って保存できます。スマホのコメントに「〇〇というフォルダを作って保存」のように書くか、Slack の区分の選択で「＋ 新規フォルダ作成…」を選んで名前を入れます。フォルダーは `root` の直下に作ります。承認して保存すると、その名前が `capture_destinations.json` の区分に追加され、次回から選択肢に出ます。既存の区分と同じ名前なら、その区分を使います。

保存したファイルは `capture/ledger.jsonl` に記録しています。フォルダーの構成を変えたあと、すでに保存したファイルも新しい構成に移すには次を実行します。

```sh
.venv/bin/python capture_relocate.py --dry-run   # 移動先を確認
.venv/bin/python capture_relocate.py             # 移動
```

### LLM

既定は FAX と同じ Codex（ChatGPT のプランでログインした Codex CLI。API キーは不要）です。`.env` の `CAPTURE_LLM=agy` で Antigravity CLI（Google AI Pro）に切り替えられます。agy は、ヘッドレス実行（`agy -p`）で画像を読めることをサンプル画像で確認してから使ってください（一度 `agy` を対話で起動してログインが必要です）。どちらも個人向けプランのため、Codex（ChatGPT の設定）と agy（Settings）の両方で、データをモデルの改善に使う設定をオフにしてください。

### 準備

1. `uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt`
2. `cp capture_destinations.example.json capture_destinations.json`（必要なら編集）
3. Slack アプリ「撮影承認」を作ります。https://api.slack.com/apps →「Create New App」→「From a manifest」に次を貼り付けます。

   ```yaml
   display_information:
     name: 撮影承認
   features:
     bot_user:
       display_name: capture-bot
   oauth_config:
     scopes:
       bot: [chat:write, groups:write, groups:read]
   settings:
     interactivity:
       is_enabled: true
     org_deploy_enabled: false
     socket_mode_enabled: true
   ```

   「Install to Workspace」でインストールし、Bot User OAuth Token（`xoxb-…`）を `CAPTURE_SLACK_BOT_TOKEN` に設定します。「Basic Information → App-Level Tokens」で `connections:write` のトークン（`xapp-…`）を作り、`CAPTURE_SLACK_APP_TOKEN` に設定します。
4. プライベートチャンネル #capture-approval を bot に作らせ、承認する人を招きます（`U…` は Slack のプロフィール →「︙」→「メンバー ID をコピー」）。表示された `C…` を `CAPTURE_SLACK_CHANNEL_ID` に、`U…` を `CAPTURE_SLACK_APPROVERS` に設定します。

   ```sh
   .venv/bin/python -c "
   import os; from fax_watcher import load_env; from pathlib import Path; load_env(Path('.env'))
   from slack_sdk import WebClient; c = WebClient(os.environ['CAPTURE_SLACK_BOT_TOKEN'])
   ch = c.conversations_create(name='capture-approval', is_private=True)['channel']['id']
   c.conversations_invite(channel=ch, users='U0123456789'); print(ch)"
   ```
5. `CAPTURE_BIND`（`tailscale ip -4` の値）を `.env` に設定します。トークンはありません。接続してきた端末を `tailscale whois` で調べ、Mac と同じ Tailscale ユーザーの端末（タグ付きのサーバーを除く）だけを受け付けます。さらに絞るときは `CAPTURE_DEVICES` に端末名を書きます。`tailscale` が `/usr/local/bin` にないときは `TAILSCALE_PATH` を設定します。
6. 起動して動作を確かめます：`.venv/bin/python capture_server.py`。別の端末から `curl http://<Mac の名前>:8765/api/health`。
7. スマホのアプリの設定には、Mac の名前（`tailscale status` の1列目。例 `my-mac`）だけを入れます。

### launchd で常駐させる（macOS）

```sh
NODE_BIN=$(dirname "$(which node)")
sed -e "s#/path/to/clinic-automation#$PWD#g" -e "s#/path/to/node/bin#$NODE_BIN#" -e "s#/Users/you#$HOME#" \
  launchd/jp.clinic.capture-server.plist.example > ~/Library/LaunchAgents/jp.clinic.capture-server.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/jp.clinic.capture-server.plist
tail -f capture/server.log
launchctl bootout gui/$(id -u)/jp.clinic.capture-server           # 停止
```

plist の PATH には `tailscale`（`/usr/local/bin`）と `codex`（`~/.local/bin`）のある場所も入れてください。

Slack のボタン操作は Socket Mode の接続を通って届くため、Mac が停止・スリープしている間に押したボタンは届かず、あとから送り直されることもありません。Slack との接続が2分以上切れたままになると、サーバーは自分で終了し、launchd が起動し直します。起動して接続できたときに承認待ちがあれば、#capture-approval に各投稿へのリンクをまとめて知らせるので、もう一度押してください（同じ承認待ちは6時間は繰り返し知らせません）。スマホからの送信は、Mac が戻るまでスマホ側で待って自動で再送します。

## 注意

`info.txt`・`.env`・`mail/`・`fax/`・`capture/`・PDF・メールファイル・画像は認証情報や患者情報を含むため `.gitignore` で除外しています。
