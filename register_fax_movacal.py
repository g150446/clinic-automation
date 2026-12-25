#!/usr/bin/env python3
"""FAX の PDF ファイルをモバカルの文書カルテに登録する（fax_watcher.py から分離した単体実行用）。

fax_watcher.py と同じ MovacalQueue・キュー保存先（既定値 fax/movacal）と
登録識別子（FAX-…）を使うため、同じメール由来の PDF は二重登録されない。
FAX_MOVACAL_FROM・Slack の設定は不要。

実行には PyMuPDF が入った Python（例: .venv/bin/python）を使う。
"""

import argparse
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import re
import sys

from fax_movacal import EhrBrowser, MovacalQueue, llm_choice, read_json, write_json
from fax_watcher import BASE_DIR, JST, load_env


UID_PART_NAME = re.compile(r"^(\d+-\d+)-(\d+)-.*\.pdf$", re.IGNORECASE)
FILENAME_TIMESTAMP = re.compile(r"(20\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})(?:_\d+)?\.pdf$", re.IGNORECASE)


def job_identifier(pdf_path):
    """PDF の登録識別子を返す。fetch_lolipop_mail / fax_watcher と同じ命名なら同じ ID にする。"""
    match = UID_PART_NAME.match(pdf_path.name)
    if match:
        uid_key = match.group(1)
        part = int(match.group(2))
        return "FAX-" + sha256(f"{uid_key}:{part}".encode()).hexdigest()[:24]
    return "FAX-" + sha256(pdf_path.read_bytes()).hexdigest()[:24]


def parse_received(pdf_path, raw=None):
    """受信日時（日本時間）を返す。--received > ファイル名の時刻 > 更新日時。"""
    if raw:
        text = raw.strip().replace(" ", "T", 1)
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"受信日時を読み取れません: {raw}") from None
        return dt.replace(tzinfo=JST) if dt.tzinfo is None else dt.astimezone(JST)

    match = FILENAME_TIMESTAMP.search(pdf_path.name)
    if match:
        parts = tuple(int(value) for value in match.groups())
        try:
            return datetime(*parts, tzinfo=JST)
        except ValueError:
            pass

    return datetime.fromtimestamp(pdf_path.stat().st_mtime, tz=JST)


def build_queue(queue_dir):
    """FAX_MOVACAL_FROM を要求せず、.env から MovacalQueue を構築する。"""
    clinic = os.environ.get("FAX_MOVACAL_CLINIC", "").strip()
    base = os.environ.get("FAX_MOVACAL_URL", "https://s2.movacal.net/25.6/").strip()
    if not clinic or not re.fullmatch(r"https://s2\.movacal\.net/25\.\d+/", base):
        raise ValueError("モバカルの医院名（FAX_MOVACAL_CLINIC）・URL（FAX_MOVACAL_URL）を確認してください。")
    browser = EhrBrowser(os.environ.get("EHR_BROWSER_PATH"), base, clinic)
    return MovacalQueue(
        queue_dir,
        datetime.min.replace(tzinfo=JST),
        browser,
        os.environ.get("CODEX_PATH"),
        os.environ.get("FAX_CODEX_MODEL") or None,
        llm_choice(),
    )


def register_pdf(queue, pdf_path, received, dry_run=False, log=print, notify=None):
    """1件の PDF をモバカル文書カルテへ登録し、終了コード（0: 完了、1: 要確認/保留）を返す。"""
    pdf_path = pdf_path.resolve()
    if not pdf_path.is_file():
        raise ValueError(f"PDF ファイルが見つかりません: {pdf_path}")

    identifier = job_identifier(pdf_path)
    path = queue.root / f"{identifier}.json"
    done_path = path.with_suffix(".done")

    if dry_run:
        if done_path.exists():
            state = "処理済み（.done）"
        elif path.exists():
            job = read_json(path)
            state = f"キューあり（status={job.get('status')}）"
        else:
            state = "未登録"
        log(f"識別子: {identifier}")
        log(f"受信日時: {received:%Y-%m-%d %H:%M:%S%z}")
        log(f"PDF: {pdf_path}")
        log(f"状態: {state}")
        return 0

    if done_path.exists():
        job = read_json(done_path)
        saved = sum(record["status"] == "done" for record in job.get("records", []))
        review = "あり" if job.get("reviews") else "なし"
        log(f"モバカル {identifier}: すでに処理済みです（登録確認 {saved}件、要確認 {review}）。")
        return 0

    if not path.exists():
        write_json(path, {
            "reference": identifier,
            "received": received.isoformat(),
            "pdf": str(pdf_path),
            "status": "pending",
        })

    job = read_json(path)
    messages = []
    queue.advance(path, job, notify or messages.append)
    for message in messages:
        log(message)

    if job["status"] == "done":
        path.replace(done_path)
        saved = sum(record["status"] == "done" for record in job.get("records", []))
        has_reviews = bool(job.get("reviews"))
        log(f"モバカル {identifier}: 登録確認 {saved}件、要確認 {'あり' if has_reviews else 'なし'}。")
        return 1 if has_reviews else 0

    detail = job.get("last_error") or "runtime"
    attempts = job.get("attempts", 0)
    log(f"モバカル {identifier}: 保留中（試行 {attempts}回、理由: {detail}）。解決後に再実行してください。")
    return 1


def main():
    load_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("pdfs", nargs="*", type=Path, help="登録する FAX の PDF ファイル")
    parser.add_argument("--check", action="store_true", help="PDF 登録はせず、PyMuPDF・モバカル・Codex を確認する")
    parser.add_argument("--dry-run", action="store_true", help="登録せず、識別子・受信日時・状態を表示する")
    parser.add_argument("--received", help="受信日時（ISO 8601。単一 PDF 指定時のみ有効。省略時はファイル名または更新日時）")
    parser.add_argument("--queue-dir", type=Path, default=BASE_DIR / "fax" / "movacal",
                        help="キュー・進捗ファイルの保存先（既定値 ./fax/movacal）")
    args = parser.parse_args()

    try:
        queue = build_queue(args.queue_dir.resolve())
        if args.check:
            status = queue.check()
            print(f"モバカル接続確認: {status}")
            return 0 if status == "ok" else 1
        if not args.pdfs:
            parser.error("登録する PDF ファイルを指定するか、--check を指定してください。")
        if args.received and len(args.pdfs) != 1:
            parser.error("--received は PDF を1つだけ指定するときに使えます。")
        if not args.dry_run:
            try:
                import pymupdf  # noqa: F401
            except ImportError:
                raise ValueError("PyMuPDF が必要です。.venv/bin/python で実行してください。") from None
    except (ImportError, OSError, ValueError) as exc:
        print(f"設定・確認エラー: {exc}", file=sys.stderr)
        return 1

    exit_code = 0
    for pdf in args.pdfs:
        try:
            received = parse_received(pdf, args.received)
            code = register_pdf(queue, pdf, received, dry_run=args.dry_run)
        except (OSError, ValueError) as exc:
            print(f"登録エラー（{pdf}）: {exc}", file=sys.stderr)
            code = 1
        if code != 0:
            exit_code = code
    return exit_code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
