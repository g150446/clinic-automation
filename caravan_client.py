#!/usr/bin/env python3
"""Open Caravan の MCP サーバー（caravan）を子プロセスとして起動し、読み取り専用のツールを呼ぶ。

Claude Code に登録している caravan と同じ scripts/mcp.ts を同じ .env.mcp で起動する。
端末証明書や API トークンはサーバー側（.env.mcp）だけが読み、このリポジトリには置かない。

予定の登録・移動・取り消し、希望/NGの更新、勤務予定の修正は、内容をユーザーに見せて
承認を得てから行う決まりなので、ここからは呼べないようにしている（Claude Code から行う）。

使い方:
  python3 caravan_client.py appointments --from 2026-12-14 --to 2026-12-21
  python3 caravan_client.py patients [--month 2026-12]
  python3 caravan_client.py staff
  python3 caravan_client.py shifts --month 2026-12 [--staff-id ID]

スクリプトから:
  from caravan_client import Caravan
  with Caravan.from_env() as caravan:
      appointments = caravan.list_appointments("2026-12-14", "2026-12-21")
"""

import argparse
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time

from fax_codex import executable

READ_ONLY_TOOLS = frozenset({"list_appointments", "list_patients", "list_staff", "list_shifts"})
# サーバーから Open Caravan への HTTP は30秒でタイムアウトする。
CALL_TIMEOUT = 45
# node は接続先アドレスごとに既定250msで見切るので、回線が少し遅いだけで全滅する。
CONNECT_ATTEMPT_MS = 2000


class CaravanError(RuntimeError):
    pass


class Caravan:
    def __init__(self, node, server_dir):
        self.server_dir = Path(server_dir).expanduser()
        self.script = self.server_dir / "scripts" / "mcp.ts"
        self.env_file = self.server_dir / ".env.mcp"
        for path in (self.script, self.env_file):
            if not path.is_file():
                raise CaravanError(f"{path} が見つかりません（CARAVAN_MCP_DIR を確認してください）。")
        self.node = node
        self.next_id = 0
        self.buffer = bytearray()
        self.process = None

    @classmethod
    def from_env(cls):
        server_dir = os.environ.get("CARAVAN_MCP_DIR", "").strip()
        if not server_dir:
            raise CaravanError("CARAVAN_MCP_DIR（Open Caravan のフォルダー）を設定してください。")
        try:
            node = executable("node", os.environ.get("CARAVAN_NODE_PATH") or None)
        except ValueError as exc:
            raise CaravanError(str(exc)) from None
        return cls(node, server_dir)

    def __enter__(self):
        # FAX・Slack などこのリポジトリの認証情報は渡さない。caravan の設定は --env-file で読ませる。
        env = {key: os.environ[key] for key in
               ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE")
               if key in os.environ}
        self.reader = selectors.DefaultSelector()
        try:
            self.process = subprocess.Popen(
                [self.node, f"--network-family-autoselection-attempt-timeout={CONNECT_ATTEMPT_MS}",
                 f"--env-file={self.env_file}", str(self.script)],
                cwd=self.server_dir, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            self.reader.register(self.process.stdout, selectors.EVENT_READ)
            self.request("initialize", {
                "protocolVersion": "2025-06-18", "capabilities": {},
                "clientInfo": {"name": "clinic-automation", "version": "1"},
            })
            self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *args):
        self.reader.close()
        if self.process is not None:
            self.process.kill()
            self.process.communicate()
            self.process = None

    def send(self, message):
        try:
            self.process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
            self.process.stdin.flush()
        except OSError:
            raise CaravanError(f"caravan への送信に失敗しました。{self.stderr_tail()}") from None

    def stderr_tail(self):
        """サーバーが起動できずに終わったとき（設定や証明書の誤り）の理由を返す。"""
        if self.process is None or self.process.poll() is None:
            return ""
        message = self.process.stderr.read().decode("utf-8", "replace").strip()
        return f"（{message[-300:]}）" if message else ""

    def receive(self, deadline):
        while b"\n" not in self.buffer:
            if not self.reader.select(max(0, deadline - time.monotonic())):
                raise CaravanError("caravan の応答がタイムアウトしました。")
            chunk = os.read(self.process.stdout.fileno(), 65_536)
            if not chunk:
                self.process.wait(timeout=5)
                raise CaravanError(f"caravan が終了しました。{self.stderr_tail()}")
            if len(self.buffer) + len(chunk) > 64_000_000:
                raise CaravanError("caravan の応答が大きすぎます。")
            self.buffer.extend(chunk)
        line, _, self.buffer = self.buffer.partition(b"\n")
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            raise CaravanError("caravan の応答を読み取れません。") from None

    def request(self, method, params, timeout=CALL_TIMEOUT):
        self.next_id += 1
        request_id = self.next_id
        self.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.monotonic() + timeout
        while True:
            message = self.receive(deadline)
            if message.get("id") != request_id or "method" in message:
                continue
            if "error" in message:
                raise CaravanError(f"caravan の {method} に失敗しました: {message['error'].get('message')}")
            return message.get("result", {})

    def call(self, name, **arguments):
        if name not in READ_ONLY_TOOLS:
            raise CaravanError(f"{name} はここからは呼べません（変更は Claude Code で承認を得てから行う）。")
        arguments = {key: value for key, value in arguments.items() if value is not None}
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        text = "".join(part.get("text", "") for part in result.get("content", [])
                       if part.get("type") == "text")
        if result.get("isError"):
            raise CaravanError(text or f"caravan の {name} に失敗しました。")
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise CaravanError(f"caravan の {name} の結果を読み取れません。") from None

    def list_appointments(self, date_from, date_to):
        """期間内のすべての予定（日付は YYYY-MM-DD、to は含まない、最大62日）。"""
        return self.call("list_appointments", **{"from": date_from, "to": date_to})

    def list_patients(self, month=None):
        """有効な患者と指定月（YYYY-MM、省略時は来月）の予定。"""
        return self.call("list_patients", month=month)

    def patient_numbers(self):
        """患者ID（UUID）から患者番号への対応。患者番号はモバカルの患者番号と同じ。"""
        patients = self.list_patients()["data"]["patients"]
        return {patient["id"]: patient.get("number") or "" for patient in patients}

    def list_staff(self):
        return self.call("list_staff")

    def list_shifts(self, month, staff_id=None):
        return self.call("list_shifts", month=month, staffId=staff_id)


def main():
    from fax_watcher import BASE_DIR, load_env

    load_env(BASE_DIR / ".env")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    appointments = commands.add_parser("appointments", help="期間内の予定")
    appointments.add_argument("--from", dest="date_from", required=True, metavar="YYYY-MM-DD")
    appointments.add_argument("--to", dest="date_to", required=True, metavar="YYYY-MM-DD", help="この日は含まない")
    patients = commands.add_parser("patients", help="患者と指定月の予定")
    patients.add_argument("--month", metavar="YYYY-MM", help="省略時は来月")
    commands.add_parser("staff", help="スタッフ")
    shifts = commands.add_parser("shifts", help="勤務予定")
    shifts.add_argument("--month", required=True, metavar="YYYY-MM")
    shifts.add_argument("--staff-id")
    args = parser.parse_args()

    try:
        with Caravan.from_env() as caravan:
            if args.command == "appointments":
                data = caravan.list_appointments(args.date_from, args.date_to)
            elif args.command == "patients":
                data = caravan.list_patients(args.month)
            elif args.command == "staff":
                data = caravan.list_staff()
            else:
                data = caravan.list_shifts(args.month, args.staff_id)
    except CaravanError as exc:
        print(exc, file=sys.stderr)
        return 1
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
