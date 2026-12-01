"""Unit tests for Codex process tree analysis and safe duplicate MCP wave reaping."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from cmg.analyzer import analyze_codex_tree
from cmg.process_tree import ProcessInfo, SystemMemoryInfo
from cmg.reaper import plan_and_reap


def _proc(
    pid: int,
    ppid: int,
    name: str,
    cmd: str = "",
    cts: float = 1000.0,
    pws_mb: float = 50.0,
    ws_mb: float = 70.0,
    commit_mb: float = 80.0,
    cpu: float = 1.0,
) -> ProcessInfo:
    mb = 1024 * 1024
    return ProcessInfo(
        pid=pid,
        ppid=ppid,
        name=name,
        command_line=cmd,
        creation_ts=cts,
        private_ws_bytes=int(pws_mb * mb),
        working_set_bytes=int(ws_mb * mb),
        commit_bytes=int(commit_mb * mb),
        cpu_seconds=cpu,
        handles=100,
        threads=10,
    )


class TestAnalyzerAndReaper(unittest.TestCase):
    def test_audit_output_and_share_report_omit_argv(self) -> None:
        import io
        import json
        from contextlib import redirect_stdout
        from unittest.mock import patch

        import codex_memory_guard as cli

        self.procs[-1].command_line += " --example-private-value private-report-marker"
        for flag in ("--json", "--share"):
            with self.subTest(flag=flag), patch.object(cli, "take_snapshot", return_value=(self.sys_info, self.procs)), \
                 patch.object(cli, "load_config", return_value={"mcp_servers": self.cfg_servers}), \
                 redirect_stdout(io.StringIO()) as stream:
                args = cli.build_parser().parse_args(["audit", flag])
                self.assertEqual(args.func(args), 0)
                raw = stream.getvalue()
                self.assertNotIn("private-report-marker", raw)
                self.assertNotIn('"command_line"', raw)
                data = json.loads(raw)
                if flag == "--share":
                    self.assertEqual(set(data), {"version", "codex_tree", "mcp_summary"})
                    self.assertNotIn("sample-tools", raw)
                    self.assertNotIn('"pid"', raw)
                    self.assertTrue(all(isinstance(v, (int, float)) for v in data["codex_tree"].values()))
                    self.assertTrue(all(isinstance(v, (int, float)) for v in data["mcp_summary"].values()))
                else:
                    self.assertIn("sample-tools", data["mcp_summary"]["groups"])

    def test_incomplete_cpu_samples_keep_the_candidate(self) -> None:
        report = analyze_codex_tree(self.sys_info, self.procs, configured_servers=self.cfg_servers)
        result = plan_and_reap(
            report, apply=True, now_ts=10000, min_age_sec=600, cpu_sample_sec=0.001,
            cpu_sampler=lambda ids: {}, terminator=lambda pid, force: self.fail("Unverified process was targeted"),
        )
        self.assertIn("skip_unverified", {decision.action for decision in result.decisions})
        self.assertEqual(result.total_processes_stopped, 0)

    def setUp(self) -> None:
        self.now = 10_000.0
        self.sys_info = SystemMemoryInfo(
            total_bytes=32 * 1024 ** 3,
            available_bytes=6 * 1024 ** 3,
            used_bytes=26 * 1024 ** 3,
        )
        self.cfg_servers = {
            "playwright": {"command": "npx", "args": ["-y", "@playwright/mcp@latest"]},
            "context7": {"command": "npx", "args": ["-y", "@upstash/context7-mcp"]},
            "sample-tools": {"command": "/example/bin/node", "args": ["/example/tools/server.js"]},
        }

        self.procs = [
            # Unrelated process
            _proc(500, 1, "explorer.exe", "C:\\Windows\\explorer.exe", cts=100.0, pws_mb=200),
            # Codex Electron desktop frontend + renderer + node service
            _proc(1000, 500, "ChatGPT.exe", '"C:\\Program Files\\WindowsApps\\OpenAI.Codex\\app\\ChatGPT.exe"', cts=1000.0, pws_mb=400),
            _proc(1001, 1000, "ChatGPT.exe", '"...\\OpenAI.Codex\\app\\ChatGPT.exe" --type=renderer', cts=1001.0, pws_mb=1800),
            _proc(1002, 1000, "ChatGPT.exe", '"...\\OpenAI.Codex\\app\\ChatGPT.exe" --type=utility --utility-sub-type=node.mojom.NodeService', cts=1002.0, pws_mb=120),
            # Codex Rust app-server
            _proc(2000, 1002, "codex.exe", "codex.exe app-server", cts=1005.0, pws_mb=950),
            # Protected children of codex.exe: node_repl owning a nested codex.exe, app-tools, code-mode-host
            _proc(2100, 2000, "node_repl.exe", "node_repl.exe --req", cts=1010.0, pws_mb=15),
            _proc(2101, 2100, "codex.exe", "codex.exe app-server --listen stdio://", cts=9900.0, pws_mb=25),
            _proc(2110, 2000, "cmd.exe", "cmd.exe /d /s /c call ./scripts/launch_codex_app_tools_mcp.cmd ./server.mjs", cts=1010.0, pws_mb=2),
            _proc(2111, 2110, "node.exe", "node ./server.mjs", cts=1011.0, pws_mb=30),
            _proc(2120, 2000, "codex-code-mode-host.exe", "codex-code-mode-host.exe --listen grpc", cts=1010.0, pws_mb=10),
            # Playwright Wave 1 (OLD, idle -> should be reaped)
            _proc(3000, 2000, "cmd.exe", 'cmd.exe /c ""C:\\Example\\npx.cmd" -y @playwright/mcp@latest"', cts=2000.0, pws_mb=1),
            _proc(3001, 3000, "node.exe", "node npx-cli.js -y @playwright/mcp@latest", cts=2001.0, pws_mb=55),
            _proc(3002, 3001, "cmd.exe", "cmd.exe /c playwright-mcp", cts=2002.0, pws_mb=1),
            _proc(3003, 3002, "node.exe", "node cli.js", cts=2003.0, pws_mb=60),
            _proc(3004, 3000, "conhost.exe", "conhost.exe 0x4", cts=2000.0, pws_mb=5),
            # Playwright Wave 2 (OLD, but ACTIVE CPU -> must be skipped!)
            _proc(3100, 2000, "cmd.exe", 'cmd.exe /c ""C:\\Example\\npx.cmd" -y @playwright/mcp@latest"', cts=5000.0, pws_mb=1),
            _proc(3101, 3100, "node.exe", "node npx-cli.js -y @playwright/mcp@latest", cts=5001.0, pws_mb=55),
            # Playwright Wave 3 (NEWEST -> must be kept!)
            _proc(3200, 2000, "cmd.exe", 'cmd.exe /c ""C:\\Example\\npx.cmd" -y @playwright/mcp@latest"', cts=9500.0, pws_mb=1),
            _proc(3201, 3200, "node.exe", "node npx-cli.js -y @playwright/mcp@latest", cts=9501.0, pws_mb=55),
            # sample-tools Wave 1 (OLD -> should be reaped)
            _proc(4000, 2000, "node.exe", "/example/bin/node /example/tools/server.js", cts=3000.0, pws_mb=52),
            # sample-tools Wave 2 (RECENT, age=200s < min_age=600 -> kept even though not latest!)
            _proc(4100, 2000, "node.exe", "/example/bin/node /example/tools/server.js", cts=9800.0, pws_mb=52),
            # sample-tools Wave 3 (NEWEST -> kept!)
            _proc(4200, 2000, "node.exe", "/example/bin/node /example/tools/server.js", cts=9950.0, pws_mb=52),
        ]

    def test_audit_detects_waves_and_warnings(self) -> None:
        report = analyze_codex_tree(self.sys_info, self.procs, configured_servers=self.cfg_servers)
        grouped = report.waves_by_key()

        self.assertIn("playwright", grouped)
        self.assertEqual(len(grouped["playwright"]), 3)
        self.assertEqual([w.root_pid for w in grouped["playwright"]], [3200, 3100, 3000])
        self.assertTrue(grouped["playwright"][0].uses_npx_wrapper)

        self.assertIn("sample-tools", grouped)
        self.assertEqual(len(grouped["sample-tools"]), 3)
        self.assertFalse(grouped["sample-tools"][0].uses_npx_wrapper)

        # Renderer (1800 MB) and app-server (950 MB) warnings triggered
        warn_text = "\n".join(report.warnings)
        self.assertIn("renderer PID 1001", warn_text)
        self.assertIn("app-server PID 2000", warn_text)

    def test_reaper_protects_latest_recent_protected_and_active_cpu(self) -> None:
        report = analyze_codex_tree(self.sys_info, self.procs, configured_servers=self.cfg_servers)

        # Simulate CPU sampler where PID 3101 (Wave 2 of playwright) is actively burning CPU
        sample_calls = [0]

        def fake_sampler(pids):
            sample_calls[0] += 1
            if sample_calls[0] == 1:
                return {p: 10.0 for p in pids}
            return {p: (10.5 if p == 3101 else 10.0) for p in pids}

        killed_order = []

        def fake_terminator(pid, force):
            killed_order.append(pid)
            return True

        res = plan_and_reap(
            report,
            apply=True,
            keep_latest=1,
            min_age_sec=600.0,
            cpu_sample_sec=0.01,
            now_ts=self.now,
            cpu_sampler=fake_sampler,
            terminator=fake_terminator,
        )

        actions = {d.root_pid: d.action for d in res.decisions}
        # Protected app-tools never reaped
        if 2110 in actions:
            self.assertEqual(actions[2110], "keep_protected")
        # Latest kept
        self.assertEqual(actions[3200], "keep_latest")
        self.assertEqual(actions[4200], "keep_latest")
        # Recent kept (age 200 < 600)
        self.assertEqual(actions[4100], "keep_recent")
        # Active CPU skipped
        self.assertEqual(actions[3100], "skip_active_cpu")
        # Stale idle reaped
        self.assertEqual(actions[3000], "reaped")
        self.assertEqual(actions[4000], "reaped")

        # Verify post-order termination for Wave 3000: deepest child 3003 killed before parent 3002 -> 3001 -> 3000
        self.assertLess(killed_order.index(3003), killed_order.index(3002))
        self.assertLess(killed_order.index(3002), killed_order.index(3001))
        self.assertLess(killed_order.index(3001), killed_order.index(3000))
        # Protected core PIDs never touched
        for protected_pid in (1000, 1001, 2000, 2100, 2101, 2110, 2111, 2120, 3100, 3101, 3200, 4100, 4200):
            self.assertNotIn(protected_pid, killed_order)


if __name__ == "__main__":
    unittest.main()
