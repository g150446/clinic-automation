#!/usr/bin/env python3
"""今日の訪問患者1人の当日の処方せんを、前回の処方せんと同じ薬局へモバカルから FAX する。

1. caravan から今日の予定（担当が CARAVAN_STAFF_ID の、患者のいる予定）を取り、
   --patient（患者番号か氏名）に当たる1人を選ぶ。今日の予定にいなければ何もしない。
2. モバカルで患者を探し（visit_karte_check と同じ照合）、医事文書タブの処方せんから
   当日の分（1件だけ、まだ FAX していないもの）と、前回 FAX した処方せんの送信先（FAX送信履歴の最新行）を調べる。
3. 当日の処方せんの「FAX」を開き、送信先一覧から同じ名前の【薬局】を選んで、送信前の画面で止める。

既定はここまで（送らない。専用ブラウザに送信前の画面が残る）。--send を付けたときは続けて送信し、
FAX送信履歴にその薬局の行が増えたことを確かめる。送信の直前に、画面が準備したときと同じ
（同じ文書・送信先・FAX 番号）かを確かめ、変わっていれば送らない。

使い方:
  python3 prescription_fax.py --patient 123456          # 送信前の画面で止める（送らない）
  python3 prescription_fax.py --patient 123456 --send   # 送信まで行う
  python3 prescription_fax.py --patient 123456 --resend --send   # FAX 済みの処方せんをもう一度送る

--resend を付けると、当日の処方せんがすでに FAX 済みでも止まらず、それまでの送信履歴を表示して
同じように送信前の画面まで進める（送信先の決め方は同じ）。送信の直前に履歴が準備時から増えていないことを確かめ、
送信後はその薬局への当日の行が1行増えたことを確かめる。
"""

import argparse
from datetime import datetime
import sys
import time

from caravan_client import CaravanError
from fax_documents import name_key
from fax_movacal import BrowserUnavailable, SessionBusy, find_caravan_patient
from fax_watcher import BASE_DIR, JST, load_env, required_env
from visit_karte_check import BUSY_RETRIES, BUSY_WAIT, LOGIN_EXPIRED, fetch_appointments, movacal_browser, todays_visits

PROBLEMS = {
    "absent": "当日の処方せんがありません",
    "multiple": "当日の処方せんが2件以上あります。手で送ってください",
    "already_sent": "当日の処方せんはすでに FAX されています（もう一度送るときは --resend を付けてください）",
    "no_previous": "前回 FAX した処方せん（直近10件）が見つからず、送信先を決められません",
    "pharmacy_unverified": "前回の送信先「{pharmacy}」が送信先一覧に【薬局】として1件だけ見つかりません",
    "dialog_unverified": "FAX 送信画面を確認できませんでした",
    "patient_unverified": "モバカルの患者を確認できませんでした",
    "documents_unverified": "医事文書を読めませんでした",
    "login_required": LOGIN_EXPIRED,
    "browser_error": "モバカルの操作が途中で失敗しました（ehr-browser.log に止まった段階が残ります）",
    "session_busy": "モバカルの専用セッションが使用中でした（FAX 監視など）。少し待ってもう一度実行してください",
}
SEND_RESULTS = {
    "sent": "送信しました（FAX送信履歴に記録されました）",
    "state_changed": "画面か FAX送信履歴が準備したときと変わっていたため送っていません。もう一度実行してください",
    "already_sent": "当日の処方せんはすでに FAX されています（送っていません）",
    "send_declined": "確認ダイアログを受け入れなかったため送っていません（ehr-browser.log を確認してください）",
    "send_unverified": "送信したか確認できません。二重に送らないよう、モバカルの FAX送信履歴を確認してください",
    "login_required": LOGIN_EXPIRED,
}


def select_visit(visits, key):
    """key（caravan の患者番号か氏名）に当たる今日の予定を1人分返す。0人なら None、複数なら ValueError。"""
    key = key.strip()
    found = {}
    for visit in visits:
        if (visit.number and visit.number == key) or name_key(visit.name) == name_key(key):
            found.setdefault((visit.number, visit.name), visit)
    if len(found) > 1:
        raise ValueError(f"{key} に当たる患者が今日の予定に複数います。患者番号で指定してください")
    return next(iter(found.values()), None)


def find_patient(browser, visit):
    """(モバカルの患者, None) か (None, 理由)。"""
    status, patient = find_caravan_patient(browser, visit.name, visit.number)
    if status == "login_required":
        return None, LOGIN_EXPIRED
    if status != "ok":
        return None, "モバカルで患者を検索できませんでした"
    if patient is None and visit.number:
        return None, f"モバカルに患者番号 {visit.number} の患者が見つかりません"
    if patient is None:
        return None, "caravan に患者番号がなく、氏名でもモバカルの患者を1人に絞れません"
    return patient, None


def prepare(browser, patient, day, resend=False, sleep=time.sleep):
    """送信前の画面まで進める。FAX 監視が同じセッションを使っている間は待ってやり直す。"""
    for attempt in range(BUSY_RETRIES):
        try:
            return browser.run("prescription_fax_prepare", patient=patient, date=day.isoformat(), resend=resend)
        except SessionBusy:
            if attempt + 1 < BUSY_RETRIES:
                sleep(BUSY_WAIT)
        except BrowserUnavailable:
            # Other failures are not retried: the log (ehr-browser.log) shows the stage reached.
            return {"status": "browser_error"}
    return {"status": "session_busy"}


def problem_text(result):
    status = result.get("status")
    text = PROBLEMS.get(status)
    return text.format(pharmacy=result.get("pharmacy", "")) if text else f"準備できませんでした（{status}）"


def send(browser, patient, day, ready, resend=False):
    """送信する（再試行しない）。結果の文と、成功したかを返す。
    再送では、準備したときの FAX送信履歴の件数を渡し、件数が変わっていたら送らない。"""
    extra = {"resend": True, "sent_count": len(ready.get("sent_before") or [])} if resend else {}
    try:
        result = browser.run("prescription_fax_send", patient=patient, date=day.isoformat(),
                             document=ready["document"], pharmacy=ready["pharmacy"],
                             fax_number=ready["fax_number"], **extra)
    except BrowserUnavailable:
        return SEND_RESULTS["send_unverified"], False
    status = result.get("status")
    return SEND_RESULTS.get(status, f"送信できませんでした（{status}）"), status == "sent"


def main(argv=None):
    load_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--patient", required=True, metavar="患者番号または氏名", help="今日の訪問予定の患者1人")
    parser.add_argument("--send", action="store_true", help="送信前の画面まで進めたあと、そのまま送信する")
    parser.add_argument("--resend", action="store_true",
                        help="当日の処方せんをすでに FAX していても、もう一度送る（--send と一緒に使うと送信する）")
    args = parser.parse_args(argv)

    staff_id = required_env("CARAVAN_STAFF_ID")
    day = datetime.now(JST).date()
    try:
        appointments, numbers = fetch_appointments(day)
    except CaravanError as exc:
        raise SystemExit(f"caravan から予定を取得できませんでした: {exc}")
    try:
        visit = select_visit(todays_visits(appointments, staff_id, day, numbers), args.patient)
    except ValueError as exc:
        print(exc)
        return 1
    if visit is None:
        print(f"今日（{day}）の担当の訪問予定に {args.patient} はいません")
        return 1
    print(f"対象: {visit.label()}")

    browser = movacal_browser()
    try:
        patient, problem = find_patient(browser, visit)
    except BrowserUnavailable:
        patient, problem = None, "モバカルに接続できませんでした（ehr-browser の状態を確認してください）"
    if problem:
        print(problem)
        return 1
    ready = prepare(browser, patient, day, resend=args.resend)
    if ready.get("status") != "ready":
        print(problem_text(ready))
        return 1
    print(f"送信先: {ready['pharmacy']}（FAX {ready['fax_number']}。前回 {ready.get('previous_date', '?')} の送信先）")
    sent_before = ready.get("sent_before") or []
    if sent_before:
        print("この処方せんはすでに FAX しています（再送になります）:")
        for line in sent_before:
            print(f"    {line.get('at', '?')} {line.get('to', '')}")
        if any(line.get("to") != ready["pharmacy"] for line in sent_before):
            print("    注意: 今回の送信先と違う宛先への送信があります")
    if not args.send:
        print("モバカルの専用ブラウザに、送信前の FAX 画面を出しています。")
        print("送っていません（送るときは --send を付けて実行してください）")
        return 0

    message, ok = send(browser, patient, day, ready, resend=args.resend)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
