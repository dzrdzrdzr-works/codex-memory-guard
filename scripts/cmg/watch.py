"""Lightweight background watchdog for Codex Memory Guard.

- Enforces a single-instance PID lockfile.
- Periodically reaps stale duplicate MCP waves safely (without disrupting active Codex work).
- Monitors Electron renderer and codex app-server memory thresholds and emits non-disruptive alerts.
- Writes status JSON and rolling logs under ~/.codex/memory-guard/.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from . import DEFAULT_STATE_DIR_NAME
from .analyzer import analyze_codex_tree
from .process_tree import IS_WINDOWS, _powershell_exe, _subprocess_creationflags, sample_cpu_seconds, take_snapshot, terminate_pid
from .reaper import plan_and_reap
from .toml_edit import default_codex_dir, load_config


def default_watch_dir(state_dir: Optional[Path] = None) -> Path:
    return state_dir or (default_codex_dir() / DEFAULT_STATE_DIR_NAME)


def _pid_file(state_dir: Optional[Path] = None) -> Path:
    return default_watch_dir(state_dir) / "watch.pid"


def _status_file(state_dir: Optional[Path] = None) -> Path:
    return default_watch_dir(state_dir) / "watch-status.json"


def _log_file(state_dir: Optional[Path] = None) -> Path:
    return default_watch_dir(state_dir) / "watch.log"


def _append_log(line: str, state_dir: Optional[Path] = None, max_bytes: int = 1024 * 1024) -> None:
    lf = _log_file(state_dir)
    lf.parent.mkdir(parents=True, exist_ok=True)
    if lf.exists() and lf.stat().st_size > max_bytes:
        try:
            old = lf.with_suffix(".log.1")
            if old.exists():
                old.unlink()
            lf.rename(old)
        except OSError:
            pass
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(lf, "a", encoding="utf-8") as f:
        f.write(f"[{ts}] {line}\n")


def _send_windows_balloon(title: str, message: str) -> None:
    if not IS_WINDOWS:
        return
    t_esc = title.replace("'", "''")
    m_esc = message.replace("'", "''")
    script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$n = New-Object System.Windows.Forms.NotifyIcon; "
        "$n.Icon = [System.Drawing.SystemIcons]::Information; "
        "$n.BalloonTipTitle = '" + t_esc + "'; "
        "$n.BalloonTipText = '" + m_esc + "'; "
        "$n.Visible = $true; "
        "$n.ShowBalloonTip(5000); "
        "Start-Sleep -Seconds 6; "
        "$n.Dispose()"
    )
    try:
        subprocess.Popen(
            [_powershell_exe(), "-NoProfile", "-WindowStyle", "Hidden", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_subprocess_creationflags(),
        )
    except Exception:
        pass


def _is_pid_running(pid: int) -> bool:
    if pid <= 0:
        return False
    return pid in sample_cpu_seconds([pid])


def run_watch_cycle(
    *,
    state_dir: Optional[Path] = None,
    keep_latest: int = 1,
    min_age_sec: float = 600.0,
    auto_reap: bool = False,
    renderer_warn_mb: float = 1536.0,
    app_server_warn_mb: float = 768.0,
    tree_warn_mb: float = 4096.0,
    notify: bool = False,
    last_notify_ts: float = 0.0,
    notify_cooldown_sec: float = 7200.0,
) -> Dict[str, Any]:
    """Execute one watchdog inspection and optional safe reap cycle."""
    cfg = load_config()
    configured_mcp = cfg.get("mcp_servers") if isinstance(cfg.get("mcp_servers"), dict) else None
    sys_info, procs = take_snapshot()
    audit = analyze_codex_tree(
        sys_info,
        procs,
        configured_servers=configured_mcp,
        renderer_warn_mb=renderer_warn_mb,
        app_server_warn_mb=app_server_warn_mb,
        tree_warn_mb=tree_warn_mb,
    )
    reap_res = plan_and_reap(
        audit,
        apply=auto_reap,
        keep_latest=keep_latest,
        min_age_sec=min_age_sec,
        cpu_sample_sec=1.5 if auto_reap else 0.0,
    )

    now = time.time()
    notified = False
    heavy_warnings = [w for w in audit.warnings if ("Electron renderer" in w or "codex app-server" in w)]
    if notify and heavy_warnings and (now - last_notify_ts) >= notify_cooldown_sec:
        _send_windows_balloon("Codex Memory Guard", heavy_warnings[0])
        notified = True

    summary = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "pid": os.getpid(),
        "system": sys_info.to_dict(),
        "codex_tree_gb": round(audit.total_private_ws_bytes / (1024 ** 3), 2),
        "codex_process_count": len(audit.tree_processes),
        "reap": reap_res.to_dict()["summary"],
        "warnings": audit.warnings,
        "notified": notified,
    }

    sf = _status_file(state_dir)
    sf.parent.mkdir(parents=True, exist_ok=True)
    sf.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")

    if reap_res.total_processes_stopped > 0:
        _append_log(
            f"Reaped {reap_res.total_processes_stopped} stale MCP proc(s), est. freed {reap_res.estimated_freed_private_ws_mb} MB Private WS / {reap_res.estimated_freed_commit_mb} MB Commit.",
            state_dir=state_dir,
        )
    elif heavy_warnings:
        _append_log("Warning: " + " | ".join(heavy_warnings), state_dir=state_dir)
    return summary


def run_watch_loop(
    *,
    state_dir: Optional[Path] = None,
    interval_sec: float = 180.0,
    keep_latest: int = 1,
    min_age_sec: float = 600.0,
    auto_reap: bool = False,
    renderer_warn_mb: float = 1536.0,
    app_server_warn_mb: float = 768.0,
    tree_warn_mb: float = 4096.0,
    notify: bool = True,
) -> int:
    """Run continuous foreground watchdog loop with single-instance lock."""
    pf = _pid_file(state_dir)
    pf.parent.mkdir(parents=True, exist_ok=True)
    if pf.exists():
        try:
            old_pid = int(pf.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and _is_pid_running(old_pid):
                _append_log(f"Watchdog already running (PID={old_pid}); exiting duplicate.", state_dir=state_dir)
                return 0
        except Exception:
            pass

    pf.write_text(str(os.getpid()), encoding="utf-8")
    _append_log(f"Watchdog started (PID={os.getpid()}, interval={interval_sec}s, auto_reap={auto_reap}).", state_dir=state_dir)
    last_notify_ts = 0.0
    try:
        while True:
            try:
                res = run_watch_cycle(
                    state_dir=state_dir,
                    keep_latest=keep_latest,
                    min_age_sec=min_age_sec,
                    auto_reap=auto_reap,
                    renderer_warn_mb=renderer_warn_mb,
                    app_server_warn_mb=app_server_warn_mb,
                    tree_warn_mb=tree_warn_mb,
                    notify=notify,
                    last_notify_ts=last_notify_ts,
                )
                if res.get("notified"):
                    last_notify_ts = time.time()
            except Exception as exc:
                _append_log(f"Cycle error: {type(exc).__name__}", state_dir=state_dir)
            time.sleep(max(15.0, float(interval_sec)))
    except KeyboardInterrupt:
        _append_log("Watchdog stopped via KeyboardInterrupt.", state_dir=state_dir)
    finally:
        try:
            if pf.exists() and pf.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pf.unlink()
        except OSError:
            pass
    return 0


def start_watch_background(
    script_path: Path,
    *,
    state_dir: Optional[Path] = None,
    interval_sec: int = 180,
    min_age_sec: int = 600,
    keep_latest: int = 1,
    notify: bool = True,
    auto_reap: bool = False,
) -> dict:
    """Spawn the watchdog daemon detached (using pythonw.exe on Windows)."""
    st = watch_status(state_dir)
    if st.get("running"):
        return {"started": False, "already_running": True, "pid": st.get("pid")}

    py_exe = sys.executable
    if IS_WINDOWS and py_exe.lower().endswith("python.exe"):
        pyw = py_exe[:-10] + "pythonw.exe"
        if os.path.exists(pyw):
            py_exe = pyw

    cmd = [
        py_exe,
        str(script_path.resolve()),
        "watch",
        "run",
        "--interval",
        str(interval_sec),
        "--min-age",
        str(min_age_sec),
        "--keep-latest",
        str(keep_latest),
    ]
    if not notify:
        cmd.append("--no-notify")
    if auto_reap:
        cmd.append("--apply")
    if state_dir is not None:
        cmd.extend(["--state-dir", str(state_dir.resolve())])

    kwargs: Dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = (
            getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        )
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    time.sleep(0.5)
    return {"started": True, "pid": proc.pid, "log_file": str(_log_file(state_dir))}


def stop_watch_background(state_dir: Optional[Path] = None) -> dict:
    pf = _pid_file(state_dir)
    if not pf.exists():
        return {"stopped": False, "reason": "not running"}
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
    except Exception:
        pf.unlink(missing_ok=True)
        return {"stopped": False, "reason": "invalid pid file"}
    ok = terminate_pid(pid, force=True) if _is_pid_running(pid) else True
    pf.unlink(missing_ok=True)
    return {"stopped": ok, "pid": pid}


def watch_status(state_dir: Optional[Path] = None) -> dict:
    pf = _pid_file(state_dir)
    running = False
    pid: Optional[int] = None
    if pf.exists():
        try:
            pid = int(pf.read_text(encoding="utf-8").strip())
            running = _is_pid_running(pid)
        except Exception:
            running = False
    last_status = None
    sf = _status_file(state_dir)
    if sf.exists():
        try:
            last_status = json.loads(sf.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {
        "running": running,
        "pid": pid if running else None,
        "status_file": str(sf),
        "log_file": str(_log_file(state_dir)),
        "last_cycle": last_status,
    }
