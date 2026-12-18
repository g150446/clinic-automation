#!/usr/bin/env python3
"""モバカルで新しく登録した患者を、Open Caravan の「CSV取込」で取り込める CSV にする。

モバカルの患者一覧を ID の新しい順に読み（ehr-browser。読み取りだけ）、Open Caravan に
まだない患者番号の人を集める。登録済みの患者が続けて STOP_AFTER 人見つかったら、それより
古い ID は見ない。訪問先区分が「外来」の患者は対象にしない（--include-outpatient で含める）。

Open Caravan への登録はしない。書き出した CSV を、Open Caravan の「CSV取込」→「患者」で
プレビューし、すべての行が「追加」になっていることを確かめてから取り込む。

使い方:
  python3 movacal_new_patients.py --dry-run   # 新しい患者を表示するだけ
  python3 movacal_new_patients.py             # movacal_patients/新規患者_YYYY-MM-DD_HHMM.csv を書き出す

.env: FAX_MOVACAL_CLINIC、EHR_BROWSER_PATH（FAX_MOVACAL_URL は省略可）、CARAVAN_MCP_DIR
"""

import argparse
import csv
from datetime import datetime
import os
from pathlib import Path
import time
import unicodedata
from urllib.parse import urlencode

from caravan_client import Caravan, CaravanError
from fax_movacal import BrowserUnavailable, EhrBrowser
from fax_watcher import BASE_DIR, JST, load_env, required_env

# Open Caravan の csvHeaders.patients と同じ列・同じ順。
HEADER = ["患者番号", "氏名", "ふりがな", "住所", "施設名", "モバカルURL", "申し送り"]
STOP_AFTER = 20
LIMITS = (100, 300)
OUTPATIENT = "外来"
HOME = "居宅"
BUSY_RETRIES = 3
BUSY_WAIT = 30
OUT_DIR = BASE_DIR / "movacal_patients"


class MovacalError(RuntimeError):
    pass


def key(text):
    return "".join(unicodedata.normalize("NFKC", text or "").split())


def outpatient(value):
    return (value or "").strip().startswith(OUTPATIENT)


def scan(recent, known, profile, include_outpatient=False, stop_after=STOP_AFTER):
    """ID の新しい順の一覧から、Open Caravan にない患者のプロフィールを集める。

    登録済みが stop_after 人続いたら止める（外来は数えない）。返り値は
    (新しい患者, 飛ばした外来の人数, 止まったか)。"""
    found, skipped, streak = [], 0, 0
    for row in recent:
        if row["patient_number"] in known:
            streak += 1
            if streak >= stop_after:
                return found, skipped, True
            continue
        if not include_outpatient and outpatient(row.get("residence")):
            skipped += 1
            continue
        patient = profile(row["id"])
        if not include_outpatient and outpatient(patient.get("visit_kind")):
            skipped += 1
            continue
        streak = 0
        found.append(patient)
    return found, skipped, False


def caravan_facilities(patients):
    """Caravan の患者についている施設名（比べるときは空白と全角・半角の違いを無視する）。"""
    names = {}
    for patient in patients:
        name = (patient.get("facility") or {}).get("name") or ""
        if name:
            names.setdefault(key(name), name)
    return names


def to_row(patient, base, facilities):
    """CSV の1行と、施設を確かめる必要があるか。"""
    kind = patient.get("visit_kind") or ""
    facility = ""
    unresolved = False
    if kind != HOME and not outpatient(kind):
        facility = facilities.get(key(patient.get("facility")), "")
        unresolved = not facility
    url = base + "?" + urlencode({"pid": "patient_detail", "patient_id": patient["id"]})
    row = [patient["patient_number"], patient["name"], patient.get("kana") or "", patient.get("address") or "",
           facility, url, ""]
    return row, unresolved


def write_csv(path, rows):
    path.parent.mkdir(mode=0o700, exist_ok=True)
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
        writer.writerow(HEADER)
        writer.writerows(rows)


class Movacal:
    def __init__(self, browser, sleep=time.sleep):
        self.browser = browser
        self.sleep = sleep

    def run(self, action, **data):
        for attempt in range(BUSY_RETRIES):
            try:
                answer = self.browser.run(action, **data)
            except BrowserUnavailable:
                # FAX 監視などが同じ専用セッションを使っている間は待ってやり直す。
                if attempt + 1 == BUSY_RETRIES:
                    raise MovacalError("モバカルに接続できませんでした（ehr-browser の状態を確認してください）。")
                self.sleep(BUSY_WAIT)
                continue
            if answer["status"] == "login_required":
                raise MovacalError("モバカルにログインできていません。"
                                   "`ehr-browser mobacal login --clinic 医院名` を実行してください。")
            if answer["status"] != "ok":
                raise MovacalError(f"モバカルの画面を確認できませんでした（{answer['status']}）。")
            return answer

    def recent(self, limit):
        return self.run("recent_patients", limit=limit)["patients"]

    def profile(self, patient_id):
        return self.run("patient_profile", patient={"id": patient_id})["patient"]


def find_new_patients(movacal, known, include_outpatient=False, limits=LIMITS):
    """100人で足りなければ300人まで読み直す。返り値は (新しい患者, 外来の人数, 止まったか)。"""
    profiles = {}

    def profile(patient_id):
        if patient_id not in profiles:
            profiles[patient_id] = movacal.profile(patient_id)
        return profiles[patient_id]

    for limit in limits:
        recent = movacal.recent(limit)
        found, skipped, stopped = scan(recent, known, profile, include_outpatient)
        if stopped or len(recent) < limit:
            return found, skipped, True
    return found, skipped, False


def main():
    load_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="新しい患者を表示するだけで、CSV は書き出さない")
    parser.add_argument("--include-outpatient", action="store_true", help="訪問先区分が「外来」の患者も含める")
    args = parser.parse_args()

    clinic = required_env("FAX_MOVACAL_CLINIC")
    base = os.environ.get("FAX_MOVACAL_URL", "https://s2.movacal.net/25.6/").strip()
    try:
        with Caravan.from_env() as caravan:
            patients = caravan.list_patients()["data"]["patients"]
    except CaravanError as exc:
        raise SystemExit(f"Open Caravan の患者を取得できませんでした: {exc}")
    known = {patient.get("number") or "" for patient in patients}
    facilities = caravan_facilities(patients)

    movacal = Movacal(EhrBrowser(os.environ.get("EHR_BROWSER_PATH"), base, clinic))
    try:
        found, skipped, stopped = find_new_patients(movacal, known, args.include_outpatient)
    except MovacalError as exc:
        raise SystemExit(str(exc))

    rows, unresolved = [], []
    for patient in found:
        row, check = to_row(patient, base, facilities)
        rows.append(row)
        mark = "  ※施設を確認（Caravan に同じ名前の施設がありません）" if check else ""
        print(f"{row[0]} {row[1]}（{patient.get('visit_kind') or '区分不明'}"
              f"{'・' + patient['facility'] if patient.get('facility') else ''}）{mark}")
        if check:
            unresolved.append(row[0])
    print(f"新しい患者 {len(rows)}人（外来で対象外 {skipped}人）")
    if not stopped:
        print(f"※ {LIMITS[-1]}人まで見ても、Caravan に登録済みの患者が{STOP_AFTER}人続きませんでした。"
              "古い患者に漏れがあるかもしれません。")
    if not rows or args.dry_run:
        return 0

    path = OUT_DIR / f"新規患者_{datetime.now(JST):%Y-%m-%d_%H%M}.csv"
    write_csv(path, rows)
    print(f"\n{path} に書き出しました。")
    print("Open Caravan の「CSV取込」で「患者」を選んでこのファイルを開き、プレビューで"
          "すべての行が「追加」になっていることを確かめてから取り込んでください。")
    print("「更新」の行があれば取り込まないでください（無効にした患者と番号が同じで、申し送りなどが上書きされます）。")
    if unresolved:
        print(f"施設名を空欄にした患者が{len(unresolved)}人います。取り込んだあと、患者の編集画面で施設を選んでください"
              "（施設がまだなければ先に「連携先」に登録します）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
