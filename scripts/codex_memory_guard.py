#!/usr/bin/env python3
"""Codex Memory Guard CLI entrypoint.

Commands:
  audit      Inspect system RAM and the full Codex process tree (frontend, app-server, MCP waves).
  reap       Safely reclaim stale duplicate MCP waves (defaults to --dry-run unless --apply is passed).
  doctor     Audit ~/.codex/config.toml for npx/uvx wrapper nesting and overlapping plugins (optional --fix-npx).
  mux        Singleton local MCP multiplexer (daemon / attach / enable / disable / status / stop).
  watch      Lightweight background guardian (once / run / start / stop / status).
  install    Install & enable codex-memory-guard as a native Codex @personal plugin.
  uninstall  Cleanly remove the Codex plugin registration and cached files.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cmg import __version__
from cmg.analyzer import analyze_codex_tree
from cmg.doctor import run_doctor
from cmg.installer import install_plugin, uninstall_plugin
from cmg.mux import (
    McpMuxDaemon,
    attach_stdio_bridge,
    mux_disable_servers,
    mux_enable_servers,
    mux_status,
    mux_stop,
)
from cmg.process_tree import take_snapshot
from cmg.reaper import plan_and_reap
from cmg.toml_edit import default_config_path, load_config
from cmg.watch import (
    run_watch_cycle,
    run_watch_loop,
    start_watch_background,
    stop_watch_background,
    watch_status,
)


def _configure_stdio_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_json(data: dict) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _fmt_ts(ts: float) -> str:
    if not ts:
        return "unknown"
    return datetime.fromtimestamp(ts).strftime("%m/%d %H:%M:%S")


def cmd_audit(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else default_config_path()
    cfg = load_config(cfg_path)
    configured_mcp = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else None

    sys_info, procs = take_snapshot()
    report = analyze_codex_tree(
        sys_info,
        procs,
        configured_servers=configured_mcp,
        renderer_warn_mb=args.renderer_warn_mb,
        app_server_warn_mb=args.app_server_warn_mb,
        tree_warn_mb=args.tree_warn_mb,
    )
    data = report.to_dict()
    if args.share:
        tree = data["codex_tree"]
        servers = data["mcp_summary"]
        _print_json({
            "version": __version__,
            "codex_tree": {key: tree[key] for key in ("process_count", "private_ws_gb", "working_set_gb", "commit_gb")},
            "mcp_summary": {key: servers[key] for key in ("total_waves", "unique_servers", "duplicate_waves", "duplicate_private_ws_mb")},
        })
        return 0
    if args.json:
        _print_json(data)
        return 0

    s = data["system"]
    ct = data["codex_tree"]
    fe = data["frontend"]
    ms = data["mcp_summary"]

    print(f"=== Codex Memory Guard v{__version__} - Audit ===")
    print(
        f"System RAM : {s['used_gb']} / {s['total_gb']} GB ({s['used_percent']}%) | "
        f"Available: {s['available_gb']} GB | Commit: {s['committed_gb']} / {s['commit_limit_gb']} GB | "
        f"Uptime: {s['uptime_hours']}h"
    )
    print(
        f"Codex Tree : {ct['process_count']} procs | Private WS: {ct['private_ws_gb']} GB | "
        f"Working Set: {ct['working_set_gb']} GB | Commit: {ct['commit_gb']} GB | "
        f"Handles: {ct['handles']} | Threads: {ct['threads']}"
    )
    print("")
    print("Breakdown by process name:")
    for item in ct["by_process_name"][:12]:
        print(
            f"  {item['name']:<28} x{item['count']:<3}  "
            f"PrivWS={item['private_ws_mb']:>7.1f} MB  WS={item['working_set_mb']:>7.1f} MB  Commit={item['commit_mb']:>7.1f} MB"
        )

    if fe["top_renderers"]:
        print("")
        print(f"Top Electron Renderers ({fe['renderer_count']} total):")
        for r in fe["top_renderers"]:
            print(f"  PID={r['pid']:<6} PrivWS={r['private_ws_mb']:>7.1f} MB  Commit={r['commit_mb']:>7.1f} MB  Since={_fmt_ts(r['creation_ts'])}")

    if data["app_servers"]:
        print("")
        print("Codex Backend (app-server / exec-server):")
        for srv in data["app_servers"]:
            print(f"  PID={srv['pid']:<6} PrivWS={srv['private_ws_mb']:>7.1f} MB  Commit={srv['commit_mb']:>7.1f} MB  Since={_fmt_ts(srv['creation_ts'])}")

    print("")
    print(
        f"MCP Waves  : {ms['total_waves']} wave(s) across {ms['unique_servers']} server(s) | "
        f"Duplicates: {ms['duplicate_waves']} (~{ms['duplicate_private_ws_mb']} MB Private WS)"
    )
    for key, waves in ms["groups"].items():
        npx_tag = " [npx]" if any(w["uses_npx_wrapper"] for w in waves) else ""
        print(f"  * {key}{npx_tag}: {len(waves)} wave(s)")
        for idx, w in enumerate(waves):
            badge = "LATEST" if idx == 0 else "DUP   "
            if w["is_protected"]:
                badge = "LOCKED"
            print(
                f"      [{badge}] root={w['root_pid']:<6} procs={w['process_count']:<2} "
                f"PrivWS={w['private_ws_mb']:>6.1f} MB  Since={_fmt_ts(w['creation_ts'])}"
            )

    if data["warnings"]:
        print("")
        print("Warnings:")
        for w in data["warnings"]:
            print(f"  [!] {w}")
    return 0


def cmd_reap(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else default_config_path()
    cfg = load_config(cfg_path)
    configured_mcp = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else None

    sys_info, procs = take_snapshot()
    report = analyze_codex_tree(sys_info, procs, configured_servers=configured_mcp)
    res = plan_and_reap(
        report,
        apply=args.apply,
        keep_latest=args.keep_latest,
        min_age_sec=args.min_age,
        cpu_sample_sec=args.cpu_sample_sec,
        only_servers=args.servers or None,
    )
    data = res.to_dict()
    if args.json:
        _print_json(data)
        return 0

    mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to execute)"
    sm = data["summary"]
    print(f"=== Codex Memory Guard - Reap [{mode}] ===")
    print(
        f"Waves inspected: {sm['waves_inspected']} | Reapable: {sm['waves_reapable']} | "
        f"Procs targeted: {sm['processes_targeted']} | Procs stopped: {sm['processes_stopped']}"
    )
    print(
        f"Estimated reclaim: ~{sm['estimated_freed_private_ws_mb']} MB Private WS / "
        f"~{sm['estimated_freed_commit_mb']} MB Commit"
    )
    for d in data["decisions"]:
        print(
            f"  [{d['action']:<15}] {d['mcp_key']:<22} root={d['root_pid']:<6} "
            f"procs={d['process_count']:<2} PrivWS={d['private_ws_mb']:>6.1f} MB  ({d['reason']})"
        )
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config) if args.config else default_config_path()
    rep = run_doctor(
        cfg_path,
        fix_npx=args.fix_npx,
        install_global=args.install_global,
    )
    data = rep.to_dict()
    if args.json:
        _print_json(data)
        return 0

    print("=== Codex Memory Guard - Config Doctor ===")
    for item in data["mcp_servers"]:
        print(f"  [{item['issue']:<11}] {item['server_name']:<20} -> {item['recommendation']}")
    if data["plugin_warnings"]:
        print("")
        print("Plugin Warnings:")
        for w in data["plugin_warnings"]:
            print(f"  [!] {w}")
    if data["applied_fixes"]:
        print("")
        print("Applied Fixes:")
        for f in data["applied_fixes"]:
            print(f"  [+] {f}")
        if data["backup_created"]:
            print("  A backup was saved alongside the configuration file.")
    return 0


def cmd_mux(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else None
    script_path = Path(__file__).resolve()

    if args.mux_cmd == "daemon":
        daemon = McpMuxDaemon(state_dir=state_dir, port=args.port, idle_timeout_sec=args.idle_timeout)
        daemon.start()
        daemon.serve_forever()
        return 0

    if args.mux_cmd == "attach":
        return attach_stdio_bridge(
            args.server,
            script_path=script_path,
            state_dir=state_dir,
            idle_timeout_sec=args.idle_timeout,
        )

    if args.mux_cmd == "enable":
        cfg_path = Path(args.config) if args.config else default_config_path()
        res = mux_enable_servers(
            args.servers,
            script_path=script_path,
            config_path=cfg_path,
            state_dir=state_dir,
            apply=args.apply,
        )
        if args.json:
            _print_json(res)
            return 0
        mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to modify config.toml)"
        print(f"=== MCP Singleton Multiplexer - Enable [{mode}] ===")
        for p in res["planned_or_applied"]:
            print(f"  [+] {p['server']}: route through the local multiplexer")
        for s in res["skipped"]:
            print(f"  [-] {s['server']}: skipped ({s['reason']})")
        if res["backup_created"]:
            print("  A backup was saved alongside the configuration file.")
        return 0

    if args.mux_cmd == "disable":
        cfg_path = Path(args.config) if args.config else default_config_path()
        res = mux_disable_servers(
            args.servers,
            config_path=cfg_path,
            state_dir=state_dir,
            apply=args.apply,
        )
        if args.json:
            _print_json(res)
            return 0
        mode = "APPLY" if args.apply else "DRY-RUN (pass --apply to restore config.toml)"
        print(f"=== MCP Singleton Multiplexer - Disable [{mode}] ===")
        for r in res["restored"]:
            print(f"  [+] {r['server']}: restore the original launcher")
        for s in res["skipped"]:
            print(f"  [-] {s['server']}: skipped ({s['reason']})")
        if res["backup_created"]:
            print("  A backup was saved alongside the configuration file.")
        return 0

    if args.mux_cmd == "status":
        st = mux_status(state_dir=state_dir)
        if args.json:
            _print_json(st)
            return 0
        print("=== MCP Singleton Multiplexer - Status ===")
        running = bool(st.get("pid"))
        print(f"Daemon Running : {running} (PID={st.get('pid')}, Port={st.get('port')})")
        print(f"Registered     : {', '.join(st.get('registered_servers') or []) or '(none)'}")
        for b in st.get("backends") or []:
            print(
                f"  * {b['server']:<18} running={b['running']} pid={b['pid']} "
                f"clients={b['attached_clients']} init_cached={b['initialized_cached']} idle={b['idle_seconds']}s"
            )
        return 0

    if args.mux_cmd == "stop":
        res = mux_stop(state_dir=state_dir)
        if args.json:
            _print_json(res)
        else:
            print(f"Mux daemon stop: {res}")
        return 0

    return 1


def cmd_watch(args: argparse.Namespace) -> int:
    state_dir = Path(args.state_dir) if args.state_dir else None
    script_path = Path(__file__).resolve()

    if args.watch_cmd == "once":
        res = run_watch_cycle(
            state_dir=state_dir,
            keep_latest=args.keep_latest,
            min_age_sec=args.min_age,
            auto_reap=args.apply,
            notify=not args.no_notify,
        )
        _print_json(res)
        return 0

    if args.watch_cmd == "run":
        return run_watch_loop(
            state_dir=state_dir,
            interval_sec=args.interval,
            keep_latest=args.keep_latest,
            min_age_sec=args.min_age,
            auto_reap=args.apply,
            notify=not args.no_notify,
        )

    if args.watch_cmd == "start":
        res = start_watch_background(
            script_path,
            state_dir=state_dir,
            interval_sec=args.interval,
            min_age_sec=args.min_age,
            keep_latest=args.keep_latest,
            auto_reap=args.apply,
            notify=not args.no_notify,
        )
        if args.json:
            _print_json(res)
        else:
            print(f"Watchdog start: {res}")
        return 0

    if args.watch_cmd == "stop":
        res = stop_watch_background(state_dir=state_dir)
        if args.json:
            _print_json(res)
        else:
            print(f"Watchdog stop: {res}")
        return 0

    if args.watch_cmd == "status":
        st = watch_status(state_dir=state_dir)
        if args.json:
            _print_json(st)
        else:
            print(f"Watchdog Running: {st['running']} (PID={st['pid']})")
            print(f"Status File     : {st['status_file']}")
            print(f"Log File        : {st['log_file']}")
            if st["last_cycle"]:
                lc = st["last_cycle"]
                print(
                    f"Last Cycle      : {lc['timestamp']} | Codex={lc['codex_tree_gb']} GB "
                    f"({lc['codex_process_count']} procs) | Reaped={lc['reap']['processes_stopped']}"
                )
        return 0

    return 1


def cmd_install(args: argparse.Namespace) -> int:
    res = install_plugin(PLUGIN_ROOT, enable_in_config=not args.no_enable)
    if args.json:
        _print_json(res)
    else:
        print(f"Installed {res['plugin']} v{res['version']}")
        print(f"  Agents plugin dir : {res['agents_plugin_dir']}")
        print(f"  Codex cache dir   : {res['codex_cache_dir']}")
        print(f"  Marketplace file  : {res['marketplace_file']}")
        print(f"  Config updated    : {res['config_path']} (enabled={res['enabled_in_config']})")
        if res["config_backup"]:
            print(f"  Config backup     : {res['config_backup']}")
    return 0


def cmd_uninstall(args: argparse.Namespace) -> int:
    res = uninstall_plugin()
    if args.json:
        _print_json(res)
    else:
        print(f"Uninstalled {res['plugin']}: {res}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-memory-guard",
        description="Zero-dependency Codex memory auditor, stale MCP reaper, config optimizer, singleton MCP mux, and watchdog.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    # audit
    p_audit = sub.add_parser("audit", help="Inspect system RAM and the full Codex process tree")
    p_audit.add_argument("--config", help="Path to Codex config.toml")
    p_audit.add_argument("--renderer-warn-mb", type=float, default=1536.0)
    p_audit.add_argument("--app-server-warn-mb", type=float, default=768.0)
    p_audit.add_argument("--tree-warn-mb", type=float, default=4096.0)
    p_audit.add_argument("--json", action="store_true", help="Output JSON")
    p_audit.add_argument("--share", action="store_true", help="Print aggregate JSON without process, server or machine identifiers")
    p_audit.set_defaults(func=cmd_audit)

    # reap
    p_reap = sub.add_parser("reap", help="Safely reap stale duplicate MCP waves (defaults to dry-run)")
    p_reap.add_argument("--config", help="Path to Codex config.toml")
    p_reap.add_argument("--apply", action="store_true", help="Actually terminate stale duplicate MCP waves")
    p_reap.add_argument("--keep-latest", type=int, default=1, help="Keep newest N waves per MCP server (default: 1)")
    p_reap.add_argument("--min-age", type=float, default=600.0, help="Only reap waves older than N seconds (default: 600)")
    p_reap.add_argument("--cpu-sample-sec", type=float, default=1.5, help="Live CPU guard sample window in seconds (default: 1.5)")
    p_reap.add_argument("--servers", nargs="*", help="Limit reaping to specific MCP server keys")
    p_reap.add_argument("--json", action="store_true", help="Output JSON")
    p_reap.set_defaults(func=cmd_reap)

    # doctor
    p_doc = sub.add_parser("doctor", help="Audit ~/.codex/config.toml for npx/uvx wrappers and overlapping plugins")
    p_doc.add_argument("--config", help="Path to Codex config.toml")
    p_doc.add_argument("--fix-npx", action="store_true", help="Surgically rewrite npx MCP servers to direct node calls")
    p_doc.add_argument("--install-global", action="store_true", help="Run npm install -g if package is not yet cached locally")
    p_doc.add_argument("--json", action="store_true", help="Output JSON")
    p_doc.set_defaults(func=cmd_doctor)

    # mux
    p_mux = sub.add_parser("mux", help="Singleton local JSON-RPC 2.0 MCP multiplexer")
    p_mux.add_argument("--state-dir", help="Custom state directory")
    mux_sub = p_mux.add_subparsers(dest="mux_cmd", required=True)

    p_md = mux_sub.add_parser("daemon", help="Run mux daemon in foreground")
    p_md.add_argument("--port", type=int, default=0)
    p_md.add_argument("--idle-timeout", type=float, default=600.0)
    p_md.set_defaults(func=cmd_mux)

    p_ma = mux_sub.add_parser("attach", help="Stdio bridge invoked by Codex for a mux-enabled MCP server")
    p_ma.add_argument("server", help="MCP server name in mux registry")
    p_ma.add_argument("--idle-timeout", type=float, default=600.0)
    p_ma.add_argument("--state-dir", default=argparse.SUPPRESS, help="Custom state directory")
    p_ma.set_defaults(func=cmd_mux)

    p_me = mux_sub.add_parser("enable", help="Wrap MCP server(s) in config.toml behind the singleton mux")
    p_me.add_argument("servers", nargs="+", help="MCP server name(s) from [mcp_servers.*]")
    p_me.add_argument("--config", help="Path to Codex config.toml")
    p_me.add_argument("--apply", action="store_true", help="Write changes to config.toml (creates backup)")
    p_me.add_argument("--json", action="store_true")
    p_me.set_defaults(func=cmd_mux)

    p_mdis = mux_sub.add_parser("disable", help="Restore mux-wrapped MCP server(s) back to original config.toml")
    p_mdis.add_argument("servers", nargs="*", help="Server name(s) to restore (omit for all)")
    p_mdis.add_argument("--config", help="Path to Codex config.toml")
    p_mdis.add_argument("--apply", action="store_true", help="Write restored config to config.toml")
    p_mdis.add_argument("--json", action="store_true")
    p_mdis.set_defaults(func=cmd_mux)

    p_ms = mux_sub.add_parser("status", help="Show mux daemon and shared backend status")
    p_ms.add_argument("--json", action="store_true")
    p_ms.set_defaults(func=cmd_mux)

    p_mst = mux_sub.add_parser("stop", help="Stop the mux daemon and all shared backends")
    p_mst.add_argument("--json", action="store_true")
    p_mst.set_defaults(func=cmd_mux)

    # watch
    p_watch = sub.add_parser("watch", help="Lightweight background guardian for stale MCP waves & memory alerts")
    p_watch.add_argument("--state-dir", help="Custom state directory")
    w_sub = p_watch.add_subparsers(dest="watch_cmd", required=True)

    p_wo = w_sub.add_parser("once", help="Run a single watchdog cycle and print JSON")
    p_wo.add_argument("--apply", action="store_true", help="Reap stale duplicate MCP waves during cycle")
    p_wo.add_argument("--keep-latest", type=int, default=1)
    p_wo.add_argument("--min-age", type=float, default=600.0)
    p_wo.add_argument("--no-notify", action="store_true")
    p_wo.set_defaults(func=cmd_watch)

    p_wr = w_sub.add_parser("run", help="Run continuous watchdog loop in foreground")
    p_wr.add_argument("--interval", type=float, default=180.0)
    p_wr.add_argument("--keep-latest", type=int, default=1)
    p_wr.add_argument("--min-age", type=float, default=600.0)
    watch_mode = p_wr.add_mutually_exclusive_group()
    watch_mode.add_argument("--apply", action="store_true", help="Allow the watcher to terminate eligible processes")
    watch_mode.add_argument("--dry-run", action="store_true", help="Preview only (default)")
    p_wr.add_argument("--no-notify", action="store_true")
    p_wr.add_argument("--state-dir", default=argparse.SUPPRESS, help="Custom state directory")
    p_wr.set_defaults(func=cmd_watch)

    p_ws = w_sub.add_parser("start", help="Start detached background watchdog (uses pythonw on Windows)")
    p_ws.add_argument("--interval", type=int, default=180)
    p_ws.add_argument("--keep-latest", type=int, default=1)
    p_ws.add_argument("--min-age", type=int, default=600)
    p_ws.add_argument("--apply", action="store_true", help="Allow the background watcher to terminate eligible processes")
    p_ws.add_argument("--no-notify", action="store_true")
    p_ws.add_argument("--json", action="store_true")
    p_ws.set_defaults(func=cmd_watch)

    p_wst = w_sub.add_parser("stop", help="Stop background watchdog")
    p_wst.add_argument("--json", action="store_true")
    p_wst.set_defaults(func=cmd_watch)

    p_wstat = w_sub.add_parser("status", help="Show background watchdog status")
    p_wstat.add_argument("--json", action="store_true")
    p_wstat.set_defaults(func=cmd_watch)

    # install / uninstall
    p_ins = sub.add_parser("install", help="Install & enable codex-memory-guard in ~/.agents/plugins and ~/.codex")
    p_ins.add_argument("--no-enable", action="store_true", help="Install files without enabling in config.toml")
    p_ins.add_argument("--json", action="store_true")
    p_ins.set_defaults(func=cmd_install)

    p_un = sub.add_parser("uninstall", help="Uninstall codex-memory-guard from Codex")
    p_un.add_argument("--json", action="store_true")
    p_un.set_defaults(func=cmd_uninstall)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
