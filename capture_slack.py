"""Approval in Slack (#capture-approval) through Socket Mode: no public URL on the Mac.

Each capture gets one message showing what the model guessed (text only, never the photos).
Approvers can change the destination, category and patient, edit fields in a modal, then approve
or reject. Only approved captures are saved or registered.
"""

from datetime import date
import json
import threading
import time

from capture_destinations import PATIENT_HANDLERS, ConfigError, folder_choice, render
from capture_handlers import decided, file_values
from capture_triage import ROTATIONS

CONFIDENCE = {"high": "高", "medium": "中", "low": "低"}
STATUS = {
    "approved": ":hourglass_flowing_sand: 承認済み・処理待ち",
    "processing": ":hourglass_flowing_sand: 承認済み・処理中",
    "done": ":white_check_mark: 完了",
    "rejected": ":wastebasket: 却下",
}
EDITABLE = {"proposed", "review"}
NEW_FOLDER = "__new__"
MAX_TEXT = 2900


def plain(text):
    return {"type": "plain_text", "text": text[:75] or " ", "emoji": True}


def option(text, value):
    return {"text": plain(text), "value": value}


def mrkdwn(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": text[:MAX_TEXT]}}


def quoted(text):
    return "\n".join("> " + line for line in text.strip().splitlines()) or "> （なし）"


def patient_label(candidate):
    extra = []
    if candidate.get("visit"):
        extra.append("当日訪問")
    movacal = candidate.get("movacal")
    if movacal:
        extra.append(f"{movacal.get('birth_date', '')} No.{movacal.get('patient_number', '')}")
    else:
        extra.append("モバカル未確認")
    return f"{candidate['name']}（{'・'.join(filter(None, extra))}）"


def selected_candidate(decision):
    candidates = decision.get("patients") or []
    chosen = decision.get("patient_choice", 0)
    if isinstance(chosen, int) and 0 <= chosen < len(candidates):
        return candidates[chosen]
    return None


def blocks(job, destinations):
    decision = decided(job)
    destination = destinations.get(decision["destination"])
    label = destination["label"] if destination else decision["destination"]
    taken = job["taken_at"][5:16].replace("-", "/").replace("T", " ")
    body = [
        mrkdwn(f"*:camera: 撮影データ* {taken}・{len(job['photos'])}枚\n*コメント*\n{quoted(job.get('comment', ''))}"),
        mrkdwn(f"*送り先* {label} ／ *区分* {decision['category']}"
               + ("（新規フォルダを作成）" if decision.get("new_folder") else "") + " ／ "
               f"*確からしさ* {CONFIDENCE.get(decision.get('confidence'), '-')}\n"
               f"*理由* {decision.get('reason') or '-'}\n*要約* {decision.get('summary') or '-'}"),
    ]
    details = []
    if decision.get("document_date"):
        details.append(f"*日付* {decision['document_date']}")
    if destination and destination["handler"] in PATIENT_HANDLERS:
        candidate = selected_candidate(decision)
        patient = decision.get("patient") or (candidate.get("movacal") if candidate else None)
        patient_name = (candidate["name"] if candidate else "") or decision.get("patient_name")
        if patient:
            details.append(f"*患者* {patient['name']}（{patient.get('birth_date', '')} No.{patient.get('patient_number', '')}）")
        elif patient_name:
            details.append(f"*患者* {patient_name}（承認時にモバカルで照合）")
        else:
            details.append("*患者* 未定（選ぶか「修正」で入力）")
    elif destination:
        if decision.get("vendor") or decision.get("amount"):
            amount = decision.get("amount")
            details.append(f"*取引先* {decision.get('vendor') or '-'} ／ *金額* "
                           + (f"{int(amount):,}円" if amount else "-"))
        try:
            details.append(f"*保存先* `{render(destination, file_values(destination, decision), '.jpg')}`")
        except (ConfigError, KeyError, ValueError):
            details.append("*保存先* 設定を確認してください")
    turns = [f"{number}枚目 {degrees}°" for number, degrees in enumerate(decision.get("rotations") or [], 1) if degrees]
    if turns:
        details.append("*向きの補正* " + "、".join(turns) + "（時計回りに回して保存）")
    if details:
        body.append(mrkdwn("\n".join(details)))

    if job["status"] in EDITABLE and destination is not None:
        if job["status"] == "review":
            body.append(mrkdwn(f":warning: *要確認* {job.get('result', '')}"))
        categories = [option(name, name) for name in destination["categories"]]
        current = option(decision["category"], decision["category"])
        if decision.get("new_folder"):
            current = option(f"{decision['category']}（新規フォルダ）", decision["category"])
            categories.append(current)
        if destination.get("new_folders"):
            categories.append(option("＋ 新規フォルダ作成…", NEW_FOLDER))
        controls = [
            {"type": "static_select", "action_id": "destination", "placeholder": plain("送り先"),
             "initial_option": option(destination["label"], destination["id"]),
             "options": [option(d["label"], d["id"]) for d in destinations.values()][:100]},
            {"type": "static_select", "action_id": "category", "placeholder": plain("区分"),
             "initial_option": current, "options": categories[-100:]},
        ]
        candidates = decision.get("patients") or []
        if destination["handler"] in PATIENT_HANDLERS and candidates:
            select = {"type": "static_select", "action_id": "patient", "placeholder": plain("患者"),
                      "options": [option(patient_label(c), str(i)) for i, c in enumerate(candidates)]}
            chosen = decision.get("patient_choice", 0)
            if isinstance(chosen, int) and 0 <= chosen < len(candidates):
                select["initial_option"] = select["options"][chosen]
            controls.append(select)
        body.append({"type": "actions", "block_id": "choices", "elements": controls})
        body.append({"type": "actions", "block_id": "decide", "elements": [
            {"type": "button", "action_id": "edit", "text": plain("修正"), "value": job["id"]},
            {"type": "button", "action_id": "approve", "style": "primary", "value": job["id"],
             "text": plain("承認" if job["status"] == "proposed" else "もう一度承認")},
            {"type": "button", "action_id": "reject", "style": "danger", "value": job["id"],
             "text": plain("却下"),
             "confirm": {"title": plain("却下しますか？"), "text": plain("写真は30日後に削除されます。"),
                         "confirm": plain("却下"), "deny": plain("戻る")}},
        ]})
    elif job["status"] in EDITABLE:
        body.append(mrkdwn(f":warning: 送り先「{decision['destination']}」が設定ファイルにありません。"))
        body.append({"type": "actions", "block_id": "decide", "elements": [
            {"type": "button", "action_id": "reject", "style": "danger", "value": job["id"],
             "text": plain("却下")}]})
    else:
        who = f"（<@{job['decided_by']}>）" if job.get("decided_by") else ""
        body.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": STATUS.get(job["status"], job["status"]) + who}]})
    body.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"受信ID `{job['id']}`"}]})
    return body, f"撮影データの確認: {label}／{decision['category']}"


class Notifier:
    def __init__(self, client, channel, store, destinations, log=print):
        self.client = client
        self.channel = channel
        self.store = store
        self.destinations = destinations
        self.log = log
        self.alerts = {}
        self.lock = threading.Lock()

    def render(self, job):
        destinations, _ = self.destinations.get()
        return blocks(job, destinations)

    def propose(self, capture_id):
        with self.lock:
            job = self.store.read(capture_id)
            if job is None or job.get("slack"):
                return
            content, text = self.render(job)
            response = self.client.chat_postMessage(channel=self.channel, blocks=content, text=text)
            self.store.update(capture_id, lambda j: j.update(
                slack={"channel": response["channel"], "ts": response["ts"]}))

    def refresh(self, capture_id):
        job = self.store.read(capture_id)
        if job is None or not job.get("slack"):
            return
        content, text = self.render(job)
        self.client.chat_update(channel=job["slack"]["channel"], ts=job["slack"]["ts"],
                                blocks=content, text=text)

    def thread(self, capture_id, text):
        job = self.store.read(capture_id)
        if job is None or not job.get("slack"):
            return
        self.client.chat_postMessage(channel=job["slack"]["channel"], thread_ts=job["slack"]["ts"],
                                     text=text)

    def alert(self, text, key=None):
        """Post once per key (or text) until clear(key), at most hourly for repeats."""
        key = key or text
        if time.monotonic() - self.alerts.get(key, -3600) < 3600:
            return
        self.alerts[key] = time.monotonic()
        try:
            self.client.chat_postMessage(channel=self.channel, text=text)
        except Exception as exc:
            self.log(f"Slack への通知に失敗しました（{type(exc).__name__}）")

    def clear(self, key):
        self.alerts.pop(key, None)

    def remind_pending(self, quiet_hours=6):
        """After (re)connecting: button presses made while the Mac was away never arrive, so list what waits.

        The same set of waiting items is not announced again within quiet_hours."""
        waiting = [job for job in self.store.all("proposed", "review") if job.get("slack")]
        for job in waiting:
            try:
                self.refresh(job["id"])
            except Exception as exc:
                self.log(f"Slack の投稿を更新できませんでした（{type(exc).__name__}）")
        if not waiting:
            return
        marker = self.store.root / "reminded.json"
        ids = sorted(job["id"] for job in waiting)
        try:
            last = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            last = {}
        if last.get("ids") == ids and time.time() - last.get("at", 0) < quiet_hours * 3600:
            return
        links = []
        for job in waiting:
            try:
                links.append(self.client.chat_getPermalink(
                    channel=job["slack"]["channel"], message_ts=job["slack"]["ts"])["permalink"])
            except Exception:
                links.append(f"受信ID `{job['id']}`")
        text = (f":arrows_counterclockwise: Mac と Slack の接続が戻りました。承認待ちが {len(waiting)} 件あります。"
                "Mac が停止・スリープしていた間に押したボタンは届いていないので、もう一度押してください。\n"
                + "\n".join(f"• {link}" for link in links))
        try:
            self.client.chat_postMessage(channel=self.channel, text=text, unfurl_links=False)
        except Exception as exc:
            self.log(f"Slack への通知に失敗しました（{type(exc).__name__}）")
            return
        marker.write_text(json.dumps({"ids": ids, "at": time.time()}), encoding="utf-8")


def modal_fields(handler, decision):
    fields = [("document_date", "日付", "date")]
    if handler == "movacal":
        fields += [("patient_name", "患者のフルネーム（モバカルで照合）", "text"),
                   ("patient_birth_date", "生年月日（YYYY-MM-DD、同姓同名のとき）", "text"),
                   ("document_type", "文書の種類", "text"),
                   ("transcript", "カルテ本文", "multiline")]
    elif handler == "movacal_box":
        fields += [("patient_name", "患者のフルネーム（モバカルで照合）", "text"),
                   ("patient_birth_date", "生年月日（YYYY-MM-DD、同姓同名のとき）", "text"),
                   ("title", "題名（書類BOXのファイル名とコメント）", "text")]
    elif handler == "accounting":
        fields += [("vendor", "取引先", "text"), ("amount", "金額（円、数字のみ）", "text"),
                   ("tax_rate", "税率", "text"), ("account_item", "勘定科目", "text"),
                   ("title", "題名（ファイル名）", "text")]
    else:
        fields += [("title", "題名（ファイル名）", "text")]
    if any(kind == "multiline" and len(decision.get(key, "")) > MAX_TEXT for key, _, kind in fields):
        fields = [field for field in fields if field[2] != "multiline"]
    return fields + [("rotations", "向きの補正（時計回りの角度を写真の順に。例 0,90）", "rotations")]


def rotations_text(rotations):
    return ",".join(str(degrees) for degrees in rotations or [])


def parse_rotations(text, count):
    """'90' / '0,90' / '0 180' → list of count angles, or None when invalid."""
    parts = [part for part in text.replace("、", ",").replace(" ", ",").split(",") if part]
    try:
        angles = [int(part.rstrip("°")) % 360 for part in parts]
    except ValueError:
        return None
    if len(angles) > count or any(angle not in ROTATIONS for angle in angles):
        return None
    return angles + [0] * (count - len(angles))


def modal_initial(decision, key, kind):
    if key == "patient_name":
        candidate = selected_candidate(decision)
        if candidate:
            return candidate["name"]
    value = decision.get(key, "") or ""
    return rotations_text(value) if kind == "rotations" else value


def edit_view(job, destinations):
    decision = decided(job)
    handler = destinations[decision["destination"]]["handler"]
    inputs = []
    for key, label, kind in modal_fields(handler, decision):
        value = modal_initial(decision, key, kind)
        if kind == "date":
            element = {"type": "datepicker", "action_id": "value"}
            if value:
                element["initial_date"] = value
        else:
            element = {"type": "plain_text_input", "action_id": "value", "multiline": kind == "multiline",
                       "initial_value": value}
        inputs.append({"type": "input", "block_id": key, "optional": True, "label": plain(label),
                       "element": element})
    return {"type": "modal", "callback_id": "edit", "private_metadata": job["id"],
            "title": plain("内容の修正"), "submit": plain("保存"), "close": plain("戻る"),
            "blocks": inputs}


def folder_view(job):
    decision = decided(job)
    element = {"type": "plain_text_input", "action_id": "value", "max_length": 40,
               "placeholder": plain("例: 〇〇関連")}
    if decision.get("new_folder"):
        element["initial_value"] = decision["new_folder"]
    return {"type": "modal", "callback_id": "new_folder", "private_metadata": job["id"],
            "title": plain("新規フォルダ作成"), "submit": plain("決定"), "close": plain("戻る"),
            "blocks": [{"type": "input", "block_id": "folder", "label": plain("フォルダ名"),
                        "hint": plain("保存先の下に作ります。承認して保存すると次回から選択肢に出ます。"),
                        "element": element}]}


def submitted_folder(view, destination):
    """(edits, errors) from the new-folder modal."""
    name = view["state"]["values"]["folder"]["value"].get("value") or ""
    choice = folder_choice(destination, name)
    if choice is None:
        return {}, {"folder": "フォルダ名を入れてください"}
    category, is_new = choice
    return {"category": category, "new_folder": category if is_new else ""}, {}


def submitted_edits(view, job):
    """(edits, errors) from a submitted edit modal."""
    decision = decided(job)
    edits, errors = {}, {}
    for key, state in view["state"]["values"].items():
        element = state["value"]
        value = element.get("selected_date") if element["type"] == "datepicker" else element.get("value")
        value = (value or "").strip()
        if key == "amount":
            value = value.replace(",", "").replace("円", "")
            if value and not value.isdigit():
                errors[key] = "数字だけで入力してください"
        if key in {"patient_birth_date", "document_date"} and value:
            try:
                date.fromisoformat(value)
            except ValueError:
                errors[key] = "YYYY-MM-DD で入力してください"
        if key == "document_date" and not value:
            errors[key] = "日付を入れてください"
        if key == "rotations":
            count = len(job.get("photos", []))
            angles = parse_rotations(value, count)
            if angles is None:
                errors[key] = f"0・90・180・270 を写真の数（{count}枚）までカンマで区切って入力してください"
            elif angles != (decision.get("rotations") or [0] * count):
                edits[key] = angles
            continue
        initial = modal_initial(decision, key, "text")
        if value != initial:
            edits[key] = value
    if "patient_name" in edits or "patient_birth_date" in edits:
        candidate = selected_candidate(decision)
        if "patient_name" not in edits and candidate:
            edits["patient_name"] = candidate["name"]
        edits.update(patient=None, patient_choice=None)
    return edits, errors


def register(app, store, destinations, directory, approvers, wake, notifier):
    def allowed(body, client):
        user = body["user"]["id"]
        if user in approvers:
            return True
        channel = (body.get("channel") or {}).get("id")
        if channel:
            client.chat_postEphemeral(channel=channel, user=user, text="この操作をする権限がありません。")
        return False

    def change(capture_id, update):
        def apply(job):
            if job["status"] not in EDITABLE:
                return False
            job.setdefault("edits", {})
            return update(job)
        if store.update(capture_id, apply):
            notifier.refresh(capture_id)

    def job_id(body):
        for block in body["message"]["blocks"]:
            if block["type"] == "context" and "受信ID" in block["elements"][0]["text"]:
                return block["elements"][0]["text"].split("`")[1]
        raise ValueError("受信 ID が見つかりません")

    @app.action("destination")
    def on_destination(ack, body, action, client):
        ack()
        if not allowed(body, client):
            return
        current, _ = destinations.get()
        target = current.get(action["selected_option"]["value"])
        if target is None:
            return
        capture_id = job_id(body)

        def update(job):
            decision = decided(job)
            previous = current.get(decision["destination"])
            was_patient = bool(previous and previous["handler"] in PATIENT_HANDLERS)
            job["edits"].update(destination=target["id"], category=next(iter(target["categories"])),
                                new_folder="")
            if target["handler"] in PATIENT_HANDLERS:
                if not was_patient:
                    job["edits"].pop("patient", None)
                    job["edits"].pop("patient_choice", None)
                if not decision.get("patients") and directory:
                    job["edits"]["patients"] = directory.candidates(
                        decision.get("patient_name", ""), decision["document_date"],
                        decision.get("patient_birth_date", ""))
            else:
                job["edits"].update(patient=None, patient_choice=None)
        change(capture_id, update)

    @app.action("category")
    def on_category(ack, body, action, client):
        ack()
        if not allowed(body, client):
            return
        value = action["selected_option"]["value"]
        capture_id = job_id(body)
        if value == NEW_FOLDER:
            job = store.read(capture_id)
            if job and job["status"] in EDITABLE:
                client.views_open(trigger_id=body["trigger_id"], view=folder_view(job))
            return

        def update(job):
            if value == decided(job).get("new_folder"):
                return False  # re-selected the pending new folder
            job["edits"].update(category=value, new_folder="")
        change(capture_id, update)

    @app.view("new_folder")
    def on_folder_submit(ack, body, view):
        job = store.read(view["private_metadata"])
        current, _ = destinations.get()
        destination = current.get(decided(job)["destination"]) if job else None
        if destination is None or not destination.get("new_folders") or body["user"]["id"] not in approvers:
            ack()
            return
        edits, errors = submitted_folder(view, destination)
        if errors:
            ack(response_action="errors", errors=errors)
            return
        ack()
        change(job["id"], lambda j: j["edits"].update(edits))

    @app.action("patient")
    def on_patient(ack, body, action, client):
        ack()
        if not allowed(body, client):
            return
        index = int(action["selected_option"]["value"])

        def update(job):
            candidates = decided(job).get("patients") or []
            if not 0 <= index < len(candidates):
                return False
            chosen = candidates[index]
            job["edits"].update(patient_choice=index, patient=chosen.get("movacal"),
                                patient_name=chosen["name"])
        change(job_id(body), update)

    @app.action("edit")
    def on_edit(ack, body, action, client):
        ack()
        if not allowed(body, client):
            return
        job = store.read(action["value"])
        current, _ = destinations.get()
        if job and job["status"] in EDITABLE and decided(job)["destination"] in current:
            client.views_open(trigger_id=body["trigger_id"], view=edit_view(job, current))

    @app.view("edit")
    def on_edit_submit(ack, body, view):
        job = store.read(view["private_metadata"])
        if job is None or body["user"]["id"] not in approvers:
            ack()
            return
        edits, errors = submitted_edits(view, job)
        if errors:
            ack(response_action="errors", errors=errors)
            return
        ack()
        change(job["id"], lambda j: j["edits"].update(edits))

    @app.action("approve")
    def on_approve(ack, body, action, client):
        ack()
        if not allowed(body, client):
            return
        user = body["user"]["id"]

        def approve(job):
            if job["status"] not in EDITABLE:
                return False
            edits = job.setdefault("edits", {})
            decision = decided(job)
            candidates = decision.get("patients") or []
            if "patient_choice" not in edits and candidates:
                # The first candidate is what the message showed as selected.
                edits.update(patient_choice=0, patient=candidates[0].get("movacal"),
                             patient_name=candidates[0]["name"])
            job.update(status="approved", decided_by=user)
            job.pop("retry_after", None)
        if store.update(action["value"], approve):
            notifier.refresh(action["value"])
            wake.set()

    @app.action("reject")
    def on_reject(ack, body, action, client):
        ack()
        if not allowed(body, client):
            return
        user = body["user"]["id"]

        def reject(job):
            if job["status"] not in EDITABLE:
                return False
            job.update(status="rejected", decided_by=user)
        if store.update(action["value"], reject):
            store.reject(action["value"])
            notifier.refresh(action["value"])
