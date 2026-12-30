"""Generic, executor-decoupled Step 3 SW <-> HW Co-Design Optimization Loop for DiffPerf.

Architecture:
- `BaseExecutor`: minimal 3-method plugin interface (`preflight`, `build_and_verify`, `measure`)
  decoupling target-specific build/verify/hardware commands from the generic loop.
- `GitGuard`: independent commit on accepted gain; clean rollback on verify failure or no gain.
- Per-Operator Alternating Co-Design Loop (`SW <-> HW`):
  - **SW Phase**: sub-stage profiling, XSAI software optimization (`sw_opt`), and Model-SW
    alignment (`model_sw_align`).
  - **HW Phase (Two-Step)**:
    1. *Fast Path (`fast`, automated)*: PMU/RTL counters, Model-HW alignment (`model_hw_align`),
       and LLMCompass What-If E2E gain estimation.
    2. *Slow Path (`slow`, approval-gated)*: RTL microarchitecture change (`hw_opt`) + image
       rebuild, then switch back to SW Phase to exploit the new hardware capability.
- **Two-Level Exit Conditions**:
  - Phase switch (`SW <-> HW`): phase trial/time budget exhausted OR `phase_no_gain_streak >= max_no_gain_streak`.
  - Target exit (move to next operator): target converged (`< gap_pct`), dual-phase zero progress
    in a full `SW+HW` round (anti-ping-pong), OR fixed-round global re-rank (`rerank_every_rounds`)
    detects a new global Top-1 target.
  - Global stop: `STOP_TIME_LIMIT`, `STOP_CONVERGED_E2E`, or `STOP_MAX_TRIALS`.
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

from diffperf import architecture
from diffperf.audit_guides import STAGE_GUIDES
from diffperf.cleanup import archive_trial, cleanup, close_run, finish, validate_outputs
from diffperf.storage import check_layout, component, local, managed_source, scratch
from diffperf.causal_graph import current_bottleneck_report
from diffperf.hw_evidence import checked_review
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

    def prepare_trial(self, run_dir, action_type, trial_id, history):
        """Select the execution target and return the external artifact ID."""
        return trial_id

    @abc.abstractmethod
    def preflight(self) -> Dict[str, Any]:
        """Read-only environment & hardware connectivity check (never launches a perf run)."""

    @abc.abstractmethod
    def build_and_verify(self, trial_id: str, work_dir: str) -> Dict[str, Any]:
        """Build modified software/hardware and run functional correctness test.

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
        with open(out_path, "xb") as out:
            subprocess.run(["git", "diff", "--binary", "HEAD"], cwd=self.repo_dir, stdout=out, check=True)

    def commit(self, message: str) -> str:
        self._run("add", "-u")
        self._run("commit", "-m", message)
        return self.head_short()

    def rollback(self, base_commit: str) -> None:
        self._run("reset", "--hard", base_commit)


def _loop_state_path(run_dir: str) -> str:
    return os.path.join(run_dir, "loop_state.json")


def _find_target_metrics(ranking: Dict[str, Any], target_id: str) -> Optional[Dict[str, Any]]:
    for bucket in ("category_rankings", "family_rankings", "node_rankings"):
        for item in ranking.get(bucket, []):
            if item["target_id"] == target_id:
                return item
    return None


def _pick_global_top_target(ranking: Dict[str, Any], exclude: Optional[List[str]] = None) -> str:
    """Select highest serial-headroom target (preferring top category if larger than top family)."""
    excl = set(exclude or [])
    candidates: List[Dict[str, Any]] = []
    for bucket in ("category_rankings", "family_rankings"):
        for item in ranking.get(bucket, []):
            if item["target_id"] not in excl:
                candidates.append(item)
                break
    if not candidates:
        return ranking["recommended_top_category"]
    candidates.sort(key=lambda x: x["headroom_serial_cycles"], reverse=True)
    return candidates[0]["target_id"]


def _fresh_round_progress(ts: float) -> Dict[str, Any]:
    return {
        "sw_trials": 0,
        "sw_accepted": 0,
        "hw_trials": 0,
        "hw_accepted": 0,
        "phase_trials": 0,
        "phase_no_gain_streak": 0,
        "phase_started_ts": ts,
        "hw_rtl_approved": False,
        "approved_evidence_id": None,
        "approved_bottleneck_id": None,
        "hw_analyze_note": "",
    }


def _extract_backlog(run_dir: str, target_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    """Extract remaining actionable findings from ledger.json sorted by estimated cycles."""
    ledger_path = os.path.join(run_dir, "ledger.json")
    if not os.path.exists(ledger_path):
        return []
    ledger = _load_json(ledger_path)
    items: List[Dict[str, Any]] = []
    for tid, entry in ledger.get("targets", {}).items():
        if target_filter and tid != target_filter:
            continue
        for stage in ("SW", "HW", "MODEL"):
            st = (entry.get("stages") or {}).get(stage)
            if not st:
                continue
            for f in st.get("findings", []):
                est = int(f.get("estimated_cycles", 0))
                if est <= 0:
                    continue
                items.append(
                    {
                        "target": tid,
                        "stage": stage,
                        "item": f.get("item") or f.get("unit") or "",
                        "estimated_cycles": est,
                        "recommended_fix": f.get("recommended_fix") or f.get("recommended_change") or "",
                    }
                )
    items.sort(key=lambda x: x["estimated_cycles"], reverse=True)
    return items


def _norm_hw_subphase(sub: Optional[str]) -> str:
    """Normalize HW subphase names to 'analyze' (A1-A5) or 'optimization' (O1-O5)."""
    return "optimization" if sub == "optimization" else "analyze"


def init_loop(
    run_dir: str,
    executor_spec: str,
    config_path: Optional[str],
    source_repo: str,
    target: Optional[str] = None,
    hw_executor_spec: Optional[str] = None,
    hw_config_path: Optional[str] = None,
    hw_source_repo: Optional[str] = None,
    max_hours: float = 24.0,
    gap_pct: float = 10.0,
    min_gain_pct: float = 0.0,
    hw_min_gain_pct: float = 0.5,
    max_trials: int = 50,
    phase_max_trials: int = 3,
    phase_max_hours: float = 6.0,
    max_no_gain_streak: int = 2,
    rerank_every_rounds: int = 2,
    require_hw_approval: bool = True,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Initialize SW <-> HW co-design loop_state.json on an existing or newly created run_dir."""
    idir = active_iter_dir(run_dir)
    snap_path = os.path.join(idir, "snapshot.json")
    rank_path = os.path.join(idir, "ranking.json")
    if not os.path.exists(snap_path) or not os.path.exists(rank_path):
        raise FileNotFoundError(
            f"Run at '{run_dir}' is missing snapshot.json or ranking.json. Run Step 1 & Step 2 first."
        )
    snap = _load_json(snap_path)
    ranking = _load_json(rank_path)
    ts = now_ts if now_ts is not None else time.time()
    active_target = target or _pick_global_top_target(ranking)

    state: Dict[str, Any] = {
        "run_id": snap["run_id"],
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "started_ts": ts,
        "deadline_ts": ts + max_hours * 3600.0,
        "executor_spec": executor_spec,
        "executor_config": os.path.abspath(config_path) if config_path else None,
        "source_repo": os.path.abspath(source_repo),
        "hw_executor_spec": hw_executor_spec,
        "hw_executor_config": os.path.abspath(hw_config_path) if hw_config_path else None,
        "hw_source_repo": os.path.abspath(hw_source_repo) if hw_source_repo else None,
        "constraints": {
            "max_hours": float(max_hours),
            "gap_pct": float(gap_pct),
            "min_gain_pct": float(min_gain_pct),
            "hw_min_gain_pct": float(hw_min_gain_pct),
            "max_trials": int(max_trials),
            "phase_max_trials": int(phase_max_trials),
            "phase_max_hours": float(phase_max_hours),
            "max_no_gain_streak": int(max_no_gain_streak),
            "rerank_every_rounds": int(rerank_every_rounds),
            "require_hw_approval": bool(require_hw_approval),
        },
        "active_target": active_target,
        "phase": "SW",
        "hw_subphase": "analyze",
        "completed_rounds": 0,
        "round_progress": _fresh_round_progress(ts),
        "completed_targets": [],
        "phase_history": [],
        "baseline_e2e_cycles": snap["e2e_actual_cycles"],
        "baseline_oracle_cycles": snap["e2e_oracle_serial_cycles"],
        "trials": [],
    }
    architecture.freeze(run_dir, state)
    _save_json(_loop_state_path(run_dir), state)
    return state


def check_loop_status(
    run_dir: str, now_ts: Optional[float] = None
) -> Dict[str, Any]:
    """Evaluate two-level exit & phase-switch conditions for the SW <-> HW co-design loop."""
    state = _load_json(_loop_state_path(run_dir))
    idir = active_iter_dir(run_dir)
    snap = _load_json(os.path.join(idir, "snapshot.json"))
    ranking = _load_json(os.path.join(idir, "ranking.json"))
    ledger_path = os.path.join(run_dir, "ledger.json")
    ledger = _load_json(ledger_path) if os.path.exists(ledger_path) else {"targets": {}}

    ts = now_ts if now_ts is not None else time.time()
    c = state["constraints"]
    rp = state["round_progress"]
    remaining_sec = max(0.0, state["deadline_ts"] - ts)
    phase_elapsed_hr = max(0.0, (ts - rp["phase_started_ts"]) / 3600.0)

    e2e_act = snap["e2e_actual_cycles"]
    e2e_ora = max(1, snap["e2e_oracle_serial_cycles"])
    e2e_gap_pct = ((e2e_act - e2e_ora) / e2e_ora) * 100.0

    target_id = state["active_target"]
    t_rank = _find_target_metrics(ranking, target_id)
    t_ledger = ledger.get("targets", {}).get(target_id, {})
    t_act = t_rank["actual_cycles"] if t_rank else 0
    t_cal_ora = max(
        1,
        t_ledger.get("calibrated_oracle_cycles")
        or (t_rank["oracle_serial_cycles"] if t_rank else 1),
    )
    target_gap_pct = ((t_act - t_cal_ora) / t_cal_ora) * 100.0 if t_act > 0 else 0.0

    # Level 1: Global stop conditions
    should_stop = False
    reason = "CONTINUE"
    if ts >= state["deadline_ts"]:
        should_stop, reason = True, "STOP_TIME_LIMIT"
    elif e2e_gap_pct < c["gap_pct"]:
        should_stop, reason = True, "STOP_CONVERGED_E2E"
    elif len(state["trials"]) >= c["max_trials"]:
        should_stop, reason = True, "STOP_MAX_TRIALS"

    hw_diag = None
    try:
        bn = current_bottleneck_report(idir, target_id)
        if bn:
            hw_diag = bn.get("diagnosis")
    except (ValueError, OSError):
        hw_diag = None

    # Level 2: Target & Phase recommendations (when not globally stopped)
    recommended_action = reason
    if not should_stop:
        phase = state["phase"]
        hw_sub = _norm_hw_subphase(state.get("hw_subphase"))
        phase_exhausted = (
            rp["phase_trials"] >= c["phase_max_trials"]
            or phase_elapsed_hr >= c["phase_max_hours"]
            or rp["phase_no_gain_streak"] >= c["max_no_gain_streak"]
        )
        if t_act > 0 and target_gap_pct < c["gap_pct"]:
            recommended_action = "TARGET_CONVERGED_SWITCH_NEXT"
        elif (
            state["completed_rounds"] > 0
            and state["completed_rounds"] % max(1, c["rerank_every_rounds"]) == 0
            and rp["phase_trials"] == 0
            and phase == "SW"
            and _pick_global_top_target(ranking, exclude=state.get("completed_targets")) != target_id
        ):
            recommended_action = "RERANK_SWITCH_TARGET"
        elif phase == "SW":
            recommended_action = "SWITCH_TO_HW_ANALYZE" if phase_exhausted else "CONTINUE_SW"
        else:
            if hw_sub == "analyze":
                if hw_diag == "CONSTRAINT_BOUND":
                    recommended_action = "CONSTRAINT_BOUND_SWITCH_TO_SW_OR_NEXT"
                elif phase_exhausted:
                    try:
                        _hw_gate(run_dir, target_id, c)
                    except (ValueError, OSError):
                        recommended_action = "COLLECT_HW_EVIDENCE_OR_SWITCH_TO_SW"
                    else:
                        recommended_action = ("SWITCH_TO_SW_OR_APPROVE_HW_OPTIMIZATION"
                                              if c["require_hw_approval"] else "ENTER_HW_OPTIMIZATION")
                else:
                    recommended_action = "CONTINUE_HW_ANALYZE"
            else:
                if c["require_hw_approval"] and not rp.get("hw_rtl_approved"):
                    recommended_action = "AWAIT_HW_OPTIMIZATION_APPROVAL"
                elif phase_exhausted:
                    recommended_action = "SWITCH_TO_SW"
                else:
                    recommended_action = "CONTINUE_HW_OPTIMIZATION"

    accepted = [t for t in state["trials"] if t["status"] == "ACCEPTED"]
    rejected = [t for t in state["trials"] if t["status"].startswith("REJECTED")]

    return {
        "run_id": state["run_id"],
        "should_stop": should_stop,
        "reason": reason,
        "recommended_action": recommended_action,
        "active_target": target_id,
        "phase": state["phase"],
        "hw_subphase": _norm_hw_subphase(state.get("hw_subphase")) if state["phase"] == "HW" else None,
        "hw_diagnosis": hw_diag,
        "phase_guide": STAGE_GUIDES[state["phase"]]["name"],
        "completed_rounds": state["completed_rounds"],
        "rerank_every_rounds": c["rerank_every_rounds"],
        "phase_trials": rp["phase_trials"],
        "phase_no_gain_streak": rp["phase_no_gain_streak"],
        "remaining_hours": round(remaining_sec / 3600.0, 2),
        "e2e_actual_cycles": e2e_act,
        "e2e_oracle_cycles": e2e_ora,
        "e2e_gap_pct": round(e2e_gap_pct, 2),
        "target_actual_cycles": t_act,
        "target_calibrated_oracle_cycles": t_cal_ora,
        "target_gap_pct": round(target_gap_pct, 2),
        "stop_gap_pct": c["gap_pct"],
        "global_top_category": ranking["recommended_top_category"],
        "global_top_family": ranking["recommended_top_family"],
        "trials_total": len(state["trials"]),
        "trials_accepted": len(accepted),
        "trials_rejected": len(rejected),
        "active_target_backlog": _extract_backlog(run_dir, target_filter=target_id)[:5],
    }


def _hw_gate(run_dir: str, target: str, constraints: Dict[str, Any]) -> Dict[str, Any]:
    ledger = _load_json(os.path.join(run_dir, "ledger.json"))
    architecture.check(run_dir, _load_json(_loop_state_path(run_dir)), hardware=True)
    review = ledger["targets"].get(target, {}).get("stages", {}).get("HW") or {}
    if not review.get("dynamic_evidence"):
        raise ValueError("Record a verified HW review before approval")
    evidence = checked_review(active_iter_dir(run_dir), target, review, approve=True)
    hw_min = float(constraints.get("hw_min_gain_pct", constraints["min_gain_pct"]))
    if evidence["e2e_ceiling_pct"] < hw_min:
        raise ValueError(f"Exposed E2E ceiling ({evidence['e2e_ceiling_pct']:.2f}%) below hw_min_gain_pct ({hw_min:.2f}%)")
    if evidence["predicted_pct"] < hw_min:
        raise ValueError(f"Predicted E2E gain ({evidence['predicted_pct']:.2f}%) below hw_min_gain_pct ({hw_min:.2f}%)")
    return {**evidence, "bottleneck_id": review["bottleneck_id"]}


def advance_phase(
    run_dir: str,
    note: str = "",
    approve_hw: bool = False,
    back_to_analyze: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Transition SW -> HW/analyze, HW/analyze -> HW/optimization [--approve-hw],
    HW/optimization -> HW/analyze [--back-to-analyze, O5], or HW -> SW (completing a round).
    """
    state_path = _loop_state_path(run_dir)
    state = _load_json(state_path)
    ts = now_ts if now_ts is not None else time.time()
    rp = state["round_progress"]
    prev_phase = state["phase"]
    prev_sub = _norm_hw_subphase(state.get("hw_subphase"))
    c = state["constraints"]

    event: Dict[str, Any] = {
        "timestamp": _now_iso(),
        "target": state["active_target"],
        "from": f"{prev_phase}/{prev_sub}" if prev_phase == "HW" else prev_phase,
        "note": note,
    }

    gate = None
    if prev_phase == "HW" and not back_to_analyze:
        if approve_hw:
            gate = _hw_gate(run_dir, state["active_target"], c)
        elif prev_sub == "analyze" and not c["require_hw_approval"]:
            try:
                gate = _hw_gate(run_dir, state["active_target"], c)
            except ValueError as exc:
                event["skip_reason"] = str(exc)
            event["automatic"] = True

    target_stalled = False
    if prev_phase == "SW":
        state["phase"] = "HW"
        state["hw_subphase"] = "analyze"
        rp["phase_trials"] = 0
        rp["phase_no_gain_streak"] = 0
        rp["phase_started_ts"] = ts
        rp["hw_rtl_approved"] = False
        rp["approved_evidence_id"] = None
        rp["approved_bottleneck_id"] = None
    elif prev_phase == "HW" and back_to_analyze:
        # O5 failure attribution: return to HW/analyze (A5) to re-verify causal edges
        state["hw_subphase"] = "analyze"
        rp["hw_rtl_approved"] = False
        rp["approved_evidence_id"] = None
        rp["approved_bottleneck_id"] = None
        rp["phase_trials"] = 0
        rp["phase_no_gain_streak"] = 0
        rp["phase_started_ts"] = ts
    elif gate is not None:
        event["evidence_id"] = gate["evidence_id"]
        event["bottleneck_id"] = gate["bottleneck_id"]
        rp["approved_evidence_id"] = gate["evidence_id"]
        rp["approved_bottleneck_id"] = gate["bottleneck_id"]
        state["hw_subphase"] = "optimization"
        rp["hw_rtl_approved"] = approve_hw
        rp["hw_analyze_note"] = note
        rp["phase_trials"] = 0
        rp["phase_no_gain_streak"] = 0
        rp["phase_started_ts"] = ts
    else:
        # HW (analyze or optimization) -> SW: completes one full SW+HW co-design round
        dual_phase_zero_progress = (rp["sw_accepted"] == 0 and rp["hw_accepted"] == 0)
        state["completed_rounds"] += 1
        state["phase"] = "SW"
        state["hw_subphase"] = "analyze"
        state["round_progress"] = _fresh_round_progress(ts)
        if dual_phase_zero_progress:
            target_stalled = True
            if state["active_target"] not in state["completed_targets"]:
                state["completed_targets"].append(state["active_target"])

    event["to"] = (
        f"{state['phase']}/{state['hw_subphase']}" if state["phase"] == "HW" else state["phase"]
    )
    event["completed_rounds"] = state["completed_rounds"]
    event["target_stalled"] = target_stalled
    state["phase_history"].append(event)
    state["updated_at"] = _now_iso()
    _save_json(state_path, state)

    if (prev_phase == "HW" and state["phase"] == "SW"
            and os.path.isfile(os.path.join(run_dir, "case_meta.json"))):
        finish(run_dir, "iterations", os.path.basename(active_iter_dir(run_dir)))
    out_status = check_loop_status(run_dir, now_ts=ts)
    if out_status["should_stop"] and os.path.isfile(os.path.join(run_dir, "case_meta.json")):
        close_run(run_dir)
    if target_stalled and not out_status["should_stop"]:
        out_status["recommended_action"] = "TARGET_STALLED_SWITCH_NEXT"
    return {
        "transition": event,
        "rerank_due": (
            state["phase"] == "SW"
            and state["completed_rounds"] > 0
            and state["completed_rounds"] % max(1, c["rerank_every_rounds"]) == 0
        ),
        "target_stalled": target_stalled,
        "loop_status": out_status,
    }


def switch_target(
    run_dir: str,
    new_target: Optional[str] = None,
    mark_current_done: bool = True,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Switch active_target (manually or via global re-rank) and reset round counters to SW Phase."""
    state_path = _loop_state_path(run_dir)
    state = _load_json(state_path)
    idir = active_iter_dir(run_dir)
    ranking = _load_json(os.path.join(idir, "ranking.json"))
    ts = now_ts if now_ts is not None else time.time()

    old_target = state["active_target"]
    if mark_current_done and old_target not in state["completed_targets"]:
        state["completed_targets"].append(old_target)

    picked = new_target or _pick_global_top_target(ranking, exclude=state["completed_targets"])
    state["active_target"] = picked
    state["phase"] = "SW"
    state["hw_subphase"] = "analyze"
    state["completed_rounds"] = 0
    state["round_progress"] = _fresh_round_progress(ts)
    state["phase_history"].append(
        {
            "timestamp": _now_iso(),
            "event": "switch_target",
            "from_target": old_target,
            "to_target": picked,
        }
    )
    state["updated_at"] = _now_iso()
    _save_json(state_path, state)
    return {
        "from_target": old_target,
        "to_target": picked,
        "loop_status": check_loop_status(run_dir, now_ts=ts),
    }


def preflight_loop(run_dir: str) -> Dict[str, Any]:
    """Run read-only preflight across run state, source git repo, and pluggable executor."""
    state = _load_json(_loop_state_path(run_dir))
    status = check_loop_status(run_dir)
    architecture.check(run_dir, state, hardware=bool(state.get("hw_executor_spec")))
    check_layout(run_dir)
    managed_source(run_dir, state["source_repo"])
    git = GitGuard(state["source_repo"])
    executor = load_executor(state["executor_spec"], state.get("executor_config"))
    exec_res = executor.preflight()

    hw_preflight = None
    if state.get("hw_executor_spec"):
        hw_exec = load_executor(state["hw_executor_spec"], state.get("hw_executor_config"))
        hw_preflight = hw_exec.preflight()

    return {
        "ok": bool(exec_res.get("ok")) and (hw_preflight["ok"] if hw_preflight else True),
        "run_id": state["run_id"],
        "source_repo": state["source_repo"],
        "source_head": git.head_short(),
        "source_dirty": git.has_changes(),
        "loop_status": status,
        "executor_preflight": exec_res,
        "hw_executor_preflight": hw_preflight,
    }


def run_trial_step(
    run_dir: str,
    target: Optional[str] = None,
    summary: str = "",
    action_type: str = "sw_opt",
    applied: Optional[List[str]] = None,
    tag: str = "",
    oracle_path: Optional[str] = None,
    skip_measure: bool = False,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """Execute one atomic co-design step:
    - `model_sw_align` / `model_hw_align`: calibrate Oracle in-place (`kind='model_cal'`).
    - `sw_opt` / `hw_opt`: verify -> measure -> isolated staging diff -> accept+commit OR rollback.
    """
    valid_actions = ("sw_opt", "model_sw_align", "model_hw_align", "hw_opt")
    if action_type not in valid_actions:
        raise ValueError(f"Invalid action_type '{action_type}'. Expected one of {valid_actions}.")

    state_path = _loop_state_path(run_dir)
    state = _load_json(state_path)
    status = check_loop_status(run_dir, now_ts=now_ts)
    if status["should_stop"]:
        close_run(run_dir)
        return {"status": "SKIPPED_STOPPED", "reason": status["reason"], "loop_status": status}

    eff_target = target or state["active_target"]
    rp = state["round_progress"]
    c = state["constraints"]

    # Gate HW/optimization RTL edits on A5 OPPORTUNITY_CONFIRMED + O2 REVIEWABLE + human approval
    if action_type == "hw_opt":
        if c["require_hw_approval"] and not rp.get("hw_rtl_approved"):
            raise PermissionError(
                "HW/optimization RTL edits (`hw_opt`) require human approval first. "
                "Run `diffperf loop next-phase --run-id <id> --approve-hw` after A5 diagnosis and O2 evidence."
            )

        if state["phase"] != "HW" or _norm_hw_subphase(state.get("hw_subphase")) != "optimization" or eff_target != state["active_target"]:
            raise PermissionError("hw_opt must run in HW/optimization on the active HW target")
        ev = _hw_gate(run_dir, eff_target, c)
        evidence_id, bottleneck_id, predicted = ev["evidence_id"], ev["bottleneck_id"], ev["predicted_saving"]
        if (
            rp.get("approved_evidence_id") != evidence_id
            or rp.get("approved_bottleneck_id") != bottleneck_id
        ):
            raise PermissionError("Evidence or bottleneck report changed; renew HW approval")

    lock_id = architecture.check(run_dir, state, hardware=action_type == "hw_opt")
    trial_idx = len(state["trials"]) + 1
    safe_tag = (tag or f"{eff_target}_{action_type}_t{trial_idx}").replace(" ", "_")
    trial_id = f"trial_{trial_idx:03d}_{safe_tag}"
    component(trial_id)
    layout = check_layout(run_dir)
    if any(p.startswith("trial_") for p in layout["pending"]):
        raise ValueError("Resolve unfinished trial workspace before starting another trial")
    cleanup(run_dir)
    trial_dir = str(scratch(run_dir, trial_id))

    # Branch A: Model-SW or Model-HW Alignment (calibrates LLMCompass Oracle without HW rerun)
    if action_type in ("model_sw_align", "model_hw_align"):
        if not oracle_path:
            raise ValueError(f"`--oracle <new_oracle.json>` is required for action_type='{action_type}'.")
        iter_res = iterate_run(
            run_dir,
            oracle_path=oracle_path,
            kind="model_cal",
            tag=safe_tag,
            note=summary or action_type,
            applied_changes=list(applied or [f"{eff_target} ({action_type}): {summary}"]),
            focus_targets=[eff_target],
        )
        record: Dict[str, Any] = {
            "trial_id": trial_id,
            "timestamp": _now_iso(),
            "phase": state["phase"],
            "action_type": action_type,
            "target": eff_target,
            "summary": summary,
            "status": "ACCEPTED_MODEL_ALIGN",
            "iter_id": iter_res["iter_id"],
            "oracle_delta_cycles": iter_res["diff_from_prev"]["e2e_oracle_delta_cycles"],
            "detail": f"Calibrated Oracle ({action_type}) -> {iter_res['iter_id']}.",
        }
        rp["phase_trials"] += 1
        if state["phase"] == "SW":
            rp["sw_trials"] += 1
        else:
            rp["hw_trials"] += 1
        state["trials"].append(record)
        state["updated_at"] = _now_iso()
        _save_json(state_path, state)
        record["loop_status_after"] = check_loop_status(run_dir, now_ts=now_ts)
        if record["loop_status_after"]["should_stop"]:
            close_run(run_dir)
        return record

    # Branch B: SW or HW Optimization (requires source_repo changes + build/verify + measure)
    if action_type == "hw_opt":
        repo_path = state.get("hw_source_repo") or state["source_repo"]
        exec_spec = state.get("hw_executor_spec") or state["executor_spec"]
        exec_cfg = state.get("hw_executor_config") or state.get("executor_config")
    else:
        repo_path = state["source_repo"]
        exec_spec = state["executor_spec"]
        exec_cfg = state.get("executor_config")

    managed_source(run_dir, repo_path)
    git = GitGuard(repo_path)
    if git._run("ls-files", "--others", "--exclude-standard"):
        raise ValueError("Stage new candidate files before submitting a trial")
    if not git.has_changes():
        raise ValueError(
            f"No uncommitted candidate changes found in '{repo_path}'. "
            f"Implement one {action_type} change first before running `diffperf loop step`."
        )

    base_commit = git.head()
    os.makedirs(trial_dir, exist_ok=False)
    git.save_patch(os.path.join(trial_dir, "candidate.patch"))
    executor = load_executor(exec_spec, exec_cfg)
    executor.architecture_run_dir = run_dir
    artifact_id = executor.prepare_trial(run_dir, action_type, trial_id, state["trials"])

    record = {
        "trial_id": trial_id,
        "timestamp": _now_iso(),
        "phase": state["phase"],
        "action_type": action_type,
        "target": eff_target,
        "summary": summary,
        "applied": list(applied or [f"{eff_target} ({action_type}): {summary}"]),
        "base_commit": base_commit[:12],
        "commit": None,
        "e2e_before": status["e2e_actual_cycles"],
        "e2e_after": None,
        "gain_pct": None,
        "status": "PENDING",
        "detail": "",
    }

    if action_type == "hw_opt":
        record["evidence_id"] = evidence_id
        record["bottleneck_id"] = bottleneck_id
    def finalize():
        # XSAI generates RTL and Mill state inside its dedicated worktree.
        # Detach only ignored build directories once resource verification ends.
        if action_type == "hw_opt" and architecture.inputs(state)["xsai"]:
            for name in ("build", "out"):
                path = local(repo_path, name)
                if path.is_dir() and not git._run("ls-files", "--", name):
                    git._run("check-ignore", "-q", "--", name + "/")
                    path.rename(local(trial_dir, "generated-" + name))
        archive_trial(run_dir, record)
        state["trials"].append(record)
        state["updated_at"] = _now_iso()
        _save_json(state_path, state)
        finish(run_dir, "trials", trial_id)
        record["loop_status_after"] = check_loop_status(run_dir, now_ts=now_ts)
        if record["loop_status_after"]["should_stop"]:
            close_run(run_dir)
        return record

    # 1. Build & functional correctness verification
    ver = executor.build_and_verify(artifact_id, trial_dir)
    record["architecture_sha256"] = lock_id
    validate_outputs(trial_dir, ver)
    record["verify"] = ver
    if not ver.get("passed"):
        git.rollback(base_commit)
        record["status"] = "REJECTED_VERIFY_FAIL"
        record["detail"] = ver.get("detail", "Correctness test failed; rolled back.")
        rp["phase_trials"] += 1
        rp["phase_no_gain_streak"] += 1
        if state["phase"] == "SW":
            rp["sw_trials"] += 1
        else:
            rp["hw_trials"] += 1
        return finalize()

    architecture.check(run_dir, state, hardware=action_type == "hw_opt")
    if action_type == "hw_opt" and architecture.inputs(state)["xsai"]:
        architecture.check_rtl(run_dir, state, os.path.join(repo_path, "build", "rtl"))

    if skip_measure:
        record["status"] = "VERIFIED_ONLY"
        record["detail"] = "Correctness passed; performance measurement skipped (--skip-measure)."
        return finalize()

    # 2. Performance measurement
    meas = executor.measure(artifact_id, ver.get("artifact", ""), trial_dir, state["deadline_ts"])
    validate_outputs(trial_dir, meas)
    record["measure"] = meas
    if not meas.get("ok") or (not meas.get("log_path") and not meas.get("actual_json")):
        git.rollback(base_commit)
        record["status"] = "REJECTED_INFRA_ERROR"
        record["detail"] = meas.get("detail", "Measurement failed; rolled back.")
        return finalize()

    architecture.check(run_dir, state, hardware=action_type == "hw_opt")
    # 3. Isolated staging evaluation via diffperf iterate
    iter_kind = "uarch_opt" if action_type == "hw_opt" else "sw_opt"
    base_rank = _load_json(os.path.join(active_iter_dir(run_dir), "ranking.json"))
    t_before_m = _find_target_metrics(base_rank, eff_target)
    target_before = t_before_m["actual_cycles"] if t_before_m else 0
    with tempfile.TemporaryDirectory(dir=trial_dir, prefix="stage-") as tmpdir:
        staged_run = os.path.join(tmpdir, os.path.basename(os.path.abspath(run_dir)))
        # Staging only consumes snapshots and measurement logs.
        os.makedirs(staged_run)
        for key in ("case_meta.json", "ledger.json", "loop_state.json", "architecture.lock.json"):
            path = local(run_dir, key)
            if path.is_file():
                shutil.copy2(path, staged_run)
        active = active_iter_dir(run_dir)
        staged_iter = active_iter_dir(staged_run)
        os.makedirs(staged_iter)
        for key in ("ranking.json", "snapshot.json", "actual_snapshot.json", "oracle_snapshot.json"):
            shutil.copy2(local(active, key), staged_iter)
        staged_res = iterate_run(
            staged_run,
            log_path=meas.get("log_path"),
            actual_path=meas.get("actual_json"),
            kind=iter_kind,
            tag=safe_tag,
            note=summary,
            applied_changes=record["applied"],
            focus_targets=[eff_target],
        )
        diff_prev = staged_res["diff_from_prev"]
        old_e2e = diff_prev["e2e_actual_base_cycles"]
        new_e2e = diff_prev["e2e_actual_curr_cycles"]
        gain_pct = ((old_e2e - new_e2e) / max(1, old_e2e)) * 100.0
        staged_rank = _load_json(os.path.join(active_iter_dir(staged_run), "ranking.json"))
        t_after_m = _find_target_metrics(staged_rank, eff_target)
        target_after = t_after_m["actual_cycles"] if t_after_m else 0

    record["e2e_before"] = old_e2e
    record["e2e_after"] = new_e2e
    record["gain_pct"] = round(gain_pct, 3)
    record["target_cycles_before"] = target_before
    record["target_cycles_after"] = target_after
    record["target_saving"] = target_before - target_after

    rp["phase_trials"] += 1
    if state["phase"] == "SW":
        rp["sw_trials"] += 1
    else:
        rp["hw_trials"] += 1

    if action_type == "hw_opt":
        record.update(predicted_saving=predicted, measured_saving=old_e2e - new_e2e,
                      prediction_error=old_e2e - new_e2e - predicted)
        min_gain = float(c.get("hw_min_gain_pct", c["min_gain_pct"]))
    else:
        min_gain = float(c["min_gain_pct"])

    e2e_ok = new_e2e < old_e2e and gain_pct >= min_gain
    target_ok = (action_type != "hw_opt") or (0 < target_after < target_before)
    if e2e_ok and target_ok:
        architecture.check(run_dir, state, hardware=action_type == "hw_opt")
        if action_type == "hw_opt" and architecture.inputs(state)["xsai"]:
            architecture.check_rtl(run_dir, state, os.path.join(repo_path, "build", "rtl"))
        commit_msg = f"[DiffPerf][{eff_target}][{action_type}] {summary} (E2E {gain_pct:+.2f}%)"
        new_sha = git.commit(commit_msg)
        iter_res = iterate_run(
            run_dir,
            log_path=meas.get("log_path"),
            actual_path=meas.get("actual_json"),
            kind=iter_kind,
            tag=safe_tag,
            note=summary,
            applied_changes=record["applied"],
            focus_targets=[eff_target],
        )
        record["status"] = "ACCEPTED"
        record["commit"] = new_sha
        record["iter_id"] = iter_res["iter_id"]
        record["detail"] = f"Accepted & committed {new_sha}: E2E {old_e2e/1e6:.3f}M -> {new_e2e/1e6:.3f}M ({gain_pct:+.2f}%)."
        rp["phase_no_gain_streak"] = 0
        if state["phase"] == "SW":
            rp["sw_accepted"] += 1
        else:
            rp["hw_accepted"] += 1
    elif e2e_ok and not target_ok:
        git.rollback(base_commit)
        record["status"] = "REJECTED_NO_TARGET_GAIN"
        record["detail"] = (
            f"Rejected & rolled back: target '{eff_target}' did not improve "
            f"({target_before/1e6:.3f}M -> {target_after/1e6:.3f}M) despite E2E {gain_pct:+.2f}%."
        )
        if action_type == "hw_opt":
            record["o5_next_step"] = (
                "Inspect intermediate metrics: adjust candidate in O1, or run "
                "`diffperf loop next-phase --back-to-analyze` to revisit A5 causal edges."
            )
        rp["phase_no_gain_streak"] += 1
    else:
        git.rollback(base_commit)
        record["status"] = "REJECTED_NO_GAIN"
        record["detail"] = (
            f"Rejected & rolled back: E2E {old_e2e/1e6:.3f}M -> {new_e2e/1e6:.3f}M "
            f"({gain_pct:+.2f}% < min_gain {min_gain:.2f}%)."
        )
        if action_type == "hw_opt":
            record["o5_next_step"] = (
                "Inspect intermediate metrics: adjust candidate in O1, or run "
                "`diffperf loop next-phase --back-to-analyze` to revisit A5 causal edges."
            )
        rp["phase_no_gain_streak"] += 1

    return finalize()
