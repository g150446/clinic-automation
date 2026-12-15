"""Durable state for phone captures: photos in capture/inbox/<id>/, one job file per capture.

Job status moves received → proposed → approved → done, or to rejected / review.
"""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time

from fetch_lolipop_mail import save_file

JST = timezone(timedelta(hours=9))
ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
REJECTED_DAYS = 30


def now():
    return datetime.now(JST)


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.inbox = self.root / "inbox"
        self.jobs = self.root / "jobs"
        self.rejected = self.root / "rejected"
        self.ledger = self.root / "ledger.jsonl"
        self.lock = threading.RLock()
        for directory in (self.inbox, self.jobs, self.rejected):
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)

    def job_path(self, capture_id):
        if not ID.fullmatch(capture_id):
            raise ValueError("受信 ID の形式が正しくありません。")
        return self.jobs / f"{capture_id}.json"

    def photo_dir(self, capture_id):
        self.job_path(capture_id)
        return self.inbox / capture_id

    def photos(self, job):
        directory = self.photo_dir(job["id"])
        return [directory / name for name in job["photos"]]

    def read(self, capture_id):
        path = self.job_path(capture_id)
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None

    def write(self, job):
        job["updated"] = now().isoformat()
        save_file(self.job_path(job["id"]), json.dumps(job, ensure_ascii=False, indent=1).encode("utf-8"))

    def update(self, capture_id, change):
        """Apply change(job) under the lock; it returns False to leave the job unchanged."""
        with self.lock:
            job = self.read(capture_id)
            if job is None or change(job) is False:
                return None
            self.write(job)
            return job

    def all(self, *statuses):
        jobs = []
        for path in sorted(self.jobs.glob("*.json")):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not statuses or job.get("status") in statuses:
                jobs.append(job)
        return jobs

    def record(self, entry):
        line = json.dumps(dict(entry, at=now().isoformat()), ensure_ascii=False) + "\n"
        with self.lock:
            with self.ledger.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())

    def entries(self):
        try:
            lines = self.ledger.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        return [json.loads(line) for line in lines if line.strip()]

    def reject(self, capture_id):
        source = self.photo_dir(capture_id)
        if source.exists():
            source.replace(self.rejected / capture_id)

    def purge_rejected(self, clock=time.time):
        limit = clock() - REJECTED_DAYS * 86400
        for directory in self.rejected.iterdir():
            if directory.is_dir() and directory.stat().st_mtime < limit:
                shutil.rmtree(directory)
