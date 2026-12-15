#!/usr/bin/env python3
"""直近の FAX（PDF 添付メール）のうち、ローカルに保存されていないものだけをダウンロードする。

- 受信日（日本時間）が「今日から --days 日前」以降のメールが対象。
- fax/ と mail/ の下に「{UIDVALIDITY}-{UID}-*.pdf」があるメールは保存済みとして取得しない。
- 未保存の PDF は mail/YYYY-MM-DD/pdf/ に保存する（fetch_lolipop_mail.py --pdf-only と同じ場所・名前）。
- メールは既読にしない。Slack 通知・文字起こし・fax/state.json の更新はしない。
"""

import argparse
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import imaplib
from pathlib import Path
import ssl
import sys

from fetch_lolipop_mail import (
    HOST, INTERNAL_DATE, JST, PORT, imap_data, imap_date, read_credentials, save_pdfs,
)


BASE_DIR = Path(__file__).resolve().parent


def saved_uids(search_dirs, mailbox_id):
    """保存済み PDF のファイル名から UID の集合を作る。"""
    prefix = f"{mailbox_id}-"
    uids = set()
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for path in directory.rglob(f"{prefix}*.pdf"):
            uid = path.name[len(prefix):].split("-", 1)[0]
            if uid.isdigit():
                uids.add(uid)
    return uids


def received_at(client, uid):
    metadata = imap_data(client.uid("FETCH", uid, "(INTERNALDATE)"),
                         "メールの受信日時を取得できませんでした。")
    match = INTERNAL_DATE.search(metadata[0] if isinstance(metadata[0], bytes) else metadata[0][0])
    if match is None:
        raise ValueError("メールの受信日時を読み取れませんでした。")
    received = parsedate_to_datetime(match[1].decode("ascii").replace("-", " ", 2))
    if received.tzinfo is None:
        raise ValueError("メールの受信日時にタイムゾーンがありません。")
    return received.astimezone(JST)


def fetch_recent(client, start_day, output, search_dirs, dry_run=False, log=print):
    """start_day（日本時間）以降の未保存 FAX を保存し、集計を返す。"""
    imap_data(client.select("INBOX", readonly=True), "受信トレイを開けませんでした。")
    _, uid_validity = client.response("UIDVALIDITY")
    if not uid_validity or not uid_validity[0] or not uid_validity[0].isdigit():
        raise ValueError("受信トレイの UIDVALIDITY を取得できませんでした。")
    mailbox_id = uid_validity[0].decode("ascii")

    # IMAP 検索はタイムゾーンを無視するため、広めに検索してから日本時間で絞る。
    rows = imap_data(client.uid("SEARCH", None, "SINCE", imap_date(start_day - timedelta(days=2))),
                     "メールを検索できませんでした。")
    existing = saved_uids(search_dirs, mailbox_id)
    result = {"target": 0, "existing": 0, "saved": [], "missing": [], "no_pdf": 0}
    for uid in rows[0].split():
        if not uid.isdigit():
            raise ValueError("メールの UID が不正です。")
        received = received_at(client, uid)
        if received.date() < start_day:
            continue
        result["target"] += 1
        uid_text = uid.decode("ascii")
        if uid_text in existing:
            result["existing"] += 1
            continue
        message_id = f"{mailbox_id}-{uid_text}"
        if dry_run:
            result["missing"].append(f"{received:%Y-%m-%d %H:%M} UID {uid_text}")
            continue
        parts = imap_data(client.uid("FETCH", uid, "(BODY.PEEK[])"),
                          "メールの本文を取得できませんでした。")
        message = next((part[1] for part in parts if isinstance(part, tuple)), None)
        if message is None:
            raise ValueError("メールの本文がサーバーから返りませんでした。")
        day_dir = output / f"{received:%Y-%m-%d}" / "pdf"
        before = set(day_dir.glob(f"{message_id}-*.pdf")) if day_dir.is_dir() else set()
        if save_pdfs(day_dir, message_id, message) == 0:
            result["no_pdf"] += 1
            continue
        for path in sorted(set(day_dir.glob(f"{message_id}-*.pdf")) - before):
            result["saved"].append(path)
            log(f"保存: {received:%Y-%m-%d %H:%M} 受信 → {path}")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=7, help="今日から何日前までを対象にするか（既定値 %(default)s）")
    parser.add_argument("--dry-run", action="store_true", help="保存せず、未保存のメールを一覧表示する")
    parser.add_argument("--credentials", type=Path, default=BASE_DIR / "info.txt",
                        help="IMAP 認証ファイル（既定値はスクリプトと同じ場所の info.txt）")
    parser.add_argument("--output", type=Path, default=BASE_DIR / "mail",
                        help="保存先（既定値 ./mail。その下の YYYY-MM-DD/pdf に保存）")
    parser.add_argument("--search-dir", type=Path, action="append",
                        help="保存済みの判定に使うディレクトリ（複数可。既定値 ./fax と ./mail）")
    args = parser.parse_args()
    if args.days < 0:
        parser.error("--days には 0 以上を指定してください。")
    search_dirs = args.search_dir or [BASE_DIR / "fax", BASE_DIR / "mail"]
    if args.output not in search_dirs:
        search_dirs = [*search_dirs, args.output]
    start_day = datetime.now(JST).date() - timedelta(days=args.days)

    try:
        address, password = read_credentials(args.credentials)
        with imaplib.IMAP4_SSL(HOST, PORT, ssl_context=ssl.create_default_context(), timeout=30) as client:
            try:
                client.login(address, password)
            except imaplib.IMAP4.abort:
                raise
            except imaplib.IMAP4.error:
                raise ValueError("IMAP の認証に失敗しました。info.txt の内容を確認してください。") from None
            result = fetch_recent(client, start_day, args.output, search_dirs, args.dry_run)
    except (imaplib.IMAP4.error, UnicodeError):
        print("IMAP の通信またはデータの読み取りに失敗しました。", file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print(f"取得エラー: {exc}", file=sys.stderr)
        return 1

    print(f"{start_day} 以降のメール {result['target']} 件（保存済み {result['existing']} 件）")
    if args.dry_run:
        print(f"未保存 {len(result['missing'])} 件:")
        for line in result["missing"]:
            print(f"  {line}")
    else:
        print(f"新規保存した PDF {len(result['saved'])} 件、PDF 添付なし {result['no_pdf']} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
