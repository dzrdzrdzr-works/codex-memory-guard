"""End-to-end tests for the singleton JSON-RPC 2.0 MCP multiplexer."""

from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from cmg.mux import (
    McpMuxDaemon,
    mux_disable_servers,
    mux_enable_servers,
    save_registry,
)
from cmg.toml_edit import parse_toml


FAKE_MCP_SERVER_CODE = r"""
import json, os, sys

init_count = 0
for raw in sys.stdin:
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    method = msg.get("method")
    req_id = msg.get("id")
    if method == "initialize":
        init_count += 1
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "serverInfo": {"name": "fake-mcp", "pid": os.getpid(), "init_count": init_count},
                "capabilities": {"tools": {}},
            },
        }
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
    elif method == "tools/call":
        tag = msg.get("params", {}).get("tag", "")
        resp = {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"pid": os.getpid(), "tag": tag, "init_count": init_count},
        }
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()
"""


class TestMcpMultiplexer(unittest.TestCase):
    def test_concurrent_clients_share_single_backend_without_id_collision(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            fake_server = base / "fake_mcp.py"
            fake_server.write_text(FAKE_MCP_SERVER_CODE, encoding="utf-8")
            state_dir = base / "state"

            save_registry(
                {"demo": {"command": sys.executable, "args": [str(fake_server)], "env": {}}},
                state_dir=state_dir,
            )

            daemon = McpMuxDaemon(state_dir=state_dir, host="127.0.0.1", port=0, idle_timeout_sec=0.3)
            host, port = daemon.start()
            srv_thread = threading.Thread(target=daemon.serve_forever, daemon=True)
            srv_thread.start()

            try:
                def connect_and_attach():
                    s = socket.create_connection((host, port), timeout=5.0)
                    s.settimeout(5.0)
                    s.sendall(
                        (json.dumps({"type": "attach", "token": daemon.token, "server": "demo"}) + "\n").encode("utf-8")
                    )
                    rf = s.makefile("r", encoding="utf-8")
                    ack = json.loads(rf.readline())
                    self.assertTrue(ack["ok"])
                    return s, rf

                s1, rf1 = connect_and_attach()
                s2, rf2 = connect_and_attach()

                # Client 1 initializes with id=1
                s1.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n").encode("utf-8"))
                init1 = json.loads(rf1.readline())
                self.assertEqual(init1["id"], 1)
                backend_pid = init1["result"]["serverInfo"]["pid"]
                self.assertEqual(init1["result"]["serverInfo"]["init_count"], 1)

                # Client 2 ALSO initializes with colliding id=1 -> must receive cached init without re-initing backend
                s2.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n").encode("utf-8"))
                init2 = json.loads(rf2.readline())
                self.assertEqual(init2["id"], 1)
                self.assertEqual(init2["result"]["serverInfo"]["pid"], backend_pid)
                self.assertEqual(init2["result"]["serverInfo"]["init_count"], 1)

                # Both clients send tools/call with identical colliding id=2
                s1.sendall((json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"tag": "from-c1"}}) + "\n").encode("utf-8"))
                s2.sendall((json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"tag": "from-c2"}}) + "\n").encode("utf-8"))

                r1 = json.loads(rf1.readline())
                r2 = json.loads(rf2.readline())
                self.assertEqual(r1["id"], 2)
                self.assertEqual(r2["id"], 2)
                self.assertEqual(r1["result"]["tag"], "from-c1")
                self.assertEqual(r2["result"]["tag"], "from-c2")
                # Same singleton backend PID served both clients!
                self.assertEqual(r1["result"]["pid"], backend_pid)
                self.assertEqual(r2["result"]["pid"], backend_pid)
                self.assertEqual(r2["result"]["init_count"], 1)

                # Disconnect both clients and verify idle auto-reap terminates backend
                rf1.close()
                rf2.close()
                s1.close()
                s2.close()
                time.sleep(0.5)
                reaped = daemon._backends["demo"].maybe_reap_idle()
                self.assertTrue(reaped)
                self.assertFalse(daemon._backends["demo"].status_dict()["running"])
            finally:
                daemon.stop()
                srv_thread.join(timeout=3.0)

    def test_mux_enable_and_disable_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "config.toml"
            state_dir = base / "state"
            cfg_path.write_text(
                '[mcp_servers.sample-tools]\ncommand = "/example/bin/node"\nargs = ["/example/tools/server.js"]\n',
                encoding="utf-8",
            )
            script = ROOT / "scripts" / "codex_memory_guard.py"

            en = mux_enable_servers(["sample-tools"], script_path=script, config_path=cfg_path, state_dir=state_dir, apply=True)
            self.assertEqual(len(en["planned_or_applied"]), 1)
            c1 = parse_toml(cfg_path.read_text(encoding="utf-8"))
            self.assertIn("mux", c1["mcp_servers"]["sample-tools"]["args"])
            self.assertIn("attach", c1["mcp_servers"]["sample-tools"]["args"])

            dis = mux_disable_servers(["sample-tools"], config_path=cfg_path, state_dir=state_dir, apply=True)
            self.assertEqual(len(dis["restored"]), 1)
            c2 = parse_toml(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(c2["mcp_servers"]["sample-tools"]["command"], "/example/bin/node")
            self.assertEqual(c2["mcp_servers"]["sample-tools"]["args"], ["/example/tools/server.js"])


if __name__ == "__main__":
    unittest.main()
