"""Safe duplicate MCP wave reaper with whitelist, age, and live-CPU protection."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional

from .analyzer import CodexAuditReport, McpWave
from .process_tree import sample_cpu_seconds, terminate_pid


@dataclass
class ReapDecision:
    mcp_key: str
    root_pid: int
    pids: List[int]
    action: str  # "keep_latest", "keep_recent", "keep_protected", "skip_active_cpu", "would_reap", "reaped", "partial_fail"
    reason: str
    age_seconds: float
    private_ws_mb: float
    working_set_mb: float
    commit_mb: float
    stopped_count: int = 0
    failed_count: int = 0

    def to_dict(self) -> dict:
        return {
            "mcp_key": self.mcp_key,
            "root_pid": self.root_pid,
            "process_count": len(self.pids),
            "pids": self.pids,
            "action": self.action,
            "reason": self.reason,
            "age_seconds": round(self.age_seconds, 1),
            "private_ws_mb": self.private_ws_mb,
            "working_set_mb": self.working_set_mb,
            "commit_mb": self.commit_mb,
            "stopped_count": self.stopped_count,
            "failed_count": self.failed_count,
        }


@dataclass
class ReapResult:
    dry_run: bool
    keep_latest: int
    min_age_sec: float
    decisions: List[ReapDecision] = field(default_factory=list)

    @property
    def target_decisions(self) -> List[ReapDecision]:
        return [d for d in self.decisions if d.action in ("would_reap", "reaped", "partial_fail")]

    @property
    def estimated_freed_private_ws_mb(self) -> float:
        return round(sum(d.private_ws_mb for d in self.target_decisions), 1)

    @property
    def estimated_freed_commit_mb(self) -> float:
        return round(sum(d.commit_mb for d in self.target_decisions), 1)

    @property
    def total_processes_targeted(self) -> int:
        return sum(len(d.pids) for d in self.target_decisions)

    @property
    def total_processes_stopped(self) -> int:
        return sum(d.stopped_count for d in self.decisions)

    def to_dict(self) -> dict:
        return {
            "dry_run": self.dry_run,
            "keep_latest": self.keep_latest,
            "min_age_sec": self.min_age_sec,
            "summary": {
                "waves_inspected": len(self.decisions),
                "waves_reapable": len(self.target_decisions),
                "processes_targeted": self.total_processes_targeted,
                "processes_stopped": self.total_processes_stopped,
                "estimated_freed_private_ws_mb": self.estimated_freed_private_ws_mb,
                "estimated_freed_commit_mb": self.estimated_freed_commit_mb,
            },
            "decisions": [d.to_dict() for d in self.decisions],
        }


def plan_and_reap(
    report: CodexAuditReport,
    *,
    apply: bool = False,
    keep_latest: int = 1,
    min_age_sec: float = 600.0,
    cpu_sample_sec: float = 1.5,
    cpu_active_threshold: float = 0.01,
    only_servers: Optional[List[str]] = None,
    now_ts: Optional[float] = None,
    cpu_sampler: Callable[[List[int]], Dict[int, float]] = sample_cpu_seconds,
    terminator: Callable[[int, bool], bool] = terminate_pid,
) -> ReapResult:
    """Evaluate all MCP waves under Codex and safely reap stale duplicates."""
    now = now_ts if now_ts is not None else time.time()
    keep_latest = max(1, int(keep_latest))
    my_pid = os.getpid()
    filter_set = {s.lower() for s in only_servers} if only_servers else None

    grouped = report.waves_by_key()
    candidates: List[McpWave] = []
    decisions: List[ReapDecision] = []

    for mcp_key, waves in sorted(grouped.items()):
        if filter_set is not None and mcp_key.lower() not in filter_set:
            continue
        # waves are already sorted newest-first by creation_ts
        for idx, wave in enumerate(waves):
            age = max(0.0, now - wave.creation_ts) if wave.creation_ts > 0 else 0.0
            if wave.is_protected or my_pid in wave.pids:
                decisions.append(
                    ReapDecision(
                        mcp_key=mcp_key,
                        root_pid=wave.root_pid,
                        pids=wave.pids,
                        action="keep_protected",
                        reason=wave.protected_reason or "self_pid",
                        age_seconds=age,
                        private_ws_mb=wave.private_ws_mb,
                        working_set_mb=wave.working_set_mb,
                        commit_mb=wave.commit_mb,
                    )
                )
            elif idx < keep_latest:
                decisions.append(
                    ReapDecision(
                        mcp_key=mcp_key,
                        root_pid=wave.root_pid,
                        pids=wave.pids,
                        action="keep_latest",
                        reason=f"newest wave (#{idx + 1} of keep_latest={keep_latest})",
                        age_seconds=age,
                        private_ws_mb=wave.private_ws_mb,
                        working_set_mb=wave.working_set_mb,
                        commit_mb=wave.commit_mb,
                    )
                )
            elif age < min_age_sec:
                decisions.append(
                    ReapDecision(
                        mcp_key=mcp_key,
                        root_pid=wave.root_pid,
                        pids=wave.pids,
                        action="keep_recent",
                        reason=f"younger than min_age_sec ({int(age)}s < {int(min_age_sec)}s)",
                        age_seconds=age,
                        private_ws_mb=wave.private_ws_mb,
                        working_set_mb=wave.working_set_mb,
                        commit_mb=wave.commit_mb,
                    )
                )
            else:
                candidates.append(wave)

    skipped_probes = {}
    if apply and cpu_sample_sec <= 0:
        raise ValueError("Applying cleanup requires a positive CPU sampling interval.")
    if candidates and apply:
        all_cand_pids = [pid for w in candidates for pid in w.pids]
        s1 = cpu_sampler(all_cand_pids)
        time.sleep(cpu_sample_sec)
        s2 = cpu_sampler(all_cand_pids)
        for w in candidates:
            if any(pid not in s1 or pid not in s2 or s2[pid] < s1[pid] for pid in w.pids):
                skipped_probes[w.root_pid] = ("skip_unverified", "CPU readings were incomplete or inconsistent")
                continue
            delta = sum(s2[pid] - s1[pid] for pid in w.pids)
            if delta >= cpu_active_threshold:
                skipped_probes[w.root_pid] = ("skip_active_cpu", f"subtree showed active CPU during {cpu_sample_sec}s safety probe")

    for w in candidates:
        age = max(0.0, now - w.creation_ts) if w.creation_ts > 0 else 0.0
        if w.root_pid in skipped_probes:
            action, reason = skipped_probes[w.root_pid]
            decisions.append(
                ReapDecision(
                    mcp_key=w.mcp_key,
                    root_pid=w.root_pid,
                    pids=w.pids,
                    action=action,
                    reason=reason,
                    age_seconds=age,
                    private_ws_mb=w.private_ws_mb,
                    working_set_mb=w.working_set_mb,
                    commit_mb=w.commit_mb,
                )
            )
            continue

        if not apply:
            decisions.append(
                ReapDecision(
                    mcp_key=w.mcp_key,
                    root_pid=w.root_pid,
                    pids=w.pids,
                    action="would_reap",
                    reason=f"stale duplicate wave (age {int(age)}s >= {int(min_age_sec)}s)",
                    age_seconds=age,
                    private_ws_mb=w.private_ws_mb,
                    working_set_mb=w.working_set_mb,
                    commit_mb=w.commit_mb,
                )
            )
            continue

        stopped = 0
        failed = 0
        # w.pids is already in post-order (children first, root last)
        for pid in w.pids:
            if terminator(pid, True):
                stopped += 1
            else:
                failed += 1
        decisions.append(
            ReapDecision(
                mcp_key=w.mcp_key,
                root_pid=w.root_pid,
                pids=w.pids,
                action="reaped" if failed == 0 else "partial_fail",
                reason=f"reaped stale duplicate wave (age {int(age)}s)",
                age_seconds=age,
                private_ws_mb=w.private_ws_mb,
                working_set_mb=w.working_set_mb,
                commit_mb=w.commit_mb,
                stopped_count=stopped,
                failed_count=failed,
            )
        )

    return ReapResult(
        dry_run=not apply,
        keep_latest=keep_latest,
        min_age_sec=min_age_sec,
        decisions=decisions,
    )
