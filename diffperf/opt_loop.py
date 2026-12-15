"""Generic, executor-decoupled Step 3B software optimization loop for DiffPerf.

Design:
- `BaseExecutor`: minimal 3-method interface (`preflight`, `build_and_verify`, `measure`)
  that decouples target-specific build/test/hardware commands from the generic loop.
- `GitGuard`: independent commit on accepted gain; clean rollback on verify failure or no gain.
- `OptLoop`: manages stop conditions (time budget, E2E Oracle gap < gap_pct, S3B convergence,
  max trials), isolated trial evaluation, and persistent resumable state (`loop_state.json`).
"""

import abc
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from diffperf.ledger import active_iter_dir, iterate_run


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


class BaseExecutor(abc.ABC):
    """Minimal pluggable interface separating hardware/build commands from the generic loop."""

    def __init__(self, config: Dict[str, Any]) -> None:
        self.config = dict(config)

    @abc.abstractmethod
    def preflight(self) -> Dict[str, Any]:
        """Read-only environment & hardware connectivity check (never launches a perf run)."""

    @abc.abstractmethod
    def build_and_verify(self, trial_id: str, work_dir: str) -> Dict[str, Any]:
        """Build modified software and run functional correctness test.

        Returns: {"passed": bool, "artifact": str, "detail": str, "log_path": str}
        """

    @abc.abstractmethod
    def measure(
        self, trial_id: str, artifact: str, work_dir: str, deadline_ts: float
    ) -> Dict[str, Any]:
        """Run performance evaluation on target hardware.

        Returns: {"ok": bool, "log_path": str | None, "actual_json": str | None,
                  "released": bool, "detail": str}
        """


def load_executor(executor_spec: str, config_path: Optional[str] = None) -> BaseExecutor:
    """Load a BaseExecutor subclass from '<path_or_module>:<ClassName>'."""
    if ":" not in executor_spec:
        raise ValueError(
            f"Invalid executor spec '{executor_spec}'. Expected '<file.py>:<ClassName>'."
        )
    mod_ref, cls_name = executor_spec.rsplit(":", 1)
    cfg = _load_json(config_path) if config_path else {}

    if os.path.exists(mod_ref):
        spec = importlib.util.spec_from_file_location("_diffperf_executor", os.path.abspath(mod_ref))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load executor module from {mod_ref}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    else:
        module = importlib.import_module(mod_ref)

    cls = getattr(module, cls_name)
    if not issubclass(cls, BaseExecutor):
        raise TypeError(f"{cls_name} must inherit from BaseExecutor")
    return cls(cfg)


class GitGuard:
    """Enforces clean per-optimization commits and automatic rollback on failure/rejection."""

    def __init__(self, repo_dir: str) -> None:
        self.repo_dir = os.path.abspath(repo_dir)

    def _run(self, *args: str, check: bool = True) -> str:
        res = subprocess.run(
            ["git", *args],
            cwd=self.repo_dir,
            capture_output=True,
            text=True,
            check=check,
        )
        return res.stdout.strip()

    def head(self) -> str:
        return self._run("rev-parse", "HEAD")

    def head_short(self) -> str:
        return self._run("rev-parse", "--short", "HEAD")

    def status_porcelain(self) -> str:
        return self._run("status", "--porcelain")

    def has_changes(self) -> bool:
        return bool(self.status_porcelain())

    def save_patch(self, out_path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        diff = self._run("diff", "HEAD")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(diff + ("\n" if diff and not diff.endswith("\n") else ""))

    def commit(self, message: str) -> str:
        self._run("add", "-u")
        self._run("commit", "-m", message)
        return self.head_short()

    def rollback(self, base_commit: str) -> None:
        self._run("reset", "--hard", base_commit)


def _loop_state_path(run_dir: str) -> str:
    return os.path.join(run_dir, "loop_state.json")


def _extract_s3b_backlog(run_dir: str) -> List[Dict[str, Any]]:
    """Extract remaining actionable Stage 3B software recommendations sorted by estimated cycles."""
    ledger_path = os.path.join(run_dir, "ledger.json")
    if not os.path.exists(ledger_path):
        return []
    ledger = _load_json(ledger_path)
    items: List[Dict[str, Any]] = []
    for tid, entry in ledger.get("targets", {}).items():
        st_b = (entry.get("stages") or {}).get("B")
        if not st_b:
            continue
        for f in st_b.get("findings", []):
            est = int(f.get("estimated_cycles", 0))
            if est <= 0:
                continue
            items.append(
                {
                    "target": tid,
                    "item": f.get("item", ""),
                    "estimated_cycles": est,
                    "recommended_fix": f.get("recommended_fix", ""),
                }
            )
    items.sort(key=lambda x: x["estimated_cycles"], reverse=True)
    return items


def init_loop(
    run_dir: str,
    executor_spec: str,
    config_path: Optional[str],
    source_repo: str,
    max_hours: float = 24.0,
    gap_pct: float = 10.0,
    min_gain_pct: float = 0.0,
    max_trials: int = 50,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Initialize (or reset) loop_state.json inside an existing or newly created run_dir."""
    idir = active_iter_dir(run_dir)
    snap_path = os.path.join(idir, "snapshot.json")
    if not os.path.exists(snap_path):
        raise FileNotFoundError(
            f"Run at '{run_dir}' is missing snapshot.json ({snap_path}). Run Step 1 & Step 2 first."
        )
    snap = _load_json(snap_path)
    ts = now_ts if now_ts is not None else time.time()

    state: Dict[str, Any] = {
        "run_id": snap["run_id"],
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "started_ts": ts,
        "deadline_ts": ts + max_hours * 3600.0,
        "executor_spec": executor_spec,
        "executor_config": os.path.abspath(config_path) if config_path else None,
        "source_repo": os.path.abspath(source_repo),
        "constraints": {
            "max_hours": float(max_hours),
            "gap_pct": float(gap_pct),
            "min_gain_pct": float(min_gain_pct),
            "max_trials": int(max_trials),
        },
        "baseline_e2e_cycles": snap["e2e_actual_cycles"],
        "baseline_oracle_cycles": snap["e2e_oracle_serial_cycles"],
        "trials": [],
    }
    _save_json(_loop_state_path(run_dir), state)
    return state


def check_loop_status(
    run_dir: str, now_ts: Optional[float] = None
) -> Dict[str, Any]:
    """Evaluate all stop conditions and return current loop progress & S3B backlog."""
    state = _load_json(_loop_state_path(run_dir))
    idir = active_iter_dir(run_dir)
    snap = _load_json(os.path.join(idir, "snapshot.json"))
    ranking = _load_json(os.path.join(idir, "ranking.json"))
    ledger_path = os.path.join(run_dir, "ledger.json")
    ledger = _load_json(ledger_path) if os.path.exists(ledger_path) else {"targets": {}}

    ts = now_ts if now_ts is not None else time.time()
    c = state["constraints"]
    remaining_sec = max(0.0, state["deadline_ts"] - ts)
    e2e_act = snap["e2e_actual_cycles"]
    e2e_ora = max(1, snap["e2e_oracle_serial_cycles"])
    e2e_gap_pct = ((e2e_act - e2e_ora) / e2e_ora) * 100.0

    backlog = _extract_s3b_backlog(run_dir)
    targets = ledger.get("targets", {})

    # Check if any high-impact category/family (>=5% E2E headroom) is still unaudited or needs more SW work
    unaudited_targets: List[str] = []
    for item in ranking.get("family_rankings", []):
        tid = item["target_id"]
        if item["serial_e2e_gain_pct"] < 5.0:
            continue
        if tid not in targets:
            unaudited_targets.append(tid)
    continue_sw_targets = [
        tid
        for tid, t in targets.items()
        if ((t.get("stages") or {}).get("B") or {}).get("gate_decision") == "CONTINUE_SW"
        or ((t.get("stages") or {}).get("B") is None)
    ]
    s3b_converged = bool(targets) and not backlog and not unaudited_targets and not continue_sw_targets

    should_stop = False
    reason = "CONTINUE"
    if ts >= state["deadline_ts"]:
        should_stop, reason = True, "STOP_TIME_LIMIT"
    elif e2e_gap_pct < c["gap_pct"]:
        should_stop, reason = True, "STOP_CONVERGED_E2E"
    elif s3b_converged:
        should_stop, reason = True, "STOP_CONVERGED_S3B"
    elif len(state["trials"]) >= c["max_trials"]:
        should_stop, reason = True, "STOP_MAX_TRIALS"
    elif not backlog and (continue_sw_targets or unaudited_targets):
        reason = "NEEDS_S3B_AUDIT"

    accepted = [t for t in state["trials"] if t["status"] == "ACCEPTED"]
    rejected = [t for t in state["trials"] if t["status"].startswith("REJECTED")]

    return {
        "run_id": state["run_id"],
        "should_stop": should_stop,
        "reason": reason,
        "remaining_hours": round(remaining_sec / 3600.0, 2),
        "e2e_actual_cycles": e2e_act,
        "e2e_oracle_cycles": e2e_ora,
        "e2e_gap_pct": round(e2e_gap_pct, 2),
        "target_gap_pct": c["gap_pct"],
        "top_category": ranking["recommended_top_category"],
        "top_family": ranking["recommended_top_family"],
        "trials_total": len(state["trials"]),
        "trials_accepted": len(accepted),
        "trials_rejected": len(rejected),
        "next_s3b_candidates": backlog[:5],
        "targets_needing_audit": continue_sw_targets + unaudited_targets[:3],
    }


def preflight_loop(run_dir: str) -> Dict[str, Any]:
    """Run read-only preflight across run state, source git repo, and pluggable executor."""
    state = _load_json(_loop_state_path(run_dir))
    status = check_loop_status(run_dir)
    git = GitGuard(state["source_repo"])
    executor = load_executor(state["executor_spec"], state.get("executor_config"))
    exec_res = executor.preflight()

    return {
        "ok": bool(exec_res.get("ok")),
        "run_id": state["run_id"],
        "source_repo": state["source_repo"],
        "source_head": git.head_short(),
        "source_dirty": git.has_changes(),
        "loop_status": status,
        "executor_preflight": exec_res,
    }


def run_trial_step(
    run_dir: str,
    target: str,
    summary: str,
    applied: Optional[List[str]] = None,
    tag: str = "",
    skip_measure: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Execute one atomic S3B trial: verify -> measure -> accept & commit OR rollback."""
    state_path = _loop_state_path(run_dir)
    state = _load_json(state_path)
    status = check_loop_status(run_dir, now_ts=now_ts)
    if status["should_stop"]:
        return {"status": "SKIPPED_STOPPED", "reason": status["reason"], "loop_status": status}

    git = GitGuard(state["source_repo"])
    if not git.has_changes():
        raise ValueError(
            f"No uncommitted candidate changes found in source_repo '{state['source_repo']}'. "
            "Implement one S3B optimization first before running `diffperf loop step`."
        )

    trial_idx = len(state["trials"]) + 1
    safe_tag = (tag or f"{target}_t{trial_idx}").replace(" ", "_")
    trial_id = f"trial_{trial_idx:03d}_{safe_tag}"
    trial_dir = os.path.join(run_dir, "trials", trial_id)
    os.makedirs(trial_dir, exist_ok=True)

    base_commit = git.head()
    git.save_patch(os.path.join(trial_dir, "candidate.patch"))
    executor = load_executor(state["executor_spec"], state.get("executor_config"))

    record: Dict[str, Any] = {
        "trial_id": trial_id,
        "timestamp": _now_iso(),
        "target": target,
        "summary": summary,
        "applied": list(applied or [f"{target}: {summary}"]),
        "base_commit": base_commit[:12],
        "commit": None,
        "e2e_before": status["e2e_actual_cycles"],
        "e2e_after": None,
        "gain_pct": None,
        "status": "PENDING",
        "detail": "",
    }

    # 1. Build & functional correctness verification
    ver = executor.build_and_verify(trial_id, trial_dir)
    record["verify"] = ver
    if not ver.get("passed"):
        git.rollback(base_commit)
        record["status"] = "REJECTED_VERIFY_FAIL"
        record["detail"] = ver.get("detail", "Correctness test failed; rolled back.")
        state["trials"].append(record)
        state["updated_at"] = _now_iso()
        _save_json(state_path, state)
        return record

    if skip_measure:
        record["status"] = "VERIFIED_ONLY"
        record["detail"] = "Correctness passed; performance measurement skipped (--skip-measure)."
        return record

    # 2. Performance measurement
    meas = executor.measure(trial_id, ver.get("artifact", ""), trial_dir, state["deadline_ts"])
    record["measure"] = meas
    if not meas.get("ok") or (not meas.get("log_path") and not meas.get("actual_json")):
        git.rollback(base_commit)
        record["status"] = "REJECTED_INFRA_ERROR"
        record["detail"] = meas.get("detail", "Measurement failed; rolled back.")
        state["trials"].append(record)
        state["updated_at"] = _now_iso()
        _save_json(state_path, state)
        return record

    # 3. Isolated staging evaluation via diffperf iterate (never pollutes run_dir on reject)
    with tempfile.TemporaryDirectory(prefix="diffperf_stage_") as tmpdir:
        staged_run = os.path.join(tmpdir, os.path.basename(os.path.abspath(run_dir)))
        shutil.copytree(run_dir, staged_run)
        staged_res = iterate_run(
            staged_run,
            log_path=meas.get("log_path"),
            actual_path=meas.get("actual_json"),
            kind="sw_opt",
            tag=safe_tag,
            note=summary,
            applied_changes=record["applied"],
            focus_targets=[target],
        )
        diff_prev = staged_res["diff_from_prev"]
        old_e2e = diff_prev["e2e_actual_base_cycles"]
        new_e2e = diff_prev["e2e_actual_curr_cycles"]
        gain_pct = ((old_e2e - new_e2e) / max(1, old_e2e)) * 100.0

    record["e2e_before"] = old_e2e
    record["e2e_after"] = new_e2e
    record["gain_pct"] = round(gain_pct, 3)

    min_gain = state["constraints"]["min_gain_pct"]
    if new_e2e < old_e2e and gain_pct >= min_gain:
        # 4a. ACCEPT: independent git commit + promote iteration into real run_dir
        commit_msg = f"[DiffPerf][{target}] {summary} (E2E {gain_pct:+.2f}%)"
        new_sha = git.commit(commit_msg)
        iter_res = iterate_run(
            run_dir,
            log_path=meas.get("log_path"),
            actual_path=meas.get("actual_json"),
            kind="sw_opt",
            tag=safe_tag,
            note=summary,
            applied_changes=record["applied"],
            focus_targets=[target],
        )
        record["status"] = "ACCEPTED"
        record["commit"] = new_sha
        record["iter_id"] = iter_res["iter_id"]
        record["detail"] = f"Accepted & committed {new_sha}: E2E {old_e2e/1e6:.3f}M -> {new_e2e/1e6:.3f}M ({gain_pct:+.2f}%)."
    else:
        # 4b. REJECT: rollback source_repo cleanly
        git.rollback(base_commit)
        record["status"] = "REJECTED_NO_GAIN"
        record["detail"] = (
            f"Rejected & rolled back: E2E {old_e2e/1e6:.3f}M -> {new_e2e/1e6:.3f}M "
            f"({gain_pct:+.2f}% < min_gain {min_gain:.2f}%)."
        )

    state["trials"].append(record)
    state["updated_at"] = _now_iso()
    _save_json(state_path, state)
    record["loop_status_after"] = check_loop_status(run_dir, now_ts=now_ts)
    return record
