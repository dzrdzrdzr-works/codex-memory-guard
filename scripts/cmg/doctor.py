"""Codex config.toml optimizer: detects npx/uvx nesting, resolves direct Node entrypoints, and audits overlapping plugins."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .process_tree import IS_WINDOWS, _subprocess_creationflags
from .toml_edit import default_config_path, load_config, upsert_section_keys, write_config_safely


@dataclass
class McpOptimizationItem:
    server_name: str
    current_command: str
    current_args: List[str]
    issue: str  # "ok", "npx_wrapper", "uvx_wrapper", "mux_enabled", "http_remote"
    package_name: str = ""
    resolved_node: str = ""
    resolved_entrypoint: str = ""
    extra_args: List[str] = field(default_factory=list)
    recommendation: str = ""

    def to_dict(self) -> dict:
        return {
            "server_name": self.server_name,
            "issue": self.issue,
            "recommendation": self.recommendation,
        }


@dataclass
class DoctorReport:
    config_path: str
    mcp_items: List[McpOptimizationItem] = field(default_factory=list)
    enabled_plugins: List[str] = field(default_factory=list)
    plugin_warnings: List[str] = field(default_factory=list)
    applied_fixes: List[str] = field(default_factory=list)
    backup_path: str = ""

    def to_dict(self) -> dict:
        return {
            "mcp_servers": [i.to_dict() for i in self.mcp_items],
            "enabled_plugins_count": len(self.enabled_plugins),
            "enabled_plugins": self.enabled_plugins,
            "plugin_warnings": self.plugin_warnings,
            "applied_fixes": self.applied_fixes,
            "backup_created": bool(self.backup_path),
        }


def parse_npx_package_and_extra_args(args: List[str]) -> Tuple[str, List[str]]:
    """Extract the target npm package name and trailing CLI args from an npx args list."""
    pkg = ""
    extra: List[str] = []
    i = 0
    while i < len(args):
        tok = str(args[i])
        if not pkg:
            if tok in ("-y", "--yes", "-q", "--quiet", "--no-install"):
                i += 1
                continue
            if tok in ("-p", "--package") and i + 1 < len(args):
                pkg = str(args[i + 1])
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            pkg = tok
            i += 1
        else:
            extra.append(tok)
            i += 1
    return pkg, extra


def strip_npm_version(pkg_spec: str) -> str:
    """Convert '@playwright/mcp@latest' -> '@playwright/mcp', 'foo@1.2.3' -> 'foo'."""
    if not pkg_spec:
        return ""
    if pkg_spec.startswith("@"):
        idx = pkg_spec.find("@", 1)
        return pkg_spec[:idx] if idx != -1 else pkg_spec
    idx = pkg_spec.find("@")
    return pkg_spec[:idx] if idx != -1 else pkg_spec


def _candidate_node_modules_roots() -> List[Path]:
    """Locate global npm node_modules and existing npx cache node_modules directories."""
    roots: List[Path] = []
    # 1. Try `npm root -g`
    npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
    if npm_bin:
        try:
            res = subprocess.run(
                [npm_bin, "root", "-g"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=_subprocess_creationflags(),
            )
            if res.returncode == 0 and res.stdout.strip():
                p = Path(res.stdout.strip())
                if p.exists():
                    roots.append(p)
        except Exception:
            pass

    # 2. Common global locations + node sibling node_modules
    node_bin = shutil.which("node.exe") or shutil.which("node")
    if node_bin:
        node_dir = Path(node_bin).resolve().parent
        for rel in ("node_modules", "../lib/node_modules"):
            cand = (node_dir / rel).resolve()
            if cand.exists() and cand not in roots:
                roots.append(cand)

    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        if appdata:
            p = Path(appdata) / "npm" / "node_modules"
            if p.exists() and p not in roots:
                roots.append(p)
        local_appdata = os.environ.get("LOCALAPPDATA")
        if local_appdata:
            npx_cache = Path(local_appdata) / "npm-cache" / "_npx"
            if npx_cache.exists():
                # Sort newest cache entries first
                subdirs = sorted(
                    (d for d in npx_cache.iterdir() if d.is_dir()),
                    key=lambda d: d.stat().st_mtime,
                    reverse=True,
                )
                for sub in subdirs:
                    nm = sub / "node_modules"
                    if nm.exists():
                        roots.append(nm)
    else:
        npx_cache = Path.home() / ".npm" / "_npx"
        if npx_cache.exists():
            for sub in sorted((d for d in npx_cache.iterdir() if d.is_dir()), key=lambda d: d.stat().st_mtime, reverse=True):
                nm = sub / "node_modules"
                if nm.exists():
                    roots.append(nm)
    return roots


def resolve_npm_bin_entrypoint(
    pkg_spec: str,
    search_roots: Optional[List[Path]] = None,
) -> Optional[Path]:
    """Find the concrete JS CLI entrypoint for an npm package without spawning npx."""
    pkg_name = strip_npm_version(pkg_spec)
    if not pkg_name:
        return None
    roots = search_roots if search_roots is not None else _candidate_node_modules_roots()
    pkg_rel = Path(*pkg_name.split("/"))
    for root in roots:
        pkg_dir = root / pkg_rel
        pkg_json = pkg_dir / "package.json"
        if not pkg_json.exists():
            continue
        try:
            meta = json.loads(pkg_json.read_text(encoding="utf-8"))
        except Exception:
            continue
        bin_field = meta.get("bin")
        rel_entry: Optional[str] = None
        if isinstance(bin_field, str):
            rel_entry = bin_field
        elif isinstance(bin_field, dict) and bin_field:
            # Prefer bin matching short package name, else first entry
            short = pkg_name.split("/")[-1]
            rel_entry = bin_field.get(short) or next(iter(bin_field.values()))
        elif isinstance(meta.get("main"), str):
            rel_entry = meta["main"]

        if rel_entry:
            entry_path = (pkg_dir / rel_entry).resolve()
            if entry_path.exists():
                return entry_path
    return None


def install_npm_package_globally(pkg_spec: str) -> Tuple[bool, str]:
    npm_bin = shutil.which("npm.cmd") or shutil.which("npm")
    if not npm_bin:
        return False, "npm not found in PATH"
    res = subprocess.run(
        [npm_bin, "install", "-g", pkg_spec],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        creationflags=_subprocess_creationflags(),
    )
    if res.returncode == 0:
        return True, res.stdout.strip()
    return False, (res.stderr or res.stdout).strip()


def run_doctor(
    config_path: Optional[Path] = None,
    *,
    fix_npx: bool = False,
    install_global: bool = False,
    search_roots: Optional[List[Path]] = None,
    node_exe: Optional[str] = None,
) -> DoctorReport:
    """Audit ~/.codex/config.toml and optionally unwrap npx MCP launchers to direct node calls."""
    cfg_path = config_path or default_config_path()
    report = DoctorReport(config_path=str(cfg_path))
    if not cfg_path.exists():
        report.plugin_warnings.append("The selected configuration file does not exist.")
        return report

    cfg = load_config(cfg_path)
    mcp_servers = cfg.get("mcp_servers") or {}
    resolved_node = node_exe or shutil.which("node.exe") or shutil.which("node") or "node"
    norm_node = resolved_node.replace("\\", "/")

    pending_edits: List[Tuple[str, str, List[str]]] = []

    for name, scfg in sorted(mcp_servers.items()):
        if not isinstance(scfg, dict):
            continue
        if "url" in scfg and not scfg.get("command"):
            report.mcp_items.append(
                McpOptimizationItem(
                    server_name=name,
                    current_command="",
                    current_args=[],
                    issue="http_remote",
                    recommendation="Already using remote/HTTP transport (no local stdio duplication).",
                )
            )
            continue

        cmd = str(scfg.get("command") or "")
        args = [str(a) for a in (scfg.get("args") or [])]
        base_cmd = os.path.basename(cmd.replace("\\", "/")).lower()

        if any("mux" in a and "attach" in " ".join(args) for a in args) and any("codex_memory_guard" in a for a in args):
            report.mcp_items.append(
                McpOptimizationItem(
                    server_name=name,
                    current_command=cmd,
                    current_args=args,
                    issue="mux_enabled",
                    recommendation="Managed by codex-memory-guard singleton MCP multiplexer.",
                )
            )
            continue

        if base_cmd in ("npx", "npx.cmd"):
            pkg_spec, extra = parse_npx_package_and_extra_args(args)
            entry = resolve_npm_bin_entrypoint(pkg_spec, search_roots=search_roots)
            if not entry and fix_npx and install_global and pkg_spec:
                ok, _ = install_npm_package_globally(pkg_spec)
                if ok:
                    entry = resolve_npm_bin_entrypoint(pkg_spec, search_roots=search_roots)

            entry_str = str(entry).replace("\\", "/") if entry else ""
            if entry_str:
                rec = "A local package entry point is available. Use doctor --fix-npx to launch it directly."
                if fix_npx:
                    pending_edits.append((name, norm_node, [entry_str, *extra]))
            else:
                rec = "The configured npm package has no resolved local entry point."

            report.mcp_items.append(
                McpOptimizationItem(
                    server_name=name,
                    current_command=cmd,
                    current_args=args,
                    issue="npx_wrapper",
                    package_name=pkg_spec,
                    resolved_node=norm_node,
                    resolved_entrypoint=entry_str,
                    extra_args=extra,
                    recommendation=rec,
                )
            )
        elif base_cmd in ("uvx", "uvx.exe"):
            report.mcp_items.append(
                McpOptimizationItem(
                    server_name=name,
                    current_command=cmd,
                    current_args=args,
                    issue="uvx_wrapper",
                    recommendation="Consider installing this Python MCP into a dedicated venv and invoking its binary directly (or wrap with `mux enable`).",
                )
            )
        else:
            if name.lower() in ("node_repl", "cua_repl", "artifact_session"):
                rec = "Codex built-in runtime (managed by Codex; leave as-is)."
            else:
                rec = "Direct launcher (no npx nesting). Consider `mux enable " + name + "` if Codex spawns multiple copies."
            report.mcp_items.append(
                McpOptimizationItem(
                    server_name=name,
                    current_command=cmd,
                    current_args=args,
                    issue="ok",
                    recommendation=rec,
                )
            )

    # Audit enabled plugins for overlap / heavy baseline
    plugins_cfg = cfg.get("plugins") or {}
    for pname, pval in sorted(plugins_cfg.items()):
        if isinstance(pval, dict) and pval.get("enabled") is True:
            report.enabled_plugins.append(pname)

    short_plugins = {p.split("@")[0].lower() for p in report.enabled_plugins}
    browser_stack = sorted(short_plugins & {"browser", "chrome", "computer-use", "unified-computer-use"})
    has_playwright_mcp = any("playwright" in k.lower() for k in mcp_servers)
    if len(browser_stack) >= 3 or (len(browser_stack) >= 2 and has_playwright_mcp):
        extra_note = " + playwright MCP" if has_playwright_mcp else ""
        report.plugin_warnings.append(
            f"Overlapping browser/UI automation stack enabled ({', '.join(browser_stack)}{extra_note}). Disabling unused ones cuts baseline renderers and node_repl processes."
        )
    if len(report.enabled_plugins) >= 10:
        report.plugin_warnings.append(
            f"{len(report.enabled_plugins)} plugins enabled simultaneously; each enabled plugin increases baseline prompt/runtime overhead."
        )

    # Apply surgical config.toml fixes if requested
    if fix_npx and pending_edits:
        text = cfg_path.read_text(encoding="utf-8")
        for srv_name, new_cmd, new_args in pending_edits:
            text = upsert_section_keys(text, ["mcp_servers", srv_name], {"command": new_cmd, "args": new_args})
            report.applied_fixes.append(f"Changed {srv_name} to launch Node directly.")
        bak = write_config_safely(cfg_path, text, create_backup=True)
        if bak:
            report.backup_path = str(bak)

    return report
