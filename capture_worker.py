"""Background loop: triage received captures, post proposals, run approved ones."""

from datetime import datetime, timedelta
from pathlib import Path
import shutil
import threading
import time
import traceback

from capture_destinations import add_category
from capture_handlers import NeedsReview, Retry, handler_for
from capture_llm import LLMUnavailable
from capture_store import now
from capture_triage import triage

TRIAGE_ATTEMPTS = 3
LLM_RETRY = 600
HANDLER_RETRY = 300
KEEP_DAYS = 30


def fallback_proposal(job, destinations, reason):
    first = next(iter(destinations.values()))
    return {"destination": first["id"], "category": next(iter(first["categories"])),
            "confidence": "low", "reason": reason, "summary": "自動の判定ができませんでした。送り先と内容を指定してください。",
            "title": "", "document_date": job["taken_at"][:10], "document_type": "", "patient_name": "",
            "patient_birth_date": "", "transcript": "", "vendor": "", "amount": "", "tax_rate": "",
            "account_item": "", "patients": []}


class Worker:
    def __init__(self, store, destinations, llm_for, directory, browser, notifier, log=print,
                 clock=time.time):
        self.store = store
        self.destinations = destinations
        self.llm_for = llm_for
        self.directory = directory
        self.browser = browser
        self.notifier = notifier
        self.log = log
        self.clock = clock
        self.wake = threading.Event()
        self.last_purge = 0

    def services(self):
        return {"browser": self.browser, "directory": self.directory, "add_category": self.add_category}

    def add_category(self, ident, name):
        """Remember a folder made from Slack or a comment; a failure here never undoes the save."""
        path = getattr(self.destinations, "path", None)
        if path is None:
            return False
        try:
            return add_category(path, ident, name)
        except (OSError, ValueError) as exc:
            self.log(f"フォルダ「{name}」を設定に追加できませんでした（{type(exc).__name__}）")
            self.notifier.alert(f":warning: フォルダ「{name}」を {Path(path).name} に追加できませんでした。手で追加してください。")
            return False

    def config(self):
        destinations, error = self.destinations.get()
        if error:
            self.notifier.alert(f":warning: {error}")
        return destinations

    def due(self, job):
        return job.get("retry_after", 0) <= self.clock()

    def recover(self):
        """A crash while processing leaves "processing"; every handler is safe to run again."""
        for job in self.store.all("processing"):
            self.store.update(job["id"], lambda j: j.update(status="approved"))

    def step(self):
        destinations = self.config()
        for job in self.store.all("received"):
            if self.due(job):
                self.triage(job, destinations)
        for job in self.store.all("proposed"):
            if not job.get("slack"):
                self.notifier.propose(job["id"])
        for job in self.store.all("approved"):
            if self.due(job):
                self.process(job, destinations)
        if self.clock() - self.last_purge > 86400:
            self.purge()
            self.last_purge = self.clock()

    def triage(self, job, destinations):
        llm = self.llm_for()
        work = self.store.photo_dir(job["id"]) / "triage"
        try:
            proposal = triage(job, self.store.photos(job), llm, destinations, self.directory, work)
        except LLMUnavailable as exc:
            self.notifier.alert(f":warning: 撮影データを判定できません（{exc}）。{LLM_RETRY // 60}分後に再試行します。",
                                key="llm")
            self.store.update(job["id"], lambda j: j.update(retry_after=self.clock() + LLM_RETRY))
            return
        except Exception as exc:
            attempts = job.get("attempts", 0) + 1
            self.log(f"撮影 {job['id']}: 判定に失敗（{type(exc).__name__}、{attempts}回目）")
            if attempts < TRIAGE_ATTEMPTS:
                self.store.update(job["id"], lambda j: j.update(attempts=attempts,
                                                                 retry_after=self.clock() + 60))
                return
            proposal = fallback_proposal(job, destinations, "自動判定に失敗しました")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        self.notifier.clear("llm")

        def store_proposal(j):
            if j["status"] != "received":
                return False
            j.update(status="proposed", proposal=proposal, llm=llm.name)
            j.pop("retry_after", None)
            j.pop("attempts", None)
        if self.store.update(job["id"], store_proposal):
            self.log(f"撮影 {job['id']}: 判定 → {proposal['destination']}")
            self.notifier.propose(job["id"])

    def process(self, job, destinations):
        def claim(j):
            if j["status"] != "approved":
                return False
            j["status"] = "processing"
        job = self.store.update(job["id"], claim)
        if job is None:
            return
        decision = dict(job["proposal"], **job.get("edits", {}))
        destination = destinations.get(decision["destination"])
        try:
            if destination is None:
                raise NeedsReview(f"送り先「{decision['destination']}」が設定ファイルにありません。")
            message = handler_for(destination)(self.store, job, destination, self.services())
        except Retry as exc:
            job.update(status="approved", retry_after=self.clock() + HANDLER_RETRY)
            self.store.write(job)
            if job.get("retry_notice") != str(exc):
                job["retry_notice"] = str(exc)
                self.store.write(job)
                self.notifier.thread(job["id"], f":hourglass: {exc}。{HANDLER_RETRY // 60}分ごとに再試行します。")
            return
        except NeedsReview as exc:
            job.update(status="review", result=str(exc))
            self.store.write(job)
            self.notifier.thread(job["id"], f":warning: 要確認: {exc}")
            self.notifier.refresh(job["id"])
            return
        except Exception as exc:
            traceback.print_exc()
            job.update(status="review", result=f"処理中にエラーが発生しました（{type(exc).__name__}）")
            self.store.write(job)
            self.notifier.thread(job["id"], f":x: {job['result']}。内容を確認して、もう一度承認してください。")
            self.notifier.refresh(job["id"])
            return
        job.update(status="done", result=message, done=now().isoformat())
        job.pop("retry_after", None)
        self.store.write(job)
        self.log(f"撮影 {job['id']}: 完了")
        self.notifier.thread(job["id"], ":white_check_mark: " + message)
        self.notifier.refresh(job["id"])

    def purge(self):
        self.store.purge_rejected()
        limit = now() - timedelta(days=KEEP_DAYS)
        for job in self.store.all("done"):
            directory = self.store.photo_dir(job["id"])
            if directory.exists() and datetime.fromisoformat(job.get("done", job["updated"])) < limit:
                shutil.rmtree(directory)

    def run(self, stop):
        self.recover()
        while not stop.is_set():
            try:
                self.step()
            except Exception:
                traceback.print_exc()
            self.wake.wait(30)
            self.wake.clear()
