"""Cross-platform process tree and system memory inspection (zero third-party dependencies)."""

from __future__ import annotations

import json
import os
import platform
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass, asdict
from datetime import datetime
from typing import Dict, Iterable, List, Optional, Tuple


IS_WINDOWS = platform.system() == "Windows"
IS_MACOS = platform.system() == "Darwin"


@dataclass
class ProcessInfo:
    pid: int
    ppid: int
    name: str
    command_line: str
    creation_ts: float
    private_ws_bytes: int
    working_set_bytes: int
    commit_bytes: int
    cpu_seconds: float
    handles: int = 0
    threads: int = 0
    executable_path: str = ""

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
        d = asdict(self)
        d.pop("command_line")
        d.pop("executable_path")
        d["private_ws_mb"] = self.private_ws_mb
        d["working_set_mb"] = self.working_set_mb
        d["commit_mb"] = self.commit_mb
        if self.creation_ts > 0:
            d["created_iso"] = datetime.fromtimestamp(self.creation_ts).isoformat(timespec="seconds")
        else:
            d["created_iso"] = ""
        return d


@dataclass
class SystemMemoryInfo:
    total_bytes: int
    available_bytes: int
    used_bytes: int
    committed_bytes: int = 0
    commit_limit_bytes: int = 0
    pool_nonpaged_bytes: int = 0
    pool_paged_bytes: int = 0
    uptime_seconds: float = 0.0
    total_process_count: int = 0

    def to_dict(self) -> dict:
        gb = 1024 ** 3
        return {
            "total_gb": round(self.total_bytes / gb, 2),
            "used_gb": round(self.used_bytes / gb, 2),
            "available_gb": round(self.available_bytes / gb, 2),
            "used_percent": round((self.used_bytes / self.total_bytes) * 100, 1) if self.total_bytes else 0.0,
            "committed_gb": round(self.committed_bytes / gb, 2),
            "commit_limit_gb": round(self.commit_limit_bytes / gb, 2),
            "pool_nonpaged_gb": round(self.pool_nonpaged_bytes / gb, 2),
            "pool_paged_gb": round(self.pool_paged_bytes / gb, 2),
            "uptime_hours": round(self.uptime_seconds / 3600.0, 1),
            "total_process_count": self.total_process_count,
        }


def _subprocess_creationflags() -> int:
    if IS_WINDOWS:
        return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return 0


def _powershell_exe() -> str:
    for candidate in ("powershell.exe", "pwsh.exe", "pwsh"):
        found = shutil.which(candidate)
        if found:
            return found
    return "powershell.exe"


_WIN_SNAPSHOT_SCRIPT = r"""
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'SilentlyContinue'

$os = Get-CimInstance Win32_OperatingSystem
$memPerf = Get-CimInstance Win32_PerfFormattedData_PerfOS_Memory
$cimProcs = Get-CimInstance Win32_Process
$perfProcs = Get-CimInstance Win32_PerfFormattedData_PerfProc_Process | Where-Object { $_.Name -ne '_Total' -and $_.Name -ne 'Idle' }
$gpList = Get-Process

$pwsMap = @{}
foreach ($pp in $perfProcs) {
    $pwsMap[[int]$pp.IDProcess] = $pp
}
$cpuMap = @{}
foreach ($gp in $gpList) {
    $cpuVal = 0.0
    if ($null -ne $gp.CPU) { $cpuVal = [double]$gp.CPU }
    $cpuMap[[int]$gp.Id] = $cpuVal
}

$procOut = New-Object System.Collections.Generic.List[object]
foreach ($p in $cimProcs) {
    $pidInt = [int]$p.ProcessId
    $perf = $pwsMap[$pidInt]
    $privWS = if ($perf) { [int64]$perf.WorkingSetPrivate } else { [int64]$p.WorkingSetSize }
    $ws = if ($perf) { [int64]$perf.WorkingSet } else { [int64]$p.WorkingSetSize }
    $commit = if ($perf) { [int64]$perf.PrivateBytes } else { [int64]$p.PrivatePageCount }
    $cts = 0.0
    if ($null -ne $p.CreationDate) {
        $cts = [math]::Round(([DateTimeOffset]$p.CreationDate).ToUnixTimeMilliseconds() / 1000.0, 3)
    }
    $cpu = if ($cpuMap.ContainsKey($pidInt)) { [double]$cpuMap[$pidInt] } else { 0.0 }
    $procOut.Add([PSCustomObject]@{
        pid = $pidInt
        ppid = [int]$p.ParentProcessId
        name = [string]$p.Name
        cmd = if ($p.CommandLine) { [string]$p.CommandLine } else { '' }
        exe = if ($p.ExecutablePath) { [string]$p.ExecutablePath } else { '' }
        cts = $cts
        pws = $privWS
        ws = $ws
        commit = $commit
        cpu = [math]::Round($cpu, 4)
        handles = [int]$p.HandleCount
        threads = [int]$p.ThreadCount
    })
}

$totB = [int64]$os.TotalVisibleMemorySize * 1024
$freeB = [int64]$os.FreePhysicalMemory * 1024
$uptimeSec = if ($null -ne $os.LastBootUpTime) { [math]::Round(((Get-Date) - $os.LastBootUpTime).TotalSeconds, 1) } else { 0.0 }

$payload = [PSCustomObject]@{
    system = [PSCustomObject]@{
        total = $totB
        available = $freeB
        used = ($totB - $freeB)
        committed = if ($memPerf) { [int64]$memPerf.CommittedBytes } else { 0 }
        commit_limit = if ($memPerf) { [int64]$memPerf.CommitLimit } else { 0 }
        pool_nonpaged = if ($memPerf) { [int64]$memPerf.PoolNonpagedBytes } else { 0 }
        pool_paged = if ($memPerf) { [int64]$memPerf.PoolPagedBytes } else { 0 }
        uptime_seconds = $uptimeSec
        total_process_count = $procOut.Count
    }
    processes = $procOut
}
$payload | ConvertTo-Json -Depth 4 -Compress
"""


def _snapshot_windows() -> Tuple[SystemMemoryInfo, List[ProcessInfo]]:
    cmd = [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _WIN_SNAPSHOT_SCRIPT]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=_subprocess_creationflags(),
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"Failed to query Windows processes: {res.stderr.strip()}")

    data = json.loads(res.stdout)
    sys_raw = data.get("system", {})
    sys_info = SystemMemoryInfo(
        total_bytes=int(sys_raw.get("total", 0)),
        available_bytes=int(sys_raw.get("available", 0)),
        used_bytes=int(sys_raw.get("used", 0)),
        committed_bytes=int(sys_raw.get("committed", 0)),
        commit_limit_bytes=int(sys_raw.get("commit_limit", 0)),
        pool_nonpaged_bytes=int(sys_raw.get("pool_nonpaged", 0)),
        pool_paged_bytes=int(sys_raw.get("pool_paged", 0)),
        uptime_seconds=float(sys_raw.get("uptime_seconds", 0.0)),
        total_process_count=int(sys_raw.get("total_process_count", 0)),
    )

    procs: List[ProcessInfo] = []
    for item in data.get("processes", []):
        procs.append(
            ProcessInfo(
                pid=int(item["pid"]),
                ppid=int(item["ppid"]),
                name=str(item.get("name") or ""),
                command_line=str(item.get("cmd") or ""),
                creation_ts=float(item.get("cts") or 0.0),
                private_ws_bytes=max(0, int(item.get("pws") or 0)),
                working_set_bytes=max(0, int(item.get("ws") or 0)),
                commit_bytes=max(0, int(item.get("commit") or 0)),
                cpu_seconds=float(item.get("cpu") or 0.0),
                handles=int(item.get("handles") or 0),
                threads=int(item.get("threads") or 0),
                executable_path=str(item.get("exe") or ""),
            )
        )
    return sys_info, procs


def _parse_ps_elapsed(text: str) -> float:
    """Parse ps etimes (seconds) or etime ([[dd-]hh:]mm:ss)."""
    text = text.strip()
    if text.isdigit():
        return float(text)
    days = 0
    if "-" in text:
        d_str, text = text.split("-", 1)
        days = int(d_str)
    parts = [int(p) for p in text.split(":")]
    if len(parts) == 3:
        h, m, s = parts
    elif len(parts) == 2:
        h, m, s = 0, parts[0], parts[1]
    else:
        return 0.0
    return float(days * 86400 + h * 3600 + m * 60 + s)


def _parse_ps_cputime(text: str) -> float:
    text = text.strip()
    if text.isdigit():
        return float(text)
    days = 0
    if "-" in text:
        d_str, text = text.split("-", 1)
        days = int(d_str)
    parts = text.split(":")
    try:
        if len(parts) == 3:
            return days * 86400 + int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return days * 86400 + int(parts[0]) * 60 + float(parts[1])
    except ValueError:
        return 0.0
    return 0.0


def _snapshot_posix() -> Tuple[SystemMemoryInfo, List[ProcessInfo]]:
    now = time.time()
    # Read system memory
    total_b, avail_b, uptime_s = 0, 0, 0.0
    if os.path.exists("/proc/meminfo"):
        meminfo: Dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    toks = v.strip().split()
                    if toks and toks[0].isdigit():
                        meminfo[k] = int(toks[0]) * 1024
        total_b = meminfo.get("MemTotal", 0)
        avail_b = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
    if os.path.exists("/proc/uptime"):
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                uptime_s = float(f.read().split()[0])
        except Exception:
            pass
    elif IS_MACOS:
        try:
            res = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
            total_b = int(res.stdout.strip())
            vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5).stdout
            page_size = 4096
            free_pages = 0
            for line in vm.splitlines():
                if "page size of" in line:
                    for tok in line.split():
                        if tok.isdigit():
                            page_size = int(tok)
                elif any(line.startswith(k) for k in ("Pages free:", "Pages inactive:", "Pages speculative:")):
                    val = line.split(":", 1)[1].strip().rstrip(".")
                    if val.isdigit():
                        free_pages += int(val)
            avail_b = free_pages * page_size
        except Exception:
            pass

    fmt = "pid=,ppid=,rss=,vsz=,etime=,time=,comm=,args="
    res = subprocess.run(["ps", "-axo", fmt], capture_output=True, text=True, errors="replace", timeout=15)
    procs: List[ProcessInfo] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 7)
        if len(parts) < 7:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
            rss_b = int(parts[2]) * 1024
            vsz_b = int(parts[3]) * 1024
            age_s = _parse_ps_elapsed(parts[4])
            cpu_s = _parse_ps_cputime(parts[5])
            comm = os.path.basename(parts[6])
            args = parts[7] if len(parts) > 7 else comm
        except ValueError:
            continue
        procs.append(
            ProcessInfo(
                pid=pid,
                ppid=ppid,
                name=comm,
                command_line=args,
                creation_ts=max(0.0, now - age_s),
                private_ws_bytes=rss_b,
                working_set_bytes=rss_b,
                commit_bytes=vsz_b,
                cpu_seconds=cpu_s,
            )
        )

    sys_info = SystemMemoryInfo(
        total_bytes=total_b,
        available_bytes=avail_b,
        used_bytes=max(0, total_b - avail_b),
        uptime_seconds=uptime_s,
        total_process_count=len(procs),
    )
    return sys_info, procs


def take_snapshot() -> Tuple[SystemMemoryInfo, List[ProcessInfo]]:
    """Capture a cross-platform snapshot of system memory and all running processes."""
    if IS_WINDOWS:
        return _snapshot_windows()
    return _snapshot_posix()


def sample_cpu_seconds(pids: Iterable[int]) -> Dict[int, float]:
    """Quickly read current cumulative CPU seconds for a specific subset of PIDs."""
    pid_list = sorted({int(p) for p in pids if int(p) > 0})
    if not pid_list:
        return {}
    if IS_WINDOWS:
        pid_csv = ",".join(str(p) for p in pid_list)
        script = (
            f"$ids=@({pid_csv}); "
            "$out=@{}; "
            "foreach($i in $ids){ "
            "  $p=Get-Process -Id $i -ErrorAction SilentlyContinue; "
            "  if($p){ $out[[string]$i]=if($null -ne $p.CPU){[double]$p.CPU}else{0.0} } "
            "}; "
            "$out | ConvertTo-Json -Compress"
        )
        res = subprocess.run(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=_subprocess_creationflags(),
        )
        if res.returncode != 0 or not res.stdout.strip():
            return {}
        raw = json.loads(res.stdout)
        return {int(k): float(v) for k, v in raw.items()}
    else:
        pid_csv = ",".join(str(p) for p in pid_list)
        res = subprocess.run(
            ["ps", "-p", pid_csv, "-o", "pid=,time="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
        )
        out: Dict[int, float] = {}
        for line in res.stdout.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit():
                out[int(parts[0])] = _parse_ps_cputime(parts[1])
        return out


def terminate_pid(pid: int, force: bool = True) -> bool:
    """Terminate a single PID cleanly and quickly. Returns True if exited/already gone."""
    pid = int(pid)
    if pid <= 0 or pid == os.getpid():
        return False
    if IS_WINDOWS:
        # Fast native Win32 termination via ctypes (avoids spawning taskkill/PowerShell per PID)
        try:
            import ctypes

            PROCESS_TERMINATE = 0x0001
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            ERROR_INVALID_PARAMETER = 87
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                err = kernel32.GetLastError()
                if err == ERROR_INVALID_PARAMETER:
                    return True  # Process already exited
            else:
                try:
                    if kernel32.TerminateProcess(handle, 1):
                        kernel32.WaitForSingleObject(handle, 1000)
                        return True
                finally:
                    kernel32.CloseHandle(handle)
        except Exception:
            pass

        flags = ["/PID", str(pid)]
        if force:
            flags.insert(0, "/F")
        res = subprocess.run(
            ["taskkill", *flags],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=10,
            creationflags=_subprocess_creationflags(),
        )
        if res.returncode == 0 or res.returncode == 128:
            return True
        combined = (res.stdout + " " + res.stderr).lower()
        if "not found" in combined or "没有找到" in combined:
            return True
        chk = sample_cpu_seconds([pid])
        return pid not in chk
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        if force:
            time.sleep(0.15)
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                return True
            except PermissionError:
                return False
        return True


def build_children_map(processes: List[ProcessInfo]) -> Dict[int, List[int]]:
    children: Dict[int, List[int]] = {}
    for p in processes:
        children.setdefault(p.ppid, []).append(p.pid)
    return children


def collect_subtree_postorder(root_pid: int, children_map: Dict[int, List[int]]) -> List[int]:
    """Return all PIDs in subtree (children before parents) to prevent orphan leakage."""
    visited = set()
    order: List[int] = []

    def dfs(pid: int) -> None:
        if pid in visited:
            return
        visited.add(pid)
        for child in children_map.get(pid, []):
            dfs(child)
        order.append(pid)

    dfs(root_pid)
    return order
