"""Regression tests for public diagnostics, opt-in cleanup and release metadata."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import codex_memory_guard as cli
from cmg import __version__
from cmg import watch
from cmg.mux import SharedMcpBackend, load_registry, registry_path
from cmg.toml_edit import load_config


def run_cli(*args):
    return subprocess.run(
        [sys.executable, "-B", str(ROOT / "scripts" / "codex_memory_guard.py"), *map(str, args)],
        capture_output=True, text=True, check=True, timeout=15,
    ).stdout


class ReleasePrivacyTests(unittest.TestCase):
    def test_release_version_is_consistent(self):
        manifest = json.loads((ROOT / ".codex-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["version"], __version__)
        self.assertEqual(run_cli("--version").strip(), "codex-memory-guard " + __version__)
        self.assertIn("## " + __version__ + " ", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"))

    def test_config_round_trip_keeps_private_values_out_of_reports(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            config = base / "config.toml"
            argv_value = "fixture-" + uuid4().hex
            env_value = "fixture-" + uuid4().hex
            config.write_text(
                '[mcp_servers.example]\ncommand = "node"\n'
                f'args = ["worker.js", "{argv_value}"]\n'
                f'[mcp_servers.example.env]\nEXAMPLE_SETTING = "{env_value}"\n',
                encoding="utf-8",
            )
            mux_args = ("mux", "--state-dir", base)
            outputs = [
                run_cli("doctor", "--config", config, "--json"),
                run_cli(*mux_args, "enable", "example", "--config", config, "--json"),
                run_cli(*mux_args, "enable", "example", "--config", config, "--apply", "--json"),
            ]
            reg = load_registry(base)
            self.assertNotIn(env_value, registry_path(base).read_text(encoding="utf-8"))
            backend = SharedMcpBackend("example", reg["example"])
            self.assertEqual(backend._build_launch_command()[1]["EXAMPLE_SETTING"], env_value)
            updated = "fixture-" + uuid4().hex
            config.write_text(config.read_text(encoding="utf-8").replace(env_value, updated), encoding="utf-8")
            self.assertEqual(backend._build_launch_command()[1]["EXAMPLE_SETTING"], updated)
            outputs.extend([
                run_cli(*mux_args, "disable", "example", "--config", config),
                run_cli(*mux_args, "disable", "example", "--config", config, "--apply", "--json"),
            ])
            for output in outputs:
                for private in (argv_value, env_value, updated, str(base)):
                    self.assertNotIn(private, output)
            restored = load_config(config)["mcp_servers"]["example"]
            self.assertEqual(restored["args"], ["worker.js", argv_value])
            self.assertEqual(restored["env"]["EXAMPLE_SETTING"], updated)
            backups = list(base.glob("config.toml.cmg-backup-*"))
            self.assertEqual(len(backups), 2)
            if os.name == "posix":
                for path in [registry_path(base), *backups]:
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_legacy_registry_entries_still_supply_the_launch_environment(self):
        backend = SharedMcpBackend("example", {"command": "node", "args": [], "env": {"EXAMPLE_SETTING": "value"}})
        self.assertEqual(backend._build_launch_command()[1]["EXAMPLE_SETTING"], "value")

    def test_watcher_only_enables_termination_when_requested(self):
        parser = cli.build_parser()
        for subcommand in ("start", "run", "once"):
            self.assertFalse(parser.parse_args(["watch", subcommand]).apply)
            self.assertTrue(parser.parse_args(["watch", subcommand, "--apply"]).apply)
        self.assertFalse(parser.parse_args(["watch", "run", "--dry-run"]).apply)
        for apply in (False, True):
            with self.subTest(apply=apply), patch.object(watch, "watch_status", return_value={}), \
                 patch.object(watch.subprocess, "Popen") as spawn, patch.object(watch.time, "sleep"):
                watch.start_watch_background(ROOT / "scripts/codex_memory_guard.py", auto_reap=apply)
                self.assertEqual("--apply" in spawn.call_args.args[0], apply)
