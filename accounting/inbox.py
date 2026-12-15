"""Accounting captures: save into the 会計関連 folders and leave a freee transaction draft beside them.

Nothing is sent to freee here; the draft (.json) is for a later, separately approved registration.
"""

import json
from pathlib import Path

from capture_handlers import decided, save_photos
from fetch_lolipop_mail import save_file


def freee_draft(job, decision, paths):
    amount = decision.get("amount", "")
    return {
        "kind": "freee_deal_draft",
        "capture_id": job["id"],
        "status": decision["category"],
        "issue_date": decision["document_date"],
        "partner_name": decision.get("vendor", ""),
        "amount": int(amount) if amount.isdigit() else None,
        "tax_rate": decision.get("tax_rate", ""),
        "account_item": decision.get("account_item", ""),
        "description": decision.get("title", ""),
        "comment": job.get("comment", ""),
        "summary": decision.get("summary", ""),
        "transcript": decision.get("transcript", ""),
        "files": paths,
        "freee": None,
    }


def accounting(store, job, destination, services):
    decision = decided(job)
    paths = save_photos(store, job, destination, decision)
    draft = Path(paths[0]).with_suffix(".json")
    if "draft" not in job:
        save_file(draft, json.dumps(freee_draft(job, decision, paths), ensure_ascii=False,
                                    indent=1).encode("utf-8"))
        job["draft"] = str(draft)
        store.write(job)
    amount = decision.get("amount")
    detail = "、".join(filter(None, [decision.get("vendor"), f"{int(amount):,}円" if amount else ""]))
    return ("会計に保存しました" + (f"（{detail}）" if detail else "") + ":\n"
            + "\n".join(f"`{path}`" for path in paths) + f"\nfreee の下書き: `{job['draft']}`")
