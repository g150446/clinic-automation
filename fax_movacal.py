"""Durable FAX-to-Movacal queue, isolated from mail and Slack delivery."""

from contextlib import nullcontext
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import time

from capture_llm import AgyLLM
from fax_codex import Codex, executable
from fax_documents import NeedsReview, extract_records, name_key
from fetch_lolipop_mail import save_file


MAX_ATTEMPTS = 3
RETRY_INTERVAL = 60
REVIEWS = {
    "selection": "患者を一意に照合できません",
    "extraction": "患者別の画像または文字起こしを確認できません",
    "browser": "モバカルの画面または入力内容を確認できません",
    "login": "ehr-browserのモバカル専用セッションでログインを確認してください",
    "save": "文書カルテの保存結果を確認してください（二重登録防止のため再作成していません）",
    "runtime": "FAXの抽出またはモバカルとの接続が繰り返し失敗しました",
}
TEMPORARY_BROWSER = {"login_required"}


class BrowserUnavailable(ValueError):
    pass


class LoginRequired(BrowserUnavailable):
    """The MobaCal session needs a fresh login before anything can be retried."""


class SessionBusy(BrowserUnavailable):
    """The dedicated browser session lock was held before the browser was touched."""


UNVERIFIED = {"account_unverified", "patient_unverified", "form_unverified", "unverified",
              "approval_rejected", "invalid_request"}


def submit_document(browser, record, persist, request):
    """Create one document chart, or verify it after an earlier attempt of unknown outcome.

    record["status"] is "attempted" while a save may have happened; persist() stores it first, so a
    crash never leads to a second document. Returns None when verified, otherwise a review reason
    ("browser" or "save"). Raises LoginRequired when nothing was saved and a retry is safe.
    An attempted chart that verification does not find is never created again: a saved chart can
    be missed (on 2026-12-18 one was saved while the history did not show it yet).
    """
    ambiguous = record["status"] == "attempted"
    action = "verify" if ambiguous else "create"
    if not ambiguous:
        record["status"] = "attempted"
        persist()
    try:
        result = browser.run(action, **request)["status"]
    except SessionBusy:
        if not ambiguous:
            record["status"] = "pending"  # Lock contention happened before touching the browser.
            persist()
        raise
    if result == "verified":
        return None
    if result in TEMPORARY_BROWSER:
        if not ambiguous:
            record["status"] = "pending"  # The browser returned before reaching save.
        raise LoginRequired
    if ambiguous:
        return "save"
    if result in UNVERIFIED:
        return "browser"
    return "save"


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    save_file(path, json.dumps(value, ensure_ascii=False).encode("utf-8"))


def resolve_patient(identity, candidates):
    exact = {}
    for candidate in candidates:
        if name_key(candidate["name"]) == name_key(identity["name"]):
            if (not re.fullmatch(r"[0-9]+", candidate["id"])
                    or not re.fullmatch(r"[0-9]{6}", candidate["patient_number"])):
                return None
            if candidate["id"] in exact and candidate != exact[candidate["id"]]:
                return None
            exact[candidate["id"]] = candidate
    identifiers = {key: identity[key] for key in ("birth_date", "patient_number") if identity[key]}
    matches = [candidate for candidate in exact.values()
               if all(candidate[key] == value for key, value in identifiers.items())]
    if len(matches) != 1:
        return None
    # An incomplete candidate could still be the intended same-name patient.
    if any(candidate != matches[0]
           and all(candidate[key] in ("", value) for key, value in identifiers.items())
           for candidate in exact.values()):
        return None
    return matches[0]


def patient_by_number(candidates, number):
    """The one MobaCal candidate whose 患者番号 is `number` (Caravan's patient number), or None."""
    if not re.fullmatch(r"[0-9]{6}", number or ""):
        return None
    matches = [candidate for candidate in candidates if candidate.get("patient_number") == number]
    if len(matches) != 1 or not re.fullmatch(r"[0-9]+", matches[0].get("id", "")):
        return None
    return matches[0]


def find_caravan_patient(browser, name, number):
    """MobaCal patient for a Caravan patient: by patient number, or by exact name when Caravan has none.

    Returns (search status, patient or None). The number is Caravan's `number`, which is
    MobaCal's 患者番号; the name may be written differently (e.g. 徳/德), so it is not compared.
    """
    search = browser.run("search", name=number or name)
    if search["status"] != "ok":
        return search["status"], None
    if number:
        return "ok", patient_by_number(search["candidates"], number)
    return "ok", resolve_patient({"name": name, "birth_date": "", "patient_number": ""}, search["candidates"])


class EhrBrowser:
    # Creating a 中断 regular-visit chart starts the chart and waits for its save.
    # Listing up to 300 patients reads three list pages.
    # Preparing a prescription FAX reads up to 12 documents; sending waits for the history.
    TIMEOUTS = {"regular_create": 420, "recent_patients": 240, "create": 300,
                "prescription_fax_prepare": 300, "prescription_fax_send": 180}
    # ehr-browser's stderr: which save stage was reached and which dialogs appeared.
    LOG = Path(os.environ.get("EHR_BROWSER_LOG") or Path(__file__).resolve().parent / "ehr-browser.log")

    def __init__(self, binary, base, clinic):
        self.binary = binary
        self.base = base
        self.clinic = clinic

    def run(self, action, **data):
        payload = dict(data, action=action, base=self.base, clinic=self.clinic)
        env = {key: os.environ[key] for key in (
            "HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "LC_ALL", "DISPLAY", "XAUTHORITY",
            "EHR_AGENT_BROWSER_PATH", "EHR_CHROMIUM_PATH",
        )
               if key in os.environ}
        try:
            binary = executable("ehr-browser", self.binary)
        except ValueError as exc:
            raise BrowserUnavailable(str(exc)) from None
        try:
            result = subprocess.run(
                [binary, "mobacal", "fax", "--stdio"], input=json.dumps(payload, ensure_ascii=False),
                text=True, encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=self.TIMEOUTS.get(action, 120), check=True, env=env,
            )
            self.keep_log(action, result.stderr)
            answer = json.loads(result.stdout)
            if isinstance(answer, dict) and isinstance(answer.get("status"), str):
                if answer["status"] not in {"runtime_error", "session_busy", "backend_unavailable"}:
                    return answer
                if action == "check":
                    return answer
                self.keep_log(action, "", answer["status"])
                if answer["status"] == "session_busy":
                    raise SessionBusy("ehr-browser のモバカル専用セッションが使用中です。")
        except BrowserUnavailable:
            raise
        except subprocess.TimeoutExpired as exc:
            self.keep_log(action, exc.stderr, f"{exc.timeout}秒で打ち切り")
        except subprocess.CalledProcessError as exc:
            self.keep_log(action, exc.stderr, f"終了コード {exc.returncode}")
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            self.keep_log(action, "", type(exc).__name__)
        raise BrowserUnavailable("ehr-browser のモバカル操作が完了しませんでした。")

    def keep_log(self, action, stderr, outcome=""):
        """Append ehr-browser's stage messages (references, dialog kinds; no chart text) to LOG."""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        lines = [line for line in (stderr or "").splitlines() if line.strip()][-40:]
        if not lines and not outcome:
            return
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        text = "".join(f"{stamp} {action}: {line}\n" for line in lines + ([outcome] if outcome else []))
        try:
            descriptor = os.open(self.LOG, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(descriptor, "a", encoding="utf-8") as log:
                log.write(text)
        except OSError:
            pass


def llm_choice():
    """.env の FAX_LLM（省略時は codex = ChatGPT のプラン）。"""
    return (os.environ.get("FAX_LLM") or "codex").strip()


class MovacalQueue:
    def __init__(self, root, start, browser, codex_path, codex_model=None, llm="codex"):
        """llm: 受信した FAX を読み取る CLI。codex（ChatGPT のプラン、既定）か agy（Antigravity）。"""
        if llm not in ("codex", "agy"):
            raise ValueError(f"FAX_LLM は codex か agy です（{llm!r}）。")
        self.root = root
        self.start = start
        self.browser = browser
        self.codex_path = codex_path
        self.codex_model = codex_model
        self.llm = llm

    def reader(self):
        """FAX の読み取りに使う LLM（with で使う）。Codex は1件の FAX で1つのセッションを使い回す。"""
        if self.llm == "agy":
            return nullcontext(AgyLLM(os.environ.get("AGY_PATH"), os.environ.get("FAX_AGY_MODEL") or None))
        return Codex(executable("codex", self.codex_path), self.codex_model)

    @classmethod
    def from_env(cls, out_dir):
        activation = os.environ.get("FAX_MOVACAL_FROM", "").strip()
        if not activation:
            return None
        try:
            start = datetime.fromisoformat(activation)
        except ValueError:
            raise ValueError("FAX_MOVACAL_FROM にタイムゾーン付きの受信開始日時を指定してください。") from None
        if start.utcoffset() is None or "T" not in activation:
            raise ValueError("FAX_MOVACAL_FROM にタイムゾーン付きの受信開始日時を指定してください。")
        clinic = os.environ.get("FAX_MOVACAL_CLINIC", "").strip()
        base = os.environ.get("FAX_MOVACAL_URL", "https://s2.movacal.net/25.6/").strip()
        if not clinic or not re.fullmatch(r"https://s2\.movacal\.net/25\.\d+/", base):
            raise ValueError("モバカルの医院名・URLを確認してください。")
        browser = EhrBrowser(os.environ.get("EHR_BROWSER_PATH"), base, clinic)
        return cls(out_dir / "movacal", start, browser, os.environ.get("CODEX_PATH"),
                   os.environ.get("FAX_CODEX_MODEL") or None, llm_choice())

    def check(self):
        import pymupdf  # noqa: F401 — require the rasterizer under the launchd Python
        status = self.browser.run("check")["status"]
        if status != "ok":
            return status
        if self.llm == "agy":
            executable("agy", os.environ.get("AGY_PATH"))
        else:
            with Codex(executable("codex", self.codex_path), self.codex_model):
                pass
        return status

    def enqueue(self, uid_key, part, received, pdf_path):
        if received < self.start:
            return
        identifier = "FAX-" + sha256(f"{uid_key}:{part}".encode()).hexdigest()[:24]
        path = self.root / f"{identifier}.json"
        if not path.exists() and not path.with_suffix(".done").exists():
            write_json(path, {"reference": identifier, "received": received.isoformat(),
                              "pdf": str(pdf_path), "status": "pending"})

    def drain(self, notify, log, stop=None):
        now = time.time()
        for path in sorted(self.root.glob("FAX-*.json")):
            if stop is not None and stop.is_set():
                break
            try:
                job = read_json(path)
                if (job["status"] != "done" and job.get("retry_after", 0) <= now
                        and datetime.fromisoformat(job["received"]) >= self.start):
                    self.advance(path, job, notify)
                    if job["status"] == "done":
                        saved = sum(record["status"] == "done" for record in job.get("records", []))
                        log(f"モバカル {path.stem}: 登録確認 {saved}件、要確認 {'あり' if job.get('reviews') else 'なし'}。")
                if job["status"] == "done":
                    path.replace(path.with_suffix(".done"))
            except Exception as exc:
                # Raw subprocess errors and malformed model responses can contain patient data.
                log(f"モバカル FAX {path.stem}: 処理を継続できません（{type(exc).__name__}）。")

    def advance(self, path, job, notify):
        if job["status"] != "notify":
            try:
                self.process(path, job)
            except NeedsReview:
                job.setdefault("reviews", []).append("extraction")
            except Exception:
                job["attempts"] = job.get("attempts", 0) + 1
                if job["attempts"] < MAX_ATTEMPTS:
                    job["retry_after"] = time.time() + RETRY_INTERVAL
                    write_json(path, job)
                    return
                reason = job.get("last_error", "runtime")
                if any(record["status"] == "attempted" for record in job.get("records", [])):
                    reason = "save"
                job.setdefault("reviews", []).append(reason)

            job["status"] = "notify" if job.get("reviews") else "done"
            write_json(path, job)
        if job["status"] == "notify":
            received = datetime.fromisoformat(job["received"])
            reasons = "。".join(REVIEWS[reason] for reason in dict.fromkeys(job["reviews"]))
            notify(f":warning: FAXの文書カルテ登録は要確認です（{received:%m/%d %H:%M} 受信、"
                   f"`{job['reference']}`）。{reasons}。")
            job["status"] = "done"
            write_json(path, job)

    def process(self, path, job):
        job.pop("last_error", None)
        directory = path.with_suffix("")
        if "records" not in job:
            with self.reader() as llm:
                records, review = extract_records(Path(job["pdf"]), directory, job["reference"], llm)
            job["records"] = records
            if review:
                job.setdefault("reviews", []).append("extraction")
            write_json(path, job)

        retry = False
        for record in job["records"]:
            if record["status"] in {"done", "review"}:
                continue
            try:
                reason = self.process_record(path, job, record)
            except BrowserUnavailable:
                retry = True
                continue
            if reason:
                record["status"] = "review"
                job.setdefault("reviews", []).append(reason)
            else:
                record["status"] = "done"
            write_json(path, job)
        if retry:
            raise BrowserUnavailable("再試行する文書カルテがあります。")

    def process_record(self, path, job, record):
        if "patient" not in record:
            search = self.browser.run("search", name=record["identity"]["name"])
            if search["status"] in TEMPORARY_BROWSER:
                job["last_error"] = "login"
                raise BrowserUnavailable
            if search["status"] != "ok":
                return "browser"
            patient = resolve_patient(record["identity"], search["candidates"])
            if patient is None:
                return "selection"
            record["patient"] = patient

        received = datetime.fromisoformat(job["received"])
        header = [f"FAX受信 {received:%Y-%m-%d %H:%M}（日本時間）"]
        if record["sender"].strip():
            header.append(f"差出人 {record['sender'].strip()}")
        if record["document_type"].strip():
            header.append(f"文書種別 {record['document_type'].strip()}")
        header.append(f"登録識別子 {record['reference']}")
        date = received.date().isoformat()
        body = "\n".join(header) + "\n\n" + record["text"].strip()
        directory = path.with_suffix("").resolve()
        files = [directory / name for name in record["images"]]
        if not files or any(file.parent != directory or not file.is_file()
                            or not re.fullmatch(re.escape(record["reference"]) + r"-\d{3}\.png", file.name)
                            for file in files):
            return "extraction"

        request = dict(patient=record["patient"], reference=record["reference"], date=date,
                       body=body, images=record["images"], files=[str(file) for file in files],
                       attachment_dir=str(directory))
        try:
            return submit_document(self.browser, record, lambda: write_json(path, job), request)
        except LoginRequired:
            job["last_error"] = "login"
            raise
