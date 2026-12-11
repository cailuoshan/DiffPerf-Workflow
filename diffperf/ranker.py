"""Step 2: E2E Impact Ranking via Serial Headroom and 2-Stream Async DAG What-If Sensitivity."""

from math import ceil
from typing import Any, Dict, List, Set, Tuple

from diffperf.schema import AlignedNode, AlignedSnapshot


def simulate_2stream_dag(
    nodes: List[AlignedNode],
    durations: Dict[str, int],
    l3_bpc: float = 0.0,
    dram_bpc: float = 0.0,
) -> Tuple[int, int, Dict[str, Dict[str, int]]]:
    """2-stream (matrix + vector) DAG list scheduler with optional L3/DRAM BW arbitration.

    Mirrors LLMCompass/workloads/runner.py::_schedule_async_dag_segment semantics.
    Returns (makespan_cycles, bw_contention_cycles, per_node_schedule).
    """
    stream_free = {"matrix": 0, "vector": 0}
    finish_t: Dict[str, int] = {}
    intervals: List[Dict[str, Any]] = []

    for node in nodes:
        stream = "matrix" if node.exec_stream == "matrix" else "vector"
        dur = max(0, int(durations[node.name]))
        dep_finish = max((finish_t[d] for d in node.deps if d in finish_t), default=0)
        start = max(stream_free[stream], dep_finish)
        end = start + dur
        stream_free[stream] = end
        finish_t[node.name] = end
        intervals.append(
            {
                "name": node.name,
                "stream": stream,
                "start": start,
                "end": end,
                "dur": dur,
                "l3_bytes": node.l3_moved_bytes,
                "dram_bytes": node.dram_moved_bytes,
                "overlapped": 0,
                "bw_stall": 0,
            }
        )

    if not intervals:
        return 0, 0, {}

    events = sorted({iv["start"] for iv in intervals} | {iv["end"] for iv in intervals})
    makespan = 0
    total_bw_stall = 0

    for t_a, t_b in zip(events[:-1], events[1:]):
        dt = t_b - t_a
        if dt <= 0:
            continue
        active_m = None
        active_v = None
        for iv in intervals:
            if iv["start"] <= t_a and t_b <= iv["end"]:
                if iv["stream"] == "matrix":
                    active_m = iv
                else:
                    active_v = iv

        if active_m is not None and active_v is not None:
            fm = dt / active_m["dur"] if active_m["dur"] > 0 else 0.0
            fv = dt / active_v["dur"] if active_v["dur"] > 0 else 0.0
            l3_b = active_m["l3_bytes"] * fm + active_v["l3_bytes"] * fv
            dram_b = active_m["dram_bytes"] * fm + active_v["dram_bytes"] * fv
            l3_need = ceil(l3_b / l3_bpc) if (l3_bpc > 0 and l3_b > 0) else 0
            dram_need = ceil(dram_b / dram_bpc) if (dram_bpc > 0 and dram_b > 0) else 0
            dt_eff = max(dt, l3_need, dram_need)
            stall = dt_eff - dt
            total_bw_stall += stall
            active_m["overlapped"] += dt
            active_v["overlapped"] += dt
            active_m["bw_stall"] += stall
            active_v["bw_stall"] += stall
            makespan += dt_eff
        else:
            makespan += dt

    per_node = {
        iv["name"]: {
            "stream": iv["stream"],
            "start": iv["start"],
            "end": iv["end"],
            "dur": iv["dur"],
            "overlapped_cycles": iv["overlapped"],
            "bw_stall_cycles": iv["bw_stall"],
        }
        for iv in intervals
    }
    return makespan, total_bw_stall, per_node


def _eval_target_what_if(
    target_id: str,
    target_type: str,
    member_nodes: List[AlignedNode],
    all_nodes: List[AlignedNode],
    base_serial_e2e: int,
    base_async_makespan: int,
    base_durations: Dict[str, int],
    l3_bpc: float,
    dram_bpc: float,
) -> Dict[str, Any]:
    member_names: Set[str] = {n.name for n in member_nodes}
    act_sum = sum(n.actual_cycles for n in member_nodes)
    ser_oracle_sum = sum(n.oracle_serial_cycles for n in member_nodes)
    pip_oracle_sum = sum(n.oracle_pipelined_cycles for n in member_nodes)

    headroom_ser = max(0, act_sum - ser_oracle_sum)
    headroom_pip = max(0, act_sum - pip_oracle_sum)

    # Serial E2E impact
    serial_new_e2e = max(1, base_serial_e2e - headroom_ser)
    serial_gain_pct = (headroom_ser / base_serial_e2e * 100.0) if base_serial_e2e > 0 else 0.0
    serial_speedup = base_serial_e2e / serial_new_e2e

    # 2-stream Async DAG What-If: replace target's actual cycles with oracle pipelined cycles
    opt_durations = dict(base_durations)
    half_durations = dict(base_durations)
    for n in member_nodes:
        opt_durations[n.name] = min(n.actual_cycles, n.oracle_pipelined_cycles)
        half_durations[n.name] = n.actual_cycles - (max(0, n.actual_cycles - n.oracle_pipelined_cycles) // 2)

    async_opt_makespan, _, _ = simulate_2stream_dag(all_nodes, opt_durations, l3_bpc, dram_bpc)
    async_half_makespan, _, _ = simulate_2stream_dag(all_nodes, half_durations, l3_bpc, dram_bpc)

    async_saved = max(0, base_async_makespan - async_opt_makespan)
    async_gain_pct = (async_saved / base_async_makespan * 100.0) if base_async_makespan > 0 else 0.0
    async_speedup = base_async_makespan / max(1, async_opt_makespan)
    async_half_saved = max(0, base_async_makespan - async_half_makespan)

    streams = sorted({n.exec_stream for n in member_nodes})
    return {
        "target_id": target_id,
        "target_type": target_type,
        "exec_stream": streams[0] if len(streams) == 1 else "mixed",
        "member_nodes": sorted(member_names),
        "num_nodes": len(member_nodes),
        "actual_cycles": act_sum,
        "actual_share_pct": round(act_sum / base_serial_e2e * 100.0, 2) if base_serial_e2e > 0 else 0.0,
        "oracle_serial_cycles": ser_oracle_sum,
        "oracle_pipelined_cycles": pip_oracle_sum,
        "actual_over_serial": round(act_sum / ser_oracle_sum, 2) if ser_oracle_sum > 0 else 0.0,
        "actual_over_pipelined": round(act_sum / pip_oracle_sum, 2) if pip_oracle_sum > 0 else 0.0,
        "headroom_serial_cycles": headroom_ser,
        "serial_e2e_gain_pct": round(serial_gain_pct, 2),
        "serial_e2e_speedup": round(serial_speedup, 4),
        "async_e2e_saved_cycles": async_saved,
        "async_e2e_gain_pct": round(async_gain_pct, 2),
        "async_e2e_speedup": round(async_speedup, 4),
        "async_half_reduction_saved_cycles": async_half_saved,
        "on_async_critical_path": async_saved > 0,
    }


def rank_snapshot(snapshot: AlignedSnapshot, sort_by: str = "serial") -> Dict[str, Any]:
    """Compute E2E impact rankings at three granularities: kernel family, actual category, and DAG node."""
    nodes = snapshot.nodes
    l3_bpc = float(snapshot.hardware_bw.get("l3_bpc", 0.0))
    dram_bpc = float(snapshot.hardware_bw.get("dram_bpc", 0.0))

    base_serial_e2e = sum(n.actual_cycles for n in nodes)
    base_durations = {n.name: n.actual_cycles for n in nodes}
    base_async_makespan, base_bw_stall, _ = simulate_2stream_dag(
        nodes, base_durations, l3_bpc, dram_bpc
    )

    oracle_durations = {n.name: n.oracle_pipelined_cycles for n in nodes}
    oracle_async_makespan, _, _ = simulate_2stream_dag(
        nodes, oracle_durations, l3_bpc, dram_bpc
    )

    sort_key = (
        (lambda x: (x["async_e2e_saved_cycles"], x["headroom_serial_cycles"]))
        if sort_by == "async"
        else (lambda x: (x["headroom_serial_cycles"], x["async_e2e_saved_cycles"]))
    )

    # 1. Kernel-family level
    by_family: Dict[str, List[AlignedNode]] = {}
    for n in nodes:
        by_family.setdefault(n.family, []).append(n)
    family_rankings = [
        _eval_target_what_if(
            fam, "kernel_family", fam_nodes, nodes,
            base_serial_e2e, base_async_makespan, base_durations, l3_bpc, dram_bpc,
        )
        for fam, fam_nodes in by_family.items()
    ]
    family_rankings.sort(key=sort_key, reverse=True)
    for idx, item in enumerate(family_rankings, start=1):
        item["rank"] = idx

    # 2. Actual-category level (matches exact GGML reported rows, e.g. RMS_NORM 4x sum)
    by_category: Dict[str, List[AlignedNode]] = {}
    for n in nodes:
        by_category.setdefault(n.source_category, []).append(n)
    category_rankings = [
        _eval_target_what_if(
            cat, "category", cat_nodes, nodes,
            base_serial_e2e, base_async_makespan, base_durations, l3_bpc, dram_bpc,
        )
        for cat, cat_nodes in by_category.items()
    ]
    category_rankings.sort(key=sort_key, reverse=True)
    for idx, item in enumerate(category_rankings, start=1):
        item["rank"] = idx

    # 3. Fine-grained DAG node level
    node_rankings = [
        _eval_target_what_if(
            n.name, "node", [n], nodes,
            base_serial_e2e, base_async_makespan, base_durations, l3_bpc, dram_bpc,
        )
        for n in nodes
    ]
    node_rankings.sort(key=sort_key, reverse=True)
    for idx, item in enumerate(node_rankings, start=1):
        item["rank"] = idx

    return {
        "run_id": snapshot.run_id,
        "sort_by": sort_by,
        "baseline_summary": {
            "e2e_actual_serial_cycles": base_serial_e2e,
            "e2e_actual_2stream_makespan_cycles": base_async_makespan,
            "e2e_actual_2stream_bw_stall_cycles": base_bw_stall,
            "e2e_oracle_serial_cycles": snapshot.e2e_oracle_serial_cycles,
            "e2e_oracle_async_cycles": snapshot.e2e_oracle_async_cycles,
            "simulated_oracle_2stream_makespan_cycles": oracle_async_makespan,
            "overall_actual_over_serial": round(
                base_serial_e2e / max(1, snapshot.e2e_oracle_serial_cycles), 2
            ),
            "overall_actual_over_async": round(
                base_serial_e2e / max(1, snapshot.e2e_oracle_async_cycles), 2
            ),
        },
        "recommended_top_family": family_rankings[0]["target_id"] if family_rankings else None,
        "recommended_top_category": category_rankings[0]["target_id"] if category_rankings else None,
        "recommended_top_node": node_rankings[0]["target_id"] if node_rankings else None,
        "family_rankings": family_rankings,
        "category_rankings": category_rankings,
        "node_rankings": node_rankings,
    }
