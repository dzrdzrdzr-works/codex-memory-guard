"""Codex process tree analyzer and MCP wave classifier."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from .process_tree import ProcessInfo, SystemMemoryInfo, build_children_map, collect_subtree_postorder


# Core Codex/system process names that must NEVER be reaped automatically.
PROTECTED_PROCESS_NAMES: Set[str] = {
    "chatgpt.exe",
    "chatgpt",
    "codex.exe",
    "codex",
    "node_repl.exe",
    "node_repl",
    "codex-code-mode-host.exe",
    "codex-code-mode-host",
    "codex-computer-use-swift.exe",
    "codex-computer-use-swift",
    "codex-command-runner.exe",
    "codex-windows-sandbox-setup.exe",
    "ssh.exe",
    "ssh",
    "adb.exe",
    "adb",
    "git.exe",
    "git",
}

# Command-line substrings that mark a process as protected/essential.
PROTECTED_CMD_PATTERNS = (
    "launch_codex_app_tools_mcp",
    "codex_memory_guard.py",
    "cmg.mux",
    "mux daemon",
    "node_repl",
    "codex-code-mode-host",
    "codex-computer-use",
)

# Heuristics that identify a direct child of codex app-server as an MCP server or wrapper.
MCP_CMD_PATTERNS = (
    re.compile(r"@playwright/mcp|playwright-mcp", re.IGNORECASE),
    re.compile(r"@upstash/context7-mcp|context7-mcp", re.IGNORECASE),
    re.compile(r"codex-security", re.IGNORECASE),
    re.compile(r"\bmcp\b", re.IGNORECASE),
    re.compile(r"[-_/\\]mcp(?:[-_.\s]|$)", re.IGNORECASE),
    re.compile(r"npx(?:\.cmd)?\b", re.IGNORECASE),
    re.compile(r"uvx(?:\.exe)?\b", re.IGNORECASE),
)


@dataclass
class McpWave:
    mcp_key: str
    root_pid: int
    parent_pid: int
    root_name: str
    command_line: str
    creation_ts: float
    pids: List[int]
    private_ws_bytes: int
    working_set_bytes: int
    commit_bytes: int
    total_cpu_seconds: float
    handles: int
    uses_npx_wrapper: bool
    is_protected: bool = False
    protected_reason: str = ""

    @property
    def private_ws_mb(self) -> float:
        return round(self.private_ws_bytes / (1024 * 1024), 1)

    @property
    def working_set_mb(self) -> float:
        return round(self.working_set_bytes / (1024 * 1024), 1)

    @property
    def commit_mb(self) -> float:
        return round(self.commit_bytes / (1024 * 1024), 1)

    def to_dict(self) -> dict:
        return {
            "mcp_key": self.mcp_key,
            "root_pid": self.root_pid,
            "parent_pid": self.parent_pid,
            "root_name": self.root_name,
            "creation_ts": self.creation_ts,
            "process_count": len(self.pids),
            "pids": self.pids,
            "private_ws_mb": self.private_ws_mb,
            "working_set_mb": self.working_set_mb,
            "commit_mb": self.commit_mb,
            "total_cpu_seconds": round(self.total_cpu_seconds, 2),
            "handles": self.handles,
            "uses_npx_wrapper": self.uses_npx_wrapper,
            "is_protected": self.is_protected,
            "protected_reason": self.protected_reason,
        }


@dataclass
class CodexAuditReport:
    system: SystemMemoryInfo
    codex_root_pids: List[int]
    app_server_pids: List[int]
    tree_processes: List[ProcessInfo]
    frontend_processes: List[ProcessInfo]
    app_server_processes: List[ProcessInfo]
    mcp_waves: List[McpWave]
    warnings: List[str] = field(default_factory=list)

    @property
    def total_private_ws_bytes(self) -> int:
        return sum(p.private_ws_bytes for p in self.tree_processes)

    @property
    def total_working_set_bytes(self) -> int:
        return sum(p.working_set_bytes for p in self.tree_processes)

    @property
    def total_commit_bytes(self) -> int:
        return sum(p.commit_bytes for p in self.tree_processes)

    @property
    def total_handles(self) -> int:
        return sum(p.handles for p in self.tree_processes)

    @property
    def total_threads(self) -> int:
        return sum(p.threads for p in self.tree_processes)

    def waves_by_key(self) -> Dict[str, List[McpWave]]:
        grouped: Dict[str, List[McpWave]] = {}
        for w in self.mcp_waves:
            grouped.setdefault(w.mcp_key, []).append(w)
        for k in grouped:
            grouped[k].sort(key=lambda w: w.creation_ts, reverse=True)
        return grouped

    def to_dict(self) -> dict:
        gb = 1024 ** 3
        by_name: Dict[str, dict] = {}
        for p in self.tree_processes:
            entry = by_name.setdefault(
                p.name,
                {"name": p.name, "count": 0, "private_ws_bytes": 0, "working_set_bytes": 0, "commit_bytes": 0, "handles": 0},
            )
            entry["count"] += 1
            entry["private_ws_bytes"] += p.private_ws_bytes
            entry["working_set_bytes"] += p.working_set_bytes
            entry["commit_bytes"] += p.commit_bytes
            entry["handles"] += p.handles

        by_name_list = sorted(by_name.values(), key=lambda x: x["private_ws_bytes"], reverse=True)
        for e in by_name_list:
            e["private_ws_mb"] = round(e.pop("private_ws_bytes") / (1024 * 1024), 1)
            e["working_set_mb"] = round(e.pop("working_set_bytes") / (1024 * 1024), 1)
            e["commit_mb"] = round(e.pop("commit_bytes") / (1024 * 1024), 1)

        renderers = sorted(
            [p for p in self.frontend_processes if "--type=renderer" in p.command_line],
            key=lambda p: p.private_ws_bytes,
            reverse=True,
        )
        grouped_waves = self.waves_by_key()
        duplicate_wave_count = sum(max(0, len(ws) - 1) for ws in grouped_waves.values())
        duplicate_mcp_mb = round(
            sum(w.private_ws_bytes for ws in grouped_waves.values() for w in ws[1:]) / (1024 * 1024),
            1,
        )

        return {
            "system": self.system.to_dict(),
            "codex_tree": {
                "process_count": len(self.tree_processes),
                "private_ws_gb": round(self.total_private_ws_bytes / gb, 2),
                "working_set_gb": round(self.total_working_set_bytes / gb, 2),
                "commit_gb": round(self.total_commit_bytes / gb, 2),
                "handles": self.total_handles,
                "threads": self.total_threads,
                "by_process_name": by_name_list,
            },
            "frontend": {
                "total_processes": len(self.frontend_processes),
                "renderer_count": len(renderers),
                "private_ws_mb": round(sum(p.private_ws_bytes for p in self.frontend_processes) / (1024 * 1024), 1),
                "top_renderers": [
                    {"pid": p.pid, "private_ws_mb": p.private_ws_mb, "commit_mb": p.commit_mb, "creation_ts": p.creation_ts}
                    for p in renderers[:5]
                ],
            },
            "app_servers": [
                {
                    "pid": p.pid,
                    "ppid": p.ppid,
                    "private_ws_mb": p.private_ws_mb,
                    "working_set_mb": p.working_set_mb,
                    "commit_mb": p.commit_mb,
                    "handles": p.handles,
                    "threads": p.threads,
                    "creation_ts": p.creation_ts,
                }
                for p in sorted(self.app_server_processes, key=lambda x: x.private_ws_bytes, reverse=True)
            ],
            "mcp_summary": {
                "total_waves": len(self.mcp_waves),
                "unique_servers": len(grouped_waves),
                "duplicate_waves": duplicate_wave_count,
                "duplicate_private_ws_mb": duplicate_mcp_mb,
                "groups": {k: [w.to_dict() for w in ws] for k, ws in grouped_waves.items()},
            },
            "warnings": self.warnings,
        }


def is_codex_frontend(proc: ProcessInfo) -> bool:
    lname = proc.name.lower()
    lcmd = proc.command_line.lower()
    lexe = proc.executable_path.lower()
    if lname in ("chatgpt.exe", "chatgpt", "codex desktop", "codex.app"):
        if "openai.codex" in lcmd or "openai.codex" in lexe or "codex" in lcmd:
            return True
    return False


def is_codex_backend(proc: ProcessInfo) -> bool:
    return proc.name.lower() in ("codex.exe", "codex")


def is_protected_process(proc: ProcessInfo) -> Tuple[bool, str]:
    lname = proc.name.lower()
    if lname in PROTECTED_PROCESS_NAMES:
        return True, f"protected_binary:{lname}"
    lcmd = proc.command_line.lower()
    for pat in PROTECTED_CMD_PATTERNS:
        if pat.lower() in lcmd:
            return True, f"protected_cmd:{pat}"
    return False, ""


def derive_mcp_key(
    root_proc: ProcessInfo,
    subtree_procs: List[ProcessInfo],
    configured_servers: Optional[Dict[str, dict]] = None,
) -> Optional[str]:
    """Identify the canonical MCP server key for a child subtree under codex app-server."""
    combined_cmds = "\n".join(p.command_line for p in subtree_procs if p.command_line)
    lcombined = combined_cmds.lower()

    # 1. Exact match against user's configured [mcp_servers.<name>] entries
    if configured_servers:
        for srv_name, cfg in configured_servers.items():
            args = cfg.get("args") or []
            cmd = str(cfg.get("command") or "")
            # Match distinctive arguments first (e.g., package name or script path)
            distinctive_tokens = []
            for a in args:
                sa = str(a).strip().strip('"').strip("'")
                if not sa or sa in ("-y", "--yes", "mcp", "serve", "start"):
                    continue
                if len(sa) >= 5:
                    distinctive_tokens.append(sa.lower().replace("\\", "/"))
            norm_combined = lcombined.replace("\\", "/")
            if distinctive_tokens and any(tok in norm_combined for tok in distinctive_tokens):
                return srv_name
            # Fall back to a distinctive executable name.
            base_cmd = os.path.basename(cmd.replace("\\", "/")).lower()
            if base_cmd and base_cmd not in ("npx", "npx.cmd", "node", "node.exe", "python", "python.exe", "uvx", "cmd.exe"):
                if base_cmd in norm_combined or root_proc.name.lower() == base_cmd:
                    return srv_name

    # 2. Well-known / heuristic MCP identifiers
    m_pkg = re.search(r"(@[a-z0-9_.-]+/[a-z0-9_.-]+(?:mcp[a-z0-9_.-]*)?)", combined_cmds, re.IGNORECASE)
    if m_pkg:
        return m_pkg.group(1).lower()

    if "codex-security" in lcombined:
        return "codex-security"

    m_script = re.search(r"([a-z0-9_.-]*mcp[a-z0-9_.-]*)(?:\.(?:js|mjs|cjs|py|exe|cmd))?", combined_cmds, re.IGNORECASE)
    if m_script and m_script.group(1).lower() not in ("mcp", "mcp-launch-cwd"):
        return m_script.group(1).lower()

    # Check if command looks like an MCP invocation at all
    if any(p.search(combined_cmds) for p in MCP_CMD_PATTERNS):
        base = os.path.splitext(root_proc.name.lower())[0]
        return f"mcp:{base}"

    return None


def analyze_codex_tree(
    sys_info: SystemMemoryInfo,
    all_processes: List[ProcessInfo],
    configured_servers: Optional[Dict[str, dict]] = None,
    renderer_warn_mb: float = 1536.0,
    app_server_warn_mb: float = 768.0,
    tree_warn_mb: float = 4096.0,
) -> CodexAuditReport:
    """Analyze the entire Codex process tree and classify MCP server waves."""
    pmap: Dict[int, ProcessInfo] = {p.pid: p for p in all_processes}
    children_map = build_children_map(all_processes)

    # Seed with codex backends and Codex-associated ChatGPT frontends
    seed_pids: Set[int] = set()
    for p in all_processes:
        if is_codex_backend(p) or is_codex_frontend(p):
            seed_pids.add(p.pid)

    # Walk upward from codex backends to include owning ChatGPT main process if not matched by path
    for pid in list(seed_pids):
        cur = pmap.get(pid)
        for _ in range(4):
            if not cur or cur.ppid not in pmap:
                break
            parent = pmap[cur.ppid]
            if parent.name.lower() in ("chatgpt.exe", "chatgpt"):
                seed_pids.add(parent.pid)
                cur = parent
            else:
                break

    # BFS downward to collect all descendants
    tree_pids: Set[int] = set(seed_pids)
    queue = list(seed_pids)
    while queue:
        cur_pid = queue.pop(0)
        for child_pid in children_map.get(cur_pid, []):
            if child_pid not in tree_pids:
                tree_pids.add(child_pid)
                queue.append(child_pid)

    tree_procs = [pmap[pid] for pid in tree_pids if pid in pmap]
    frontend_procs = [p for p in tree_procs if p.name.lower() in ("chatgpt.exe", "chatgpt")]
    app_server_procs = [p for p in tree_procs if is_codex_backend(p)]
    app_server_pids = [p.pid for p in app_server_procs]

    # Identify roots (seeds whose parent is not in tree)
    root_pids = sorted(pid for pid in seed_pids if pmap[pid].ppid not in tree_pids)

    # Inspect direct children of codex.exe app-servers as candidate MCP waves
    mcp_waves: List[McpWave] = []
    seen_wave_pids: Set[int] = set()
    for srv in app_server_procs:
        for child_pid in children_map.get(srv.pid, []):
            if child_pid in seen_wave_pids or child_pid not in pmap:
                continue
            child = pmap[child_pid]
            if child.name.lower() == "conhost.exe":
                continue

            sub_pids = collect_subtree_postorder(child_pid, children_map)
            sub_procs = [pmap[i] for i in sub_pids if i in pmap]

            # Check if ANY process in the subtree is protected
            prot = False
            prot_reason = ""
            for sp in sub_procs:
                ok, reason = is_protected_process(sp)
                if ok:
                    prot = True
                    prot_reason = reason
                    break

            mcp_key = derive_mcp_key(child, sub_procs, configured_servers=configured_servers)
            if not mcp_key:
                continue

            # Never classify pure protected core processes as reapable MCP waves
            if prot and mcp_key in ("node_repl",):
                continue

            combined_cmd = " | ".join(sp.command_line for sp in sub_procs if sp.command_line)
            uses_npx = bool(re.search(r"\bnpx(?:\.cmd)?\b|\buvx(?:\.exe)?\b", combined_cmd, re.IGNORECASE))

            wave = McpWave(
                mcp_key=mcp_key,
                root_pid=child.pid,
                parent_pid=srv.pid,
                root_name=child.name,
                command_line=child.command_line,
                creation_ts=child.creation_ts,
                pids=sub_pids,
                private_ws_bytes=sum(sp.private_ws_bytes for sp in sub_procs),
                working_set_bytes=sum(sp.working_set_bytes for sp in sub_procs),
                commit_bytes=sum(sp.commit_bytes for sp in sub_procs),
                total_cpu_seconds=sum(sp.cpu_seconds for sp in sub_procs),
                handles=sum(sp.handles for sp in sub_procs),
                uses_npx_wrapper=uses_npx,
                is_protected=prot,
                protected_reason=prot_reason,
            )
            mcp_waves.append(wave)
            seen_wave_pids.update(sub_pids)

    report = CodexAuditReport(
        system=sys_info,
        codex_root_pids=root_pids,
        app_server_pids=app_server_pids,
        tree_processes=tree_procs,
        frontend_processes=frontend_procs,
        app_server_processes=app_server_procs,
        mcp_waves=mcp_waves,
    )

    # Populate actionable warnings
    grouped = report.waves_by_key()
    dup_waves = sum(max(0, len(ws) - 1) for ws in grouped.values())
    if dup_waves > 0:
        dup_mb = round(sum(w.private_ws_bytes for ws in grouped.values() for w in ws[1:]) / (1024 * 1024), 1)
        report.warnings.append(
            f"Detected {dup_waves} duplicate MCP wave(s) consuming ~{dup_mb} MB Private WS across {len(grouped)} MCP server type(s)."
        )

    npx_waves = [w for w in mcp_waves if w.uses_npx_wrapper]
    if npx_waves:
        report.warnings.append(
            f"{len(npx_waves)} MCP wave(s) use npx/uvx wrappers (adds extra cmd/node/conhost nesting on Windows). Run 'doctor' to optimize."
        )

    for p in frontend_procs:
        if "--type=renderer" in p.command_line and p.private_ws_mb >= renderer_warn_mb:
            report.warnings.append(
                f"Electron renderer PID {p.pid} is using {p.private_ws_mb} MB Private WS (threshold: {renderer_warn_mb} MB). Restart Codex when idle."
            )

    for p in app_server_procs:
        if p.private_ws_mb >= app_server_warn_mb:
            report.warnings.append(
                f"codex app-server PID {p.pid} is using {p.private_ws_mb} MB Private WS (threshold: {app_server_warn_mb} MB). Restart Codex when idle."
            )

    tree_mb = report.total_private_ws_bytes / (1024 * 1024)
    if tree_mb >= tree_warn_mb:
        report.warnings.append(
            f"Total Codex process tree uses {round(tree_mb / 1024, 2)} GB Private WS ({len(tree_procs)} processes)."
        )

    return report
