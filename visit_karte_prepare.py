#!/usr/bin/env python3
"""今日の定期訪問の患者ごとに、モバカルに本日の定期訪問カルテを用意する。

1. caravan から今日の予定を取り、担当（staffIds の先頭）が CARAVAN_STAFF_ID で、患者のいる、
   マークが「往」（往診）でない予定を定期訪問とする。
2. 同じ caravan の呼び出しで翌月末までの予定を取り、患者ごとに翌月の予定日を調べる。
   翌月の最初の予定日を次回予定日にする。ただし今月中（明日以降）にも予定があれば、
   翌月の日付は次回ではないので次回予定日は空けて「要確認」にする。
3. モバカルで患者を caravan の患者番号（モバカルの患者番号と同じ）で探し（患者番号のない人だけ
   氏名の完全一致が1人のときに使う）、前回のカルテ（今日より前の
   定期訪問・往診・初診のうち最新）の所見から、注意事項（★、【予定・事務】【医学的な注意事項】）と
   プロブレムリスト（【プロブレム別のこれまでの経過】）を抜き出す。
4. 本日の定期訪問カルテを新規作成し、次回予定日の欄と所見（注意事項＋プロブレムリスト）を入れ、
   診療開始・終了時刻に caravan の予定の開始・終了時刻を入れ、
   前回から自動で入る処方（院外・院内）と行為（算定）をすべて削除してから「中断」（仮登録）で保存する
   （「準備」や「編集完了」にはしない。診察後に医師が書き足して完了にする）。
   本日の定期訪問カルテ（中断・準備・完了を問わない）がすでにある患者は作らない。

既定は確認だけ（--apply を付けたときだけモバカルに書き込む）。caravan の予定は読むだけで変えない。

使い方:
  python3 visit_karte_prepare.py --caravan-only   # caravan だけ見て、対象者と次回予定日を表示
  python3 visit_karte_prepare.py                  # モバカルも読んで、作るカルテの中身を表示（書き込まない）
  python3 visit_karte_prepare.py --apply          # カルテを作成し「中断」で保存する
  python3 visit_karte_prepare.py --patient 123456 --apply   # 今日の対象者のうちこの患者だけ（患者番号か氏名。複数回指定可）
"""

import argparse
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import sys

from caravan_client import Caravan, CaravanError
from fax_documents import name_key
from fax_movacal import BrowserUnavailable, find_caravan_patient
from fax_watcher import BASE_DIR, JST, load_env, required_env
from visit_karte_check import LOGIN_EXPIRED, movacal_browser

HOUSE_CALL = "往"
CAUTIONS_START = ("【予定・事務】", "【医学的な注意事項】", "★")
PROBLEMS_START = "【プロブレム別のこれまでの経過】"
PROBLEMS_END = ("【本日の診察", "【本日の採血")


@dataclass
class Target:
    patient_id: str
    name: str
    start: str
    mark: str
    number: str = ""
    end: str = ""
    next_month: list = field(default_factory=list)
    this_month: list = field(default_factory=list)
    next_date: str | None = None
    next_time: str = ""
    notes: list = field(default_factory=list)

    def label(self):
        mark = f"【{self.mark}】" if self.mark else ""
        return f"{self.start} {self.name}さん{mark}"


def month_start(day, months_ahead):
    month = day.month - 1 + months_ahead
    return date(day.year + month // 12, month % 12 + 1, 1)


def regular_visits(appointments, staff_id, day, numbers=None):
    """今日の、担当が staff_id で患者のいる、往診でない予定を開始時刻順に返す（同じ患者は1件）。"""
    targets = {}
    for item in sorted(appointments, key=lambda item: item.get("startTime", "")):
        if (item.get("date") != day.isoformat() or not item.get("patientId") or not item.get("patientName")
                or item.get("mark") == HOUSE_CALL or (item.get("staffIds") or [None])[0] != staff_id):
            continue
        targets.setdefault(item["patientId"], Target(item["patientId"], item["patientName"],
                                                     item.get("startTime", ""), item.get("mark") or "",
                                                     (numbers or {}).get(item["patientId"], ""),
                                                     item.get("endTime") or ""))
    return list(targets.values())


def select_targets(targets, keys):
    """keys（caravan の患者番号か氏名）に当たる対象者と、どれにも当たらなかった key を返す。"""
    def matches(target, key):
        key = key.strip()
        return (target.number and target.number == key) or name_key(target.name) == name_key(key)

    selected = [target for target in targets if any(matches(target, key) for key in keys)]
    missing = [key for key in keys if not any(matches(target, key) for target in targets)]
    return selected, missing


def assign_next_dates(targets, appointments, day):
    """翌月の予定日を入れ、次回予定日を決める。決められなければ notes に理由を書く。"""
    first_next, after_next = month_start(day, 1), month_start(day, 2)
    for target in targets:
        dates = sorted({item["date"] for item in appointments if item.get("patientId") == target.patient_id})
        target.this_month = [d for d in dates if day.isoformat() < d < first_next.isoformat()]
        target.next_month = [d for d in dates if first_next.isoformat() <= d < after_next.isoformat()]
        if target.this_month:
            target.notes.append(f"今月中にも予定があります（{'、'.join(map(short, target.this_month))}）。"
                                "次回予定日は空けておきます")
        elif target.next_month:
            target.next_date = target.next_month[0]
            target.next_time = next_start(appointments, target.patient_id, target.next_date)
        else:
            target.notes.append(f"{first_next:%-m}月の予定がありません。次回予定日は空けておきます")


def next_start(appointments, patient_id, day):
    """その日の予定のいちばん早い開始時刻（HH:MM）。時刻のない予定だけなら空。"""
    times = sorted(item.get("startTime") or "" for item in appointments
                   if item.get("patientId") == patient_id and item.get("date") == day)
    times = [value[:5] for value in times if re.fullmatch(r"\d{2}:\d{2}(:\d{2})?", value)]
    return times[0] if times else ""


def hhmm(value):
    """caravan の時刻（HH:MM または HH:MM:SS）を HH:MM に。形が違えば空。"""
    return value[:5] if re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d(:[0-5]\d)?", value or "") else ""


def visit_times(target):
    """カルテの診療開始・終了時刻（HH:MM の組）。caravan の予定から決められなければ両方空。"""
    start, end = hhmm(target.start), hhmm(target.end)
    return (start, end) if start and end and start <= end else ("", "")


def when(target):
    if not target.next_date:
        return "（空欄）"
    return f"{short(target.next_date)} {target.next_time}".rstrip()


def short(iso):
    value = date.fromisoformat(iso)
    return f"{value.month}/{value.day}({'月火水木金土日'[value.weekday()]})"


def fetch_appointments(day):
    """今日から翌月末までの予定（最大62日以内に収まる）と、患者IDから患者番号への対応。"""
    with Caravan.from_env() as caravan:
        data = caravan.list_appointments(day.isoformat(), month_start(day, 2).isoformat())
        numbers = caravan.patient_numbers()
    return data["data"]["appointments"], numbers


def section(lines, start, end):
    """start に当たる最初の行から、end に当たる行の手前まで（前後の空行は除く）。"""
    begin = next((i for i, line in enumerate(lines) if line.strip().startswith(start)), None)
    if begin is None:
        return ""
    stop = next((i for i in range(begin + 1, len(lines)) if lines[i].strip().startswith(end)), len(lines))
    return "\n".join(lines[begin:stop]).strip("\n")


def split_findings(text):
    """前回カルテの所見から（注意事項, プロブレムリスト）を返す。見つからなければ空文字。"""
    lines = text.replace("\r\n", "\n").split("\n")
    cautions = section(lines, CAUTIONS_START, (PROBLEMS_START, *PROBLEMS_END))
    problems = section(lines, PROBLEMS_START, PROBLEMS_END)
    return cautions, problems


def build_body(cautions, problems):
    return "\n\n".join(part for part in (cautions, problems) if part)


def prepare_one(browser, target, day, apply):
    """1人分。結果を表す1行（と、確認時は作る所見）を返す。"""
    status, patient = find_caravan_patient(browser, target.name, target.number)
    if status == "login_required":
        return LOGIN_EXPIRED, None
    if status != "ok":
        return "モバカルで患者を検索できませんでした", None
    if patient is None and target.number:
        return f"モバカルに患者番号 {target.number} の患者が見つかりません（作成しません）", None
    if patient is None:
        return ("caravan に患者番号がなく、氏名でもモバカルの患者を1人に絞れません"
                "（同姓同名、または caravan と氏名が違う）"), None

    source = browser.run("regular_source", patient=patient, date=day.isoformat())
    if source["status"] == "login_required":
        return LOGIN_EXPIRED, None
    if source["status"] != "ok":
        return f"前回のカルテを読めませんでした（{source['status']}）", None
    if source.get("today_regular"):
        return "本日の定期訪問カルテはすでにあります（作成しません）", None
    previous = source.get("previous")
    if not previous:
        return "前回のカルテ（定期訪問・往診・初診）が見つかりません（作成しません）", None

    cautions, problems = split_findings(previous.get("findings", ""))
    missing = [label for label, text in (("注意事項", cautions), ("プロブレムリスト", problems)) if not text]
    summary = f"前回 {previous.get('date', '?')} {previous.get('kind', '')}"
    if not target.number:
        summary = "（caravan に患者番号がないため氏名で照合）" + summary
    elif name_key(patient["name"]) != name_key(target.name):
        summary = "（モバカルと氏名の表記が違います。患者番号で照合）" + summary
    if missing:
        summary += f"（前回の所見に{'・'.join(missing)}がありません）"
    start, end = visit_times(target)
    summary += f"（診療時刻 {start}〜{end}）" if start else "（caravan の予定から診療時刻を決められないため、時刻はモバカルの既定のまま）"
    body = build_body(cautions, problems)
    if not apply:
        return summary + "：作成予定", body

    result = browser.run("regular_create", patient=patient, date=day.isoformat(),
                         next_date=target.next_date or "", next_time=target.next_time if target.next_date else "",
                         body=body, start_time=start, end_time=end,
                         save_as="held")["status"]
    if result == "verified":
        return summary + "：作成し「中断」で保存しました", None
    if result == "exists":
        return "本日の定期訪問カルテはすでにあります（作成しません）", None
    if result == "login_required":
        return LOGIN_EXPIRED, None
    if result == "save_unverified":
        return "保存したか確認できません。二重に作らないよう、モバカルで確認してください", None
    return f"作成できませんでした（{result}）", None


def main():
    load_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--caravan-only", action="store_true", help="caravan だけ見て対象者と次回予定日を表示する")
    mode.add_argument("--apply", action="store_true", help="モバカルにカルテを作成し「中断」で保存する")
    parser.add_argument("--patient", action="append", metavar="患者番号または氏名",
                        help="今日の定期訪問の対象者のうち、この患者だけを扱う（複数回指定可）")
    parser.add_argument("--date", type=date.fromisoformat, help="対象日 YYYY-MM-DD（既定は今日。確認用）")
    args = parser.parse_args()
    if args.apply and args.date:
        parser.error("--apply は今日の分にだけ使えます")

    staff_id = required_env("CARAVAN_STAFF_ID")
    day = args.date or datetime.now(JST).date()
    try:
        appointments, numbers = fetch_appointments(day)
    except CaravanError as exc:
        raise SystemExit(f"caravan から予定を取得できませんでした: {exc}")
    targets = regular_visits(appointments, staff_id, day, numbers)
    if args.patient:
        targets, missing = select_targets(targets, args.patient)
        if missing:
            for key in missing:
                print(f"{day} の定期訪問の対象者に {key} はいません（担当・往診の予定は対象外です）")
            return 1
    if not targets:
        print(f"{day} の定期訪問はありません。")
        return 0
    assign_next_dates(targets, appointments, day)

    print(f"{day} の定期訪問 {len(targets)}人")
    for target in targets:
        upcoming = "、".join(map(short, target.next_month)) or "なし"
        print(f"- {target.label()}  翌月の予定: {upcoming}  次回予定日: "
              f"{when(target)}")
        for note in target.notes:
            print(f"    要確認: {note}")
    if args.caravan_only:
        return 0

    browser = movacal_browser()
    failed = False
    print()
    for target in targets:
        try:
            message, body = prepare_one(browser, target, day, args.apply)
        except BrowserUnavailable:
            message, body = "モバカルに接続できませんでした（ehr-browser の状態を確認してください）", None
        failed |= not message.endswith(("作成予定", "「中断」で保存しました", "すでにあります（作成しません）"))
        print(f"{target.label()}: {message}")
        if body is not None:
            print("    --- 所見に入れる内容 ---")
            print("\n".join("    " + line for line in body.split("\n")) if body else "    （空）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
