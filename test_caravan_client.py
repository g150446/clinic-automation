"""caravan_client のテスト。Open Caravan には接続せず、偽の MCP サーバーを使う。"""

import json
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from caravan_client import Caravan, CaravanError

FAKE_SERVER = textwrap.dedent("""\
    #!{python}
    import json, os, sys
    assert sys.argv[1].startswith("--network-family-") and sys.argv[2].startswith("--env-file=") and sys.argv[3].endswith("mcp.ts")
    if "--crash" in open(sys.argv[3]).read():
        print("CARAVAN_URL と CARAVAN_TOKEN を .env.mcp に設定してください。", file=sys.stderr)
        sys.exit(1)
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        if msg["method"] == "initialize":
            result = {{"protocolVersion": "2025-06-18", "capabilities": {{"tools": {{}}}}}}
        elif msg["method"] == "tools/call":
            name, args = msg["params"]["name"], msg["params"]["arguments"]
            if name == "list_appointments" and args.get("to", "") > "2027":
                result = {{"content": [{{"type": "text", "text": "エラー 400: 期間は最大62日です"}}], "isError": True}}
            else:
                payload = {{"tool": name, "args": args, "secret_seen": "SLACK_BOT_TOKEN" in os.environ}}
                result = {{"content": [{{"type": "text", "text": json.dumps(payload)}}], "isError": False}}
        else:
            print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "error": {{"code": -32601, "message": "nope"}}}}), flush=True)
            continue
        print(json.dumps({{"jsonrpc": "2.0", "id": "other", "result": {{}}}}), flush=True)
        print(json.dumps({{"jsonrpc": "2.0", "id": msg["id"], "result": result}}), flush=True)
    """)


class CaravanClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / "scripts").mkdir()
        (root / "scripts" / "mcp.ts").write_text("// fixture\n")
        (root / ".env.mcp").write_text("CARAVAN_URL=http://127.0.0.1:3000\n")
        self.node = root / "node"
        self.node.write_text(FAKE_SERVER.format(python=sys.executable))
        self.node.chmod(0o755)
        self.root = root

    def tearDown(self):
        self.temp.cleanup()

    def test_read_only_tools(self):
        with patch.dict(os.environ, {"SLACK_BOT_TOKEN": "fixture"}):
            with Caravan(str(self.node), self.root) as caravan:
                data = caravan.list_appointments("2026-12-14", "2026-12-21")
                self.assertEqual(data["tool"], "list_appointments")
                self.assertEqual(data["args"], {"from": "2026-12-14", "to": "2026-12-21"})
                self.assertFalse(data["secret_seen"])
                self.assertEqual(caravan.list_patients()["args"], {})
                self.assertEqual(caravan.list_shifts("2026-12", "s1")["args"], {"month": "2026-12", "staffId": "s1"})

    def test_tool_error_and_write_tools(self):
        with Caravan(str(self.node), self.root) as caravan:
            with self.assertRaisesRegex(CaravanError, "62日"):
                caravan.list_appointments("2026-12-01", "2027-03-01")
            for name in ("plan_appointments", "change_appointments", "update_visit_prefs", "change_shifts"):
                with self.assertRaisesRegex(CaravanError, "呼べません"):
                    caravan.call(name, items=[])

    def test_server_failure_reports_reason(self):
        (self.root / "scripts" / "mcp.ts").write_text("// --crash\n")
        with self.assertRaisesRegex(CaravanError, "CARAVAN_TOKEN"):
            with Caravan(str(self.node), self.root):
                pass

    def test_missing_config(self):
        with self.assertRaisesRegex(CaravanError, "見つかりません"):
            Caravan(str(self.node), self.root / "missing")
        with patch.dict(os.environ, {"CARAVAN_MCP_DIR": ""}):
            with self.assertRaisesRegex(CaravanError, "CARAVAN_MCP_DIR"):
                Caravan.from_env()


if __name__ == "__main__":
    unittest.main()
