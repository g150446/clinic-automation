#!/usr/bin/env python3
"""その日の自分の訪問予定ごとに、開始時刻の30分後にモバカルのカルテを確認する。

朝に一度起動すると、caravan から当日の予定（担当が CARAVAN_STAFF_ID の、患者のいる予定）を取り、
各予定の開始30分後に、その患者の次の点を確かめる。
- 当日のカルテがあるか、行為欄（算定）が1件以上あるか
- 医事文書タブの当日の処方せんが FAX されたか（FAX送信履歴があるか、ステータスが「FAX済」）。
  当日のカルテに院外処方があるのに当日の処方せんがない場合も知らせる
問題があったときだけ Slack に投稿する。最後の確認が終わったら終了する。

モバカルは読むだけで、カルテや文書の作成・編集・保存・FAX送信はしない（ehr-browser の visit 操作）。
予定は起動時に一度だけ取得する（失敗したら1分おきに5回まで試し、だめなら Slack に知らせる）。起動後に変わった予定は反映されないので、そのときは起動し直す。
"""

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta
import os
import re
import sys
import time

from caravan_client import Caravan, CaravanError
from fax_movacal import BrowserUnavailable, EhrBrowser, find_caravan_patient
from fax_watcher import BASE_DIR, JST, load_env, log, required_env, slack_post

CHECK_DELAY = timedelta(minutes=30)
BUSY_RETRIES = 3
BUSY_WAIT = 120
FETCH_ATTEMPTS = 5
FETCH_WAIT = 60


@dataclass(frozen=True)
class Visit:
    name: str
    start: datetime
    end_time: str
    facility: str
    number: str = ""

    @property
    def check_at(self):
        return self.start + CHECK_DELAY

    def label(self):
        where = f"・{self.facility}" if self.facility else ""
        return f"{self.start:%H:%M}–{self.end_time} {self.name}さん{where}"


def todays_visits(appointments, staff_id, day, numbers=None):
    """担当（staffIds の先頭）が staff_id の、患者のいる当日の予定を確認時刻順に返す。"""
    visits = []
    for item in appointments:
        if (item.get("date") != day.isoformat() or not item.get("patientId")
                or not item.get("patientName") or (item.get("staffIds") or [None])[0] != staff_id):
            continue
        hour, minute = map(int, item["startTime"].split(":")[:2])
        start = datetime(day.year, day.month, day.day, hour, minute, tzinfo=JST)
        visits.append(Visit(item["patientName"], start, item.get("endTime", ""),
                            item.get("facilityName") or "", (numbers or {}).get(item["patientId"], "")))
    return sorted(visits, key=lambda visit: visit.check_at)


LOGIN_EXPIRED = "モバカルのログインが切れています（`ehr-browser mobacal login` で再ログインしてください）"


def check_visit(browser, visit):
    """問題がなければ None、あれば Slack に書く理由（複数なら改行区切り）を返す。"""
    status, patient = find_caravan_patient(browser, visit.name, visit.number)
    if status == "login_required":
        return LOGIN_EXPIRED
    if status != "ok":
        return "モバカルで患者を検索できませんでした"
    if patient is None and visit.number:
        return f"モバカルに患者番号 {visit.number} の患者が見つかりません"
    if patient is None:
        return ("caravan に患者番号がなく、氏名でもモバカルの患者を1人に絞れません"
                "（同姓同名、または caravan と氏名が違う）")
    result = browser.run("visit", patient=patient, date=visit.start.date().isoformat())
    status = result["status"]
    if status == "login_required":
        return LOGIN_EXPIRED
    problems = []
    charts = result.get("charts", []) if status == "ok" else []
    if status == "absent":
        problems.append("当日のカルテがありません")
    elif status != "ok":
        problems.append(f"カルテを確認できませんでした（{status}）")
    elif not any(chart.get("billing", 0) > 0 for chart in charts):
        kinds = "・".join(dict.fromkeys(chart.get("kind") or "種別不明" for chart in charts))
        problems.append(f"行為欄（算定）が入っていません（{kinds}）")
    problems += prescription_problems(result.get("prescriptions") or {}, charts)
    return "\n".join(problems) or None


def prescription_problems(prescriptions, charts):
    status = prescriptions.get("status")
    if status == "login_required":
        return [LOGIN_EXPIRED]
    if status != "ok":
        return [f"処方せんを確認できませんでした（{status or '結果なし'}）"]
    documents = prescriptions.get("documents", [])
    unsent = [document for document in documents
              if not document.get("faxed") and document.get("state") != "FAX済"]
    if unsent:
        count = f"{len(unsent)}件" if len(documents) == 1 else f"{len(documents)}件中{len(unsent)}件"
        return [f"当日の処方せんが FAX されていません（{count}）"]
    if not documents and any(chart.get("outside", 0) > 0 for chart in charts):
        return ["院外処方がありますが、当日の処方せんがありません"]
    return []


def check_with_retry(browser, visit, sleep=time.sleep):
    # FAX 監視が同じモバカルのセッションを使っている間は session_busy になるので待ってやり直す。
    for attempt in range(BUSY_RETRIES):
        try:
            return check_visit(browser, visit)
        except BrowserUnavailable:
            if attempt + 1 < BUSY_RETRIES:
                sleep(BUSY_WAIT)
    return "モバカルに接続できず確認できませんでした（ehr-browser の状態を確認してください）"


def fetch_appointments(day):
    """当日の予定と、患者IDから患者番号（モバカルの患者番号と同じ）への対応。"""
    with Caravan.from_env() as caravan:
        data = caravan.list_appointments(day.isoformat(), (day + timedelta(days=1)).isoformat())
        numbers = caravan.patient_numbers()
    return data["data"]["appointments"], numbers


def fetch_with_retry(fetch, sleep=time.sleep):
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            return fetch()
        except CaravanError as exc:
            log(f"caravan から予定を取得できませんでした（{attempt}/{FETCH_ATTEMPTS}）: {exc}")
            if attempt == FETCH_ATTEMPTS:
                raise
            sleep(FETCH_WAIT)


def session_problem(browser):
    """起動時にモバカルを使えるか確かめ、使えなければ Slack に書く理由を返す。"""
    try:
        status = browser.run("check")["status"]
    except BrowserUnavailable:
        status = "backend_unavailable"
    if status == "ok":
        return None
    if status == "login_required":
        return LOGIN_EXPIRED
    return f"モバカルに接続できません（{status}）。ehr-browser の状態を確認してください"


def try_notify(notify, text):
    try:
        notify(text)
    except ValueError as exc:
        log(f"Slack 投稿に失敗しました: {exc}")


def run(visits, check, notify, now=lambda: datetime.now(JST), sleep=time.sleep):
    for visit in visits:
        while (wait := (visit.check_at - now()).total_seconds()) > 0:
            sleep(min(wait, 300))
        problem = check(visit)
        if problem is None:
            log(f"問題なし: {visit.label()}")
            continue
        log(f"要確認: {visit.label()}: {problem}")
        try_notify(notify, f"*訪問カルテ確認* {visit.label()}\n{problem}")


def movacal_browser():
    clinic = required_env("FAX_MOVACAL_CLINIC")
    base = os.environ.get("FAX_MOVACAL_URL", "https://s2.movacal.net/25.6/").strip()
    if not re.fullmatch(r"https://s2\.movacal\.net/25\.\d+/", base):
        raise SystemExit("FAX_MOVACAL_URL を確認してください。")
    return EhrBrowser(os.environ.get("EHR_BROWSER_PATH"), base, clinic)


def main():
    load_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="今日の確認予定を表示して終了する")
    parser.add_argument("--now", action="store_true", help="待たずにすぐ全員を確認する（動作確認用）")
    args = parser.parse_args()

    staff_id = required_env("CARAVAN_STAFF_ID")
    today = datetime.now(JST).date()
    if args.dry_run:
        try:
            appointments, numbers = fetch_appointments(today)
        except CaravanError as exc:
            raise SystemExit(f"caravan から予定を取得できませんでした: {exc}")
    else:
        token, channel = required_env("SLACK_BOT_TOKEN"), required_env("SLACK_CHANNEL_ID")
        channel = os.environ.get("VISIT_CHECK_SLACK_CHANNEL_ID", "").strip() or channel
        browser = movacal_browser()

        def notify(text):
            slack_post(token, channel, text)

        try:
            appointments, numbers = fetch_with_retry(lambda: fetch_appointments(today))
        except CaravanError:
            try_notify(notify, "*訪問カルテ確認* caravan から今日の予定を取得できなかったため、"
                               "今日の確認は行いません。`python3 visit_karte_check.py` で起動し直してください")
            return 1
    visits = todays_visits(appointments, staff_id, today, numbers)
    if not visits:
        log("今日の担当の訪問予定はありません。")
        return 0
    for visit in visits:
        log(f"確認予定 {visit.check_at:%H:%M}: {visit.label()}")
    if args.dry_run:
        return 0

    problem = session_problem(browser)
    if problem:
        # 最初の確認までに再ログインすれば間に合うので、知らせて続ける。
        log(f"モバカル: {problem}")
        try_notify(notify, f"*訪問カルテ確認* {problem}")
    now = (lambda: datetime.max.replace(tzinfo=JST)) if args.now else (lambda: datetime.now(JST))
    run(visits, lambda visit: check_with_retry(browser, visit),
        notify, now=now)
    log("今日の確認はすべて終わりました。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
