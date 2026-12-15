#!/usr/bin/env python3
"""Receive photos from the clinic-capture-android app over Tailscale, then triage and ask in Slack.

  .venv/bin/python capture_server.py            # HTTP receiver + worker + Slack (Socket Mode)

The HTTP receiver listens only on CAPTURE_BIND (the Mac's Tailscale address) and accepts only devices
that `tailscale whois` says belong to the Mac's own Tailscale user (optionally only CAPTURE_DEVICES).
Photos are kept under capture/ (never in git) until approved in Slack.
"""

from datetime import datetime
from email import policy
from email.parser import BytesParser
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from capture_store import ID, JST, Store, now
from fetch_lolipop_mail import save_file

MAX_BODY = 80 * 1024 * 1024
MAX_PHOTOS = 20
MAX_COMMENT = 4000


class Rejected(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def parse_multipart(content_type, body):
    message = BytesParser(policy=policy.HTTP).parsebytes(
        b"MIME-Version: 1.0\r\nContent-Type: " + content_type.encode("latin-1") + b"\r\n\r\n" + body)
    if not message.is_multipart():
        raise Rejected(400, "multipart/form-data で送ってください。")
    fields, photos = {}, []
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        data = part.get_payload(decode=True) or b""
        if name == "photo":
            photos.append(data)
        elif name in {"id", "comment", "taken_at"}:
            fields[name] = data.decode("utf-8")
    return fields, photos


def accept(store, fields, photos):
    """Store one capture; a repeated id returns the stored hashes without writing anything."""
    capture_id = fields.get("id", "").strip().lower()
    if not ID.fullmatch(capture_id):
        raise Rejected(400, "id は UUID で指定してください。")
    with store.lock:
        job = store.read(capture_id)
        if job is not None:
            return {"id": capture_id, "duplicate": True, "photos": job["hashes"]}
        if not 1 <= len(photos) <= MAX_PHOTOS:
            raise Rejected(400, f"写真は1〜{MAX_PHOTOS}枚です。")
        if any(not photo.startswith(b"\xff\xd8\xff") for photo in photos):
            raise Rejected(415, "写真は JPEG で送ってください。")
        comment = fields.get("comment", "")[:MAX_COMMENT]
        try:
            taken = datetime.fromisoformat(fields.get("taken_at", "").strip())
            if taken.utcoffset() is None:
                raise ValueError
            taken = taken.astimezone(JST)
        except ValueError:
            taken = now()
        directory = store.photo_dir(capture_id)
        names, hashes = [], []
        for number, photo in enumerate(photos, 1):
            name = f"photo-{number:03}.jpg"
            save_file(directory / name, photo)
            names.append(name)
            hashes.append({"name": name, "sha256": sha256(photo).hexdigest()})
        store.write({"id": capture_id, "status": "received", "received": now().isoformat(),
                     "taken_at": taken.isoformat(timespec="seconds"), "comment": comment,
                     "photos": names, "hashes": hashes})
        return {"id": capture_id, "duplicate": False, "photos": hashes}


def peer_allowed(whois, owner, devices=()):
    """Decide from `tailscale whois --json` output: same (human) owner, and a listed device if any."""
    node = whois.get("Node") or {}
    if node.get("Tags"):
        return False  # Tagged servers have no human owner.
    if not owner or (whois.get("UserProfile") or {}).get("LoginName") != owner:
        return False
    name = node.get("ComputedName") or (node.get("Name") or "").split(".")[0]
    return not devices or name.lower() in devices


class TailscaleAuthorizer:
    """authorize(ip) for the HTTP handler, backed by the local tailscale CLI (cached 5 minutes)."""

    def __init__(self, path, bind, devices=(), log=print, run=subprocess.run, clock=time.monotonic):
        self.path, self.devices, self.log, self.run, self.clock = path, devices, log, run, clock
        self.cache, self.lock = {}, threading.Lock()
        mine = self.whois(bind)
        self.owner = ((mine or {}).get("UserProfile") or {}).get("LoginName")
        if not self.owner:
            raise SystemExit(f"tailscale whois {bind} で Mac の持ち主を確認できません。Tailscale が動いているか確かめてください。")

    def whois(self, ip):
        try:
            done = self.run([self.path, "whois", "--json", ip], capture_output=True, text=True, timeout=10)
            return json.loads(done.stdout) if done.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    def __call__(self, ip):
        with self.lock:
            hit = self.cache.get(ip)
            if hit and self.clock() - hit[1] < 300:
                return hit[0]
        info = self.whois(ip)
        allowed = bool(info) and peer_allowed(info, self.owner, self.devices)
        if not allowed:
            self.log("許可されていない端末からの接続を拒否しました")
        with self.lock:
            self.cache[ip] = (allowed, self.clock())
        return allowed


def make_handler(store, authorize, on_capture, log=print):
    class Handler(BaseHTTPRequestHandler):
        server_version = "capture"
        sys_version = ""

        def reply(self, status, payload):
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def authorized(self):
            if authorize(self.client_address[0]):
                return True
            self.reply(403, {"error": "この端末は Mac に許可されていません。"})
            return False

        def do_GET(self):
            if self.path != "/api/health":
                return self.reply(404, {"error": "not found"})
            if self.authorized():
                self.reply(200, {"ok": True})

        def do_POST(self):
            if self.path != "/api/captures":
                return self.reply(404, {"error": "not found"})
            if not self.authorized():
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                return self.reply(411, {"error": "Content-Length が必要です。"})
            if not 0 < length <= MAX_BODY:
                return self.reply(413, {"error": "送信サイズが大きすぎます。"})
            body = self.rfile.read(length)
            try:
                result = accept(store, *parse_multipart(self.headers.get("Content-Type", ""), body))
            except Rejected as exc:
                return self.reply(exc.status, {"error": str(exc)})
            except Exception as exc:
                log(f"受信に失敗しました（{type(exc).__name__}）")
                return self.reply(500, {"error": "受信に失敗しました。"})
            if not result["duplicate"]:
                log(f"撮影 {result['id']}: {len(result['photos'])}枚を受信")
                on_capture()
            self.reply(200, result)

        def log_message(self, format, *args):
            pass  # Request lines can carry nothing useful; keep logs free of client details.

    return Handler


def watch(connected, stop, log, interval=30, limit=120, clock=time.monotonic, sleep=None):
    """Return when the Slack connection stayed down for `limit` seconds (or stop is set).

    A long gap between checks (the Mac slept) counts as down time only if the link is still down."""
    sleep = sleep or stop.wait
    down_since = None
    while not stop.is_set():
        sleep(interval)
        if connected():
            down_since = None
            continue
        now_ = clock()
        down_since = down_since if down_since is not None else now_
        if now_ - down_since >= limit:
            log("Slack との接続が戻らないため再起動します")
            return True
    return False


def log(message):
    print(f"{now():%Y-%m-%d %H:%M:%S} {message}", flush=True)


def main():
    root = Path(__file__).resolve().parent
    from fax_watcher import load_env, required_env
    load_env(root / ".env")
    load_env(root / ".env.accounting")

    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    from capture_destinations import Destinations
    from capture_llm import from_env as llm_from_env
    from capture_slack import Notifier, register
    from capture_triage import PatientDirectory
    from capture_worker import Worker

    bind = os.environ.get("CAPTURE_BIND", "127.0.0.1").strip()
    if bind in {"0.0.0.0", "::", ""}:
        raise SystemExit("CAPTURE_BIND には Tailscale の IP アドレスを指定してください（全体公開はしません）。")
    port = int(os.environ.get("CAPTURE_PORT", "8765"))
    devices = {d.strip().lower() for d in os.environ.get("CAPTURE_DEVICES", "").split(",") if d.strip()}
    authorize = TailscaleAuthorizer(os.environ.get("TAILSCALE_PATH", "/usr/local/bin/tailscale").strip(),
                                    bind, devices, log)
    store = Store(Path(os.environ.get("CAPTURE_DIR", root / "capture")).expanduser())
    destinations = Destinations(os.environ.get("CAPTURE_DESTINATIONS", root / "capture_destinations.json"))
    destinations.get()  # Fail now on a missing or broken configuration.
    llm_from_env()  # Validate CAPTURE_LLM.

    browser = None
    if os.environ.get("FAX_MOVACAL_CLINIC", "").strip():
        from fax_movacal import EhrBrowser
        browser = EhrBrowser(os.environ.get("EHR_BROWSER_PATH"),
                             os.environ.get("FAX_MOVACAL_URL", "https://s2.movacal.net/25.6/").strip(),
                             os.environ["FAX_MOVACAL_CLINIC"].strip())
    caravan = None
    if os.environ.get("CARAVAN_MCP_DIR", "").strip():
        from caravan_client import Caravan
        caravan = Caravan.from_env
    directory = PatientDirectory(caravan, browser) if caravan or browser else None

    app = App(token=required_env("CAPTURE_SLACK_BOT_TOKEN"))
    approvers = {user.strip() for user in required_env("CAPTURE_SLACK_APPROVERS").split(",") if user.strip()}
    notifier = Notifier(app.client, required_env("CAPTURE_SLACK_CHANNEL_ID"), store, destinations, log)
    worker = Worker(store, destinations, llm_from_env, directory, browser, notifier, log)
    register(app, store, destinations, directory, approvers, worker.wake, notifier)

    stop = threading.Event()
    server = ThreadingHTTPServer((bind, port), make_handler(store, authorize, worker.wake.set, log))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=worker.run, args=(stop,), daemon=True).start()

    def shutdown(*_):
        stop.set()
        worker.wake.set()
        server.shutdown()
        sys.exit(0)
    signal.signal(signal.SIGTERM, shutdown)
    log(f"撮影の受信を開始しました（{bind}:{port}、LLM={llm_from_env().name}）")
    handler = SocketModeHandler(app, required_env("CAPTURE_SLACK_APP_TOKEN"))
    try:
        handler.connect()
        notifier.remind_pending()
        if watch(handler.client.is_connected, stop, log):
            os._exit(1)  # launchd (KeepAlive) starts a fresh process with a fresh connection.
    except KeyboardInterrupt:
        shutdown()


if __name__ == "__main__":
    main()
