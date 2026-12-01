"""Unit tests for surgical TOML editing, doctor npx unwrapping, and plugin installation."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from cmg import __version__
from cmg.doctor import parse_npx_package_and_extra_args, resolve_npm_bin_entrypoint, run_doctor
from cmg.installer import install_plugin, uninstall_plugin
from cmg.toml_edit import parse_toml, remove_section, upsert_section_keys


SAMPLE_CONFIG = """\
# Top comment must be preserved
model = "gpt-test"

[mcp_servers.context7]
command = "npx"
args = ["-y", "@upstash/context7-mcp"]
startup_timeout_sec = 30.0

[mcp_servers.playwright]
command = "npx"
args = [
  "-y",
  "@playwright/mcp@latest",
  "--headless"
]

[plugins."browser@openai-bundled"]
enabled = true

[plugins."chrome@openai-bundled"]
enabled = true

[plugins."computer-use@openai-bundled"]
enabled = true

[plugins."sample-plugin@personal"]
enabled = true
"""


class TestTomlDoctorAndInstaller(unittest.TestCase):
    def test_surgical_toml_edit_preserves_comments_and_multiline_arrays(self) -> None:
        updated = upsert_section_keys(
            SAMPLE_CONFIG,
            ["mcp_servers", "playwright"],
            {"command": "/example/bin/node", "args": ["/example/tools/cli.js", "--headless"]},
        )
        self.assertIn("# Top comment must be preserved", updated)
        parsed = parse_toml(updated)
        self.assertEqual(parsed["mcp_servers"]["playwright"]["command"], "/example/bin/node")
        self.assertEqual(parsed["mcp_servers"]["playwright"]["args"], ["/example/tools/cli.js", "--headless"])
        # Unrelated sections preserved intact
        self.assertEqual(parsed["mcp_servers"]["context7"]["command"], "npx")
        self.assertTrue(parsed["plugins"]["sample-plugin@personal"]["enabled"])

        # Add new plugin section then remove it cleanly
        added = upsert_section_keys(updated, ["plugins", "codex-memory-guard@personal"], {"enabled": True})
        self.assertTrue(parse_toml(added)["plugins"]["codex-memory-guard@personal"]["enabled"])
        removed = remove_section(added, ["plugins", "codex-memory-guard@personal"])
        self.assertNotIn("codex-memory-guard@personal", parse_toml(removed).get("plugins", {}))
        self.assertTrue(parse_toml(removed)["plugins"]["sample-plugin@personal"]["enabled"])

    def test_doctor_resolves_and_fixes_npx_wrappers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_path = base / "config.toml"
            cfg_path.write_text(SAMPLE_CONFIG, encoding="utf-8")

            # Create mock node_modules with @upstash/context7-mcp and @playwright/mcp
            nm = base / "node_modules"
            c7_dir = nm / "@upstash" / "context7-mcp"
            c7_dir.mkdir(parents=True)
            (c7_dir / "dist").mkdir()
            c7_entry = c7_dir / "dist" / "index.js"
            c7_entry.write_text("console.log('ok');\n", encoding="utf-8")
            (c7_dir / "package.json").write_text(
                json.dumps({"name": "@upstash/context7-mcp", "bin": {"context7-mcp": "dist/index.js"}}),
                encoding="utf-8",
            )

            pw_dir = nm / "@playwright" / "mcp"
            pw_dir.mkdir(parents=True)
            pw_entry = pw_dir / "cli.js"
            pw_entry.write_text("console.log('pw');\n", encoding="utf-8")
            (pw_dir / "package.json").write_text(
                json.dumps({"name": "@playwright/mcp", "bin": "cli.js"}),
                encoding="utf-8",
            )

            pkg, extra = parse_npx_package_and_extra_args(["-y", "@playwright/mcp@latest", "--headless"])
            self.assertEqual(pkg, "@playwright/mcp@latest")
            self.assertEqual(extra, ["--headless"])
            self.assertEqual(resolve_npm_bin_entrypoint(pkg, search_roots=[nm]), pw_entry.resolve())

            rep = run_doctor(cfg_path, fix_npx=True, search_roots=[nm], node_exe="/example/bin/node")
            self.assertEqual(len(rep.applied_fixes), 2)
            self.assertTrue(Path(rep.backup_path).exists())
            self.assertTrue(any("Overlapping browser" in w for w in rep.plugin_warnings))

            reloaded = parse_toml(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(reloaded["mcp_servers"]["context7"]["command"], "/example/bin/node")
            self.assertEqual(reloaded["mcp_servers"]["context7"]["args"], [str(c7_entry.resolve()).replace("\\", "/")])
            self.assertEqual(reloaded["mcp_servers"]["playwright"]["args"], [str(pw_entry.resolve()).replace("\\", "/"), "--headless"])

    def test_plugin_install_and_uninstall_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            agents_dir = base / ".agents" / "plugins"
            codex_dir = base / ".codex"
            agents_dir.mkdir(parents=True)
            codex_dir.mkdir(parents=True)

            # Seed existing marketplace with another plugin
            (agents_dir / "marketplace.json").write_text(
                json.dumps(
                    {
                        "name": "personal",
                        "interface": {"displayName": "Personal"},
                        "plugins": [{"name": "sample-plugin", "source": {"source": "local", "path": "./plugins/sample-plugin"}}],
                    }
                ),
                encoding="utf-8",
            )
            (codex_dir / "config.toml").write_text(SAMPLE_CONFIG, encoding="utf-8")

            ins = install_plugin(ROOT, agents_plugins_dir=agents_dir, codex_dir=codex_dir)
            self.assertTrue(ins["installed"])
            self.assertTrue((agents_dir / "plugins" / "codex-memory-guard" / ".codex-plugin" / "plugin.json").exists())
            self.assertTrue((codex_dir / "plugins" / "cache" / "personal" / "codex-memory-guard" / __version__ / "skills" / "codex-memory-guard" / "SKILL.md").exists())

            mp = json.loads((agents_dir / "marketplace.json").read_text(encoding="utf-8"))
            names = [p["name"] for p in mp["plugins"]]
            self.assertEqual(names, ["sample-plugin", "codex-memory-guard"])

            cfg = parse_toml((codex_dir / "config.toml").read_text(encoding="utf-8"))
            self.assertTrue(cfg["plugins"]["codex-memory-guard@personal"]["enabled"])
            self.assertTrue(cfg["plugins"]["sample-plugin@personal"]["enabled"])

            un = uninstall_plugin(agents_plugins_dir=agents_dir, codex_dir=codex_dir)
            self.assertTrue(un["uninstalled"])
            self.assertFalse((agents_dir / "plugins" / "codex-memory-guard").exists())
            mp2 = json.loads((agents_dir / "marketplace.json").read_text(encoding="utf-8"))
            self.assertEqual([p["name"] for p in mp2["plugins"]], ["sample-plugin"])
            cfg2 = parse_toml((codex_dir / "config.toml").read_text(encoding="utf-8"))
            self.assertNotIn("codex-memory-guard@personal", cfg2["plugins"])


if __name__ == "__main__":
    unittest.main()
