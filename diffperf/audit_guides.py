"""S3: SW <-> HW Co-Design Checklists, JSON Output Schemas, and Audit Context Builder."""

from typing import Any, Dict, List

from diffperf.causal_graph import (
    DIAGNOSIS_CONCLUSIONS,
    EDGE_KINDS,
    GRAPH_PAIR_FIELDS,
    TIME_ATTRIBUTION_CATEGORIES,
)
from diffperf.hw_evidence import EVIDENCE, reconcile

HW_ANALYZE_STEPS = (
    "A1 / L0 (Whole target first): align work units and the measured target boundary in gap_review. Compare disjoint stages "
    "by signed cycle gap, not slowdown ratio or trace availability. Use Actual - Expected when aligned, "
    "otherwise Actual - Serial Oracle only for screening. Weighted splits and busy time are not measured gaps.",
    "Before A2, explain which large gap reaches target completion and why it outranks alternatives. "
    "Check overlap, define completion (first result, cadence or drain), include adjacent dependencies, "
    "and request missing stage timings if undecidable.",
    "A2 (Build Expected Graph G_E): recover dynamic ops & data dependencies from the real binary under fixed HW resources (scoped temporary overlay only; never feed back-pressured RTL ready signals into G_E).",
    "A3 (Rebuild Actual Graph G_A): instrument/trace the same events, work keys, and transaction lifecycle/resource IDs (FID/RID + generations) on an ephemeral probe branch; preserve split/merge/replay without double-counting effective work.",
    "L1: reuse component events in the selected window. For RVV, run diffperf.vector_trace on VecExecTrace "
    "and check coverage, physical tags, readiness, accepted transfers and retirement. Keep ambiguous joins unknown.",
    "A4 (Dual-Graph Alignment & Critical-Path Diff): run `hw-graph-diff` to compare T_A vs T_E, detect controlling-predecessor switches, isolate originating Δδ>0 segments from pass-through Δδ=0 and slack-absorbed Δδ<0, and reconcile time-proportional cycle attribution.",
    "A5 / L2: if competing causes remain, request only distinguishing signals, trigger and expected outcomes "
    "via request-probe. Instrument an isolated build, attach the result, verify unchanged timing and remove "
    "temporary hooks before acceptance. Use NEED_DATA if the causal edge remains unresolved.",
    "A5 (Causal Verification & Bottleneck Report): verify G_E legality, rule out competing explanations (and run `hw-replay` closed-loop check), then record `hw-diagnose` conclusion (NEED_DATA / CONSTRAINT_BOUND / LOCALIZED / OPPORTUNITY_CONFIRMED).",
)

HW_OPT_STEPS = (
    "O1 (Derive Candidates): from an OPPORTUNITY_CONFIRMED bottleneck report, compare RTL alternatives within the frozen limits specifying expected intermediate metrics and side effects.",
    "O2 (Closed-Loop Forecast & Approval Gate): verify 4-level joint events (demand >= blocked >= actionable >= exposed) via `hw-evidence` and closed-loop `hw-replay` / `what_if`; require both `e2e_ceiling_pct` and `predicted_pct >= hw_min_gain_pct` plus human `--approve-hw` unless initialized with `--no-hw-approval` (same evidence checks, default threshold 0.5%).",
    "O3 (Probe-Free Implementation & Local Pre-Verification): return to probe-free RTL baseline, audit shared-module side effects (e.g., ExeUnit/Mcfg, flush priority), and pass Verilator unit boundary + full-unit smoke tests before Z1.",
    "O4 (Probe-Free Paired Triple Acceptance): verify on an uninstrumented binary that functional checks pass, target cycles strictly decrease, and E2E gain meets `hw_min_gain_pct`; archive predicted_saving, measured_saving, and prediction_error.",
    "O5 (Failure Attribution Loop): if intermediate metrics did not improve or added overhead, return to O1; if intermediate metrics improved without side effects yet downstream did not respond, return to A5 (`--back-to-analyze`).",
)

FIXED_ARCHITECTURE = (
    "Mandatory architecture freeze from the approved baseline across SW, HW, probes and automatic approval. "
    "Freeze core count and clock, matrix PE geometry and peak operations per cycle by dtype, vector VLEN, lanes, "
    "FU counts and peak throughput, all cache levels (capacity, sets, ways, banks, line size), registers, "
    "issue width, bank counts, interface widths and peak bandwidth. Queue and buffer depths (including "
    "ROB, MSHRs and write buffers) and port counts may increase or decrease. Record before/after values "
    "and verify unchanged aggregate peak bandwidth. Check architecture.lock.json and generated resources. Reject drift "
    "before testing. Do not use standalone capacity or peak-BW benchmarks or architecture sweeps. "
    "Only model_hw_align may correct Oracle assumptions with zero measured speedup."
)

WORKLOAD_BANDWIDTH = (
    "Workload Effective BW: when relevant, measure L3 CHI / DRAM effective BW (`bytes / cycles`, same interface/direction/clock domain) alongside demand, queues, stalls, and compute utilization; never overwrite Oracle peak BW."
)


STAGE_GUIDES: Dict[str, Dict[str, Any]] = {
    "MODEL": {
        "name": "S3 (Model Alignment): Oracle Calibration (Model-SW / Model-HW)",
        "goal": (
            "Determine whether LLMCompass omits or underestimates unavoidable architectural/ISA/format "
            "overheads for the target operator, and compute Calibrated_Oracle = Oracle + delta_model_cycles."
        ),
        "primary_provider": "LLMCompass",
        "allowed_actions": ["model_sw_align", "model_hw_align"],
        "checklist": [
            FIXED_ARCHITECTURE,
            "Hardware config alignment: PE array, MatrixReg size, L1D/L2/L3 capacity & peak bandwidth, and platform dram_bpc.",
            "ISA / dtype capability alignment: verify native ISA support (e.g., per-block Q8 accumulate, vfexp2, q8_0 unpack, sin/cos).",
            "Unavoidable format & conversion passes: 2-pass dynamic quantization, multi-step narrowing/widening conversions.",
            "Coherence & sync constraints: L1D<->L2 fence flush, MSC vs vector memory deadlock serialization, shared L2 port/bank contention.",
        ],
    },
    "SW": {
        "name": "S3-SW: Software Analysis, Optimization & Model-SW Alignment",
        "goal": (
            "Solidify software facts (binary, flags, tiling, layout, loop structure), collect sub-stage "
            "profiles when missing, isolate atomic software optimizations (`sw_opt`), and calibrate "
            "software-side Oracle assumptions (`model_sw_align`)."
        ),
        "primary_provider": "XSAI",
        "allowed_actions": ["probe_sw", "sw_opt", "model_sw_align"],
        "checklist": [
            FIXED_ARCHITECTURE,
            "Verify execution path: record exact binary, flags, tiling, layout, and loop structure (input to G_E).",
            "Sub-stage profile gate: if node cycles cannot separate quant/pack/compute/epilogue, issue ProbeRequest (XSAI).",
            "Software optimization (`sw_opt`): check dispatch flags, tiling/reuse vs best_mapping, RVV vectorization, redundant packing/quantization.",
            "Model-SW alignment (`model_sw_align`): align unavoidable ISA/format conversion costs without counting as measured speedup.",
            "XSAI AME guardrail: any new/resized MLA/MLB/MSC buffer MUST pre-fault pages via CPU write (memset) + `fence rw, rw`.",
        ],
    },
    "HW": {
        "name": "S3-HW: Causal Dual-Graph Analysis (`HW/analyze`) & Optimization (`HW/optimization`)",
        "goal": (
            "Two-stage hardware workflow (at most 1 heavyweight probe run + 1 clean acceptance run per round): "
            "`HW/analyze` (A1-A5) compares Expected Graph G_E vs Actual Graph G_A to confirm an avoidable exposed bottleneck "
            "(OPPORTUNITY_CONFIRMED); `HW/optimization` (O1-O5) derives candidates, gates on 4-level joint evidence + closed-loop "
            "replay + configured approval policy, and verifies on a probe-free RTL baseline."
        ),
        "primary_provider": "XSAI",
        "allowed_actions": ["probe_hw", "model_hw_align", "hw_graph_diff", "hw_diagnose", "hw_evidence", "hw_opt"],
        "subphases": {
            "analyze": "HW/analyze (A1-A5): Compare whole-target stage gaps -> Select exposed gap -> Build G_E & G_A -> Dual-graph diff -> Verify legality & record Bottleneck Report.",
            "optimization": "HW/optimization (O1-O5): Derive candidates -> Closed-loop forecast & approval -> Probe-free RTL impl + Verilator smoke -> Paired triple acceptance -> O5 attribution.",
        },
        "checklist": [
            FIXED_ARCHITECTURE,
            *HW_ANALYZE_STEPS,
            *HW_OPT_STEPS,
            WORKLOAD_BANDWIDTH,
        ],
    },
}


STAGE_RESULT_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "MODEL": {
        "type": "object",
        "required": ["status", "delta_model_cycles", "findings", "next_action"],
        "properties": {
            "status": {"type": "string", "enum": ["DONE", "BLOCKED_ON_DATA"]},
            "conclusion_summary": {"type": "string"},
            "gate_decision": {
                "type": "string",
                "enum": ["PROCEED_NEXT_STAGE", "BLOCKED_ON_DATA", "CONVERGED_SKIP_NEXT"],
            },
            "delta_model_cycles": {"type": "integer", "minimum": 0},
            "calibrated_oracle_cycles": {"type": "integer", "minimum": 0},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["item", "evidence", "estimated_cycles", "recommended_fix"],
                    "properties": {
                        "item": {"type": "string"},
                        "evidence": {"type": "string"},
                        "estimated_cycles": {"type": "integer"},
                        "recommended_fix": {"type": "string"},
                    },
                },
            },
            "probe_request": {"type": "object"},
            "next_action": {"type": "string"},
        },
    },
    "SW": {
        "type": "object",
        "required": ["status", "delta_sw_cycles", "findings", "next_action"],
        "properties": {
            "status": {"type": "string", "enum": ["DONE", "BLOCKED_ON_DATA"]},
            "conclusion_summary": {"type": "string"},
            "gate_decision": {
                "type": "string",
                "enum": ["PROCEED_NEXT_STAGE", "BLOCKED_ON_DATA", "CONVERGED_SKIP_NEXT"],
            },
            "delta_sw_cycles": {"type": "integer", "minimum": 0},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["item", "evidence", "estimated_cycles", "recommended_fix"],
                    "properties": {
                        "item": {"type": "string"},
                        "evidence": {"type": "string"},
                        "estimated_cycles": {"type": "integer"},
                        "recommended_fix": {"type": "string"},
                    },
                },
            },
            "probe_request": {"type": "object"},
            "next_action": {"type": "string"},
        },
    },
    "HW": {
        "type": "object",
        "required": [
            "status",
            "delta_uarch_cycles",
            "findings",
            "next_action",
            "boundary_alignment",
            "model_sw_review",
            "unexplained",
            "hypotheses",
        ],
        "properties": {
            "status": {"type": "string", "enum": ["DONE", "BLOCKED_ON_DATA"]},
            "conclusion_summary": {"type": "string"},
            "gate_decision": {
                "type": "string",
                "enum": ["PROCEED_NEXT_STAGE", "BLOCKED_ON_DATA", "CONVERGED_SKIP_NEXT"],
            },
            "boundary_alignment": {"type": "string"},
            "model_sw_review": {"type": "string"},
            "unexplained": {"type": "string"},
            "bottleneck_id": {"type": "string"},
            "evidence_id": {"type": "string"},
            "alternative_review": {"type": "string"},
            "verification_evidence": {"type": "string"},
            "hypotheses": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": list(EVIDENCE),
                    "properties": {k: {"type": "string", "minLength": 1} for k in EVIDENCE},
                },
            },
            "delta_uarch_cycles": {"type": "integer", "minimum": 0},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["unit", "evidence", "estimated_cycles", "recommended_change"],
                    "properties": {
                        "unit": {"type": "string"},
                        "evidence": {"type": "string"},
                        "estimated_cycles": {"type": "integer"},
                        "recommended_change": {"type": "string"},
                    },
                },
            },
            "probe_requests": {"type": "array", "items": {"type": "object"}},
            "probe_request": {"type": "object"},
            "next_action": {"type": "string"},
        },
    },
}


CAUSAL_GRAPH_PLAN = {
    "pair_fields": list(GRAPH_PAIR_FIELDS),
    "edge_kinds": list(EDGE_KINDS),
    "time_attribution_categories": list(TIME_ATTRIBUTION_CATEGORIES),
    "diagnosis_conclusions": list(DIAGNOSIS_CONCLUSIONS),
    "next": (
        "Compare stage gaps across the target first. Collect paired G_E (LLMCompass) and G_A (XSAI) execution graphs with FID/RID & work_key; "
        "run `hw-graph-diff`, optionally `hw-replay`, then record A5 conclusion via `hw-diagnose`."
    ),
}


def _hw_gap_review(nodes, profile, records, oracle):
    review = reconcile(nodes, profile, records, oracle)
    # Ingest splits fused times across nodes. Keep the original counters for A1.
    categories = {n.get("source_category") for n in nodes}
    review["substage_cycles"] = {
        r["name"]: r["substage_cycles"] for r in records
        if r["name"] in categories and r.get("substage_cycles")
    }
    review["estimated_nodes"] = [n["name"] for n in nodes if n.get("is_disaggregated_from_category")]
    if "rows" in review:
        gaps = {r["label"]: r["difference"] for r in review["rows"] if r["oracle"] is not None}
    else:
        gaps = {k: v for k, v in review["node_gaps"].items() if k not in review["estimated_nodes"]}
    review["ranked_gaps"] = sorted(gaps.items(), key=lambda item: -item[1])
    return review


def build_audit_context(
    snapshot_dict: Dict[str, Any],
    ranking_dict: Dict[str, Any],
    ledger_entry: Dict[str, Any],
    target_id: str,
    stage: str,
    attached_probes: List[Dict[str, Any]],
    iteration_context: Dict[str, Any] = None,
    actual_records=(),
    oracle_nodes=(),
) -> Dict[str, Any]:
    """Assemble a self-contained JSON context packet for SW/HW/MODEL Co-Design Agents."""
    stage_u = stage.upper()
    if stage_u not in STAGE_GUIDES:
        raise ValueError(
            f"Unsupported stage '{stage}', expected 'MODEL', 'SW', or 'HW'."
        )
    guide = STAGE_GUIDES[stage_u]
    schema = STAGE_RESULT_SCHEMAS[stage_u]

    target_rank = None
    for bucket in ("family_rankings", "category_rankings", "node_rankings"):
        for item in ranking_dict.get(bucket, []):
            if item["target_id"] == target_id:
                target_rank = item
                break
        if target_rank is not None:
            break
    if target_rank is None:
        raise ValueError(f"Target '{target_id}' not found in ranking.")

    member_set = set(target_rank["member_nodes"])
    member_details = [
        n for n in snapshot_dict.get("nodes", []) if n["name"] in member_set
    ]

    return {
        "run_id": snapshot_dict.get("run_id"),
        "target_id": target_id,
        "stage": stage_u,
        "guide": guide,
        "expected_output_schema": schema,
        "target_ranking_summary": target_rank,
        "member_node_details": member_details,
        **(
            {
                "gap_review": _hw_gap_review(
                    member_details,
                    snapshot_dict.get("actual_metadata", {}).get("ame_profile"),
                    actual_records,
                    oracle_nodes,
                )
            }
            if stage_u == "HW"
            else {}
        ),
        "current_ledger_entry": ledger_entry,
        "attached_probes": attached_probes,
        "iteration_context": iteration_context or {},
        "provider_metadata": {
            "oracle": snapshot_dict.get("oracle_metadata", {}),
            "actual": snapshot_dict.get("actual_metadata", {}),
            "hardware_bw": snapshot_dict.get("hardware_bw", {}),
        },
    }
