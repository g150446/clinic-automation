"""What happens after a capture is approved, per destination handler.

Every handler is safe to run again: finished steps are recorded on the job before the next starts.
A handler returns a short Japanese result for the Slack thread, or raises Retry to try later.
"""

from hashlib import sha256
import shutil

from capture_destinations import render, template_values, unique
from capture_triage import MOVACAL_MAX_SIDE, rotation_for, save_rotated_jpeg, to_jpeg, to_png
from fax_movacal import (TEMPORARY_BROWSER, BrowserUnavailable, LoginRequired, resolve_patient,
                         submit_document)

LOGIN = "モバカルのログインが切れています（`ehr-browser mobacal login`）"


class Retry(RuntimeError):
    """Temporary failure (e.g. MobaCal login); the approved job is retried later."""


class NeedsReview(RuntimeError):
    """Approved, but cannot be completed safely without a person."""


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def decided(job):
    """The proposal with every change made in Slack applied."""
    return dict(job["proposal"], **job.get("edits", {}))


def file_values(destination, decision):
    category = decision["category"]
    return template_values(category, destination["categories"].get(category, category),
                           decision["document_date"], decision.get("title", ""),
                           decision.get("vendor", ""), decision.get("amount", ""))


def save_photos(store, job, destination, decision):
    """Copy each photo to its templated place once; returns the saved paths."""
    values = file_values(destination, decision)
    base = render(destination, values, ".jpg")
    photos = store.photos(job)
    saved = job.setdefault("saved", {})
    for number, photo in enumerate(photos, 1):
        if photo.name in saved:
            continue
        variant = "" if len(photos) == 1 else f"-{number:02}"
        target = base.with_name(f"{base.stem}{variant}{base.suffix}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target = unique(target)
        rotation = rotation_for(decision, number - 1)
        if rotation:
            save_rotated_jpeg(photo, target, rotation)
        else:
            shutil.copy2(photo, target)
        saved[photo.name] = str(target)
        store.record({"id": job["id"], "photo": photo.name, "destination": destination["id"],
                      "values": values, "variant": variant, "path": str(target), "rotation": rotation,
                      "sha256": digest(target)})
        store.write(job)
    return [saved[photo.name] for photo in photos]


def archive(store, job, destination, services):
    decision = decided(job)
    paths = save_photos(store, job, destination, decision)
    message = "保存しました:\n" + "\n".join(f"`{path}`" for path in paths)
    folder = decision.get("new_folder")
    if folder and destination.get("new_folders") and services.get("add_category"):
        if services["add_category"](destination["id"], folder):
            message += f"\n新しいフォルダ「{folder}」を作成し、次回から選択肢に追加しました。"
    return message


def reference(capture_id):
    return ("PHOTO-" + sha256(capture_id.encode()).hexdigest()[:24] + "-"
            + sha256(f"{capture_id}:1".encode()).hexdigest()[:16])


def chart_body(job, decision, ref):
    header = [f"スマホ撮影 {job['taken_at'][:16].replace('T', ' ')}（日本時間）",
              f"文書種別 {decision['category']}"
              + (f"（{decision['document_type']}）" if decision.get("document_type") else "")]
    if job.get("comment", "").strip():
        header.append("撮影時のコメント " + " ".join(job["comment"].split()))
    header.append(f"登録識別子 {ref}")
    return "\n".join(header) + "\n\n" + decision.get("transcript", "").strip()


def find_patient(browser, decision):
    name = decision.get("patient_name", "").strip()
    if not name:
        raise NeedsReview("患者が決まっていません。患者を選ぶか、「修正」で患者のフルネームを入れてください。")
    try:
        search = browser.run("search", name=name)
    except BrowserUnavailable:
        raise Retry("モバカルの患者検索が完了しませんでした") from None
    if search["status"] in TEMPORARY_BROWSER:
        raise Retry("モバカルのログインが切れています（`ehr-browser mobacal login`）")
    identity = {"name": name, "birth_date": decision.get("patient_birth_date", ""), "patient_number": ""}
    patient = resolve_patient(identity, search.get("candidates", [])) if search["status"] == "ok" else None
    if patient is None:
        raise NeedsReview(f"モバカルで「{name}」さんを1人に決められません。「修正」でフルネームか生年月日を入れてください。")
    return patient


def movacal(store, job, destination, services):
    browser = services["browser"]
    if browser is None:
        raise NeedsReview("モバカルへの登録が設定されていません（FAX_MOVACAL_CLINIC など）。")
    decision = decided(job)
    record = job.setdefault("movacal", {"status": "pending", "reference": reference(job["id"])})
    if record["status"] == "done":
        return record["message"]
    if "patient" not in record:
        patient = decision.get("patient") or find_patient(browser, decision)
        record["patient"] = patient
        store.write(job)

    ref = record["reference"]
    folder = store.photo_dir(job["id"]) / "movacal"
    names, files = [], []
    for number, photo in enumerate(store.photos(job), 1):
        name = f"{ref}-{number:03}.png"
        if not (folder / name).is_file():
            to_png(photo, folder / name, MOVACAL_MAX_SIDE, rotation_for(decision, number - 1))
        names.append(name)
        files.append(str((folder / name).resolve()))
    request = dict(patient=record["patient"], reference=ref, date=decision["document_date"],
                   body=chart_body(job, decision, ref), images=names, files=files,
                   attachment_dir=str(folder.resolve()))
    try:
        reason = submit_document(browser, record, lambda: store.write(job), request)
    except LoginRequired:
        store.write(job)
        raise Retry("モバカルのログインが切れています（`ehr-browser mobacal login`）") from None
    except BrowserUnavailable:
        raise Retry("モバカルの操作が完了しませんでした") from None
    if reason == "browser":
        record["status"] = "pending"  # Nothing was saved: approving again creates it.
        store.write(job)
        raise NeedsReview("モバカルの画面または入力内容を確認できませんでした。確認してからもう一度承認してください。")
    if reason == "save":
        # Stays "attempted": approving again only verifies, never creates a second chart.
        store.write(job)
        raise NeedsReview("文書カルテの保存結果を確認できません。モバカルで確認してください"
                          "（もう一度承認すると確認だけを行い、二重には登録しません）。")
    patient = record["patient"]
    record["status"] = "done"
    record["message"] = (f"モバカルに文書カルテを登録しました: {patient['name']}さん"
                         f"（{decision['document_date']}、`{ref}`）")
    store.write(job)
    return record["message"]


def box_comment(job, decision, ref):
    """The 書類BOX comment: what it is, its date, and the reference that finds it again."""
    title = " ".join((decision.get("title") or decision["category"]).split())[:60]
    return (f"{title}（書類の日付 {decision['document_date']}、"
            f"{job['taken_at'][:10]} スマホ撮影） 登録識別子 {ref}")


BOX_REVIEWS = {
    "category_unverified": "モバカルの書類BOXに区分「{category}」が見つかりません。区分を選び直してください。",
    "conflict": "書類BOXに、この撮影の登録識別子が付いた別名のファイルがあります。モバカルで確認してください。",
    "patient_unverified": "モバカルで患者を確認できませんでした。患者を確認してからもう一度承認してください。",
}


def movacal_box(store, job, destination, services):
    """Add the photos to the patient's 書類BOX. Safe to repeat: ehr-browser reads the box first
    and sends only the photos that are not there yet."""
    browser = services["browser"]
    if browser is None:
        raise NeedsReview("モバカルへの登録が設定されていません（FAX_MOVACAL_CLINIC など）。")
    decision = decided(job)
    record = job.setdefault("movacal_box", {"status": "pending", "reference": reference(job["id"])})
    if record["status"] == "done":
        return record["message"]
    if "patient" not in record:
        record["patient"] = decision.get("patient") or find_patient(browser, decision)
        store.write(job)

    ref = record["reference"]
    folder = store.photo_dir(job["id"]) / "box"
    names, files = [], []
    for number, photo in enumerate(store.photos(job), 1):
        name = f"{ref}-{number:03}.jpg"
        if not (folder / name).is_file():
            to_jpeg(photo, folder / name, rotation=rotation_for(decision, number - 1))
        names.append(name)
        files.append(str((folder / name).resolve()))
    request = dict(patient=record["patient"], reference=ref, date=decision["document_date"],
                   category=decision["category"], title=decision.get("title", ""),
                   comment=box_comment(job, decision, ref), images=names, files=files,
                   attachment_dir=str(folder.resolve()))
    try:
        result = browser.run("box_upload", **request)["status"]
    except BrowserUnavailable:
        raise Retry("モバカルの操作が完了しませんでした") from None
    if result in TEMPORARY_BROWSER:
        raise Retry(LOGIN)
    if result != "verified":
        if result == "patient_unverified":
            record.pop("patient", None)  # approving again uses the patient chosen then
        store.write(job)
        raise NeedsReview(BOX_REVIEWS.get(result, "書類BOXへの登録を確認できませんでした。もう一度承認すると、"
                                          "まだ入っていない写真だけを追加します。").format(category=decision["category"]))
    patient = record["patient"]
    record["status"] = "done"
    record["message"] = (f"モバカルの書類BOX（{decision['category']}）に{len(names)}枚登録しました: "
                         f"{patient['name']}さん（{decision['document_date']}、`{ref}`）")
    store.write(job)
    return record["message"]


def handler_for(destination):
    from accounting.inbox import accounting
    return {"archive": archive, "movacal": movacal, "movacal_box": movacal_box,
            "accounting": accounting}[destination["handler"]]
