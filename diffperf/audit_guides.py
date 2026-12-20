"""Step 3: SW <-> HW Co-Design Checklists, JSON Output Schemas, and Audit Context Builder."""

from typing import Any, Dict, List

from diffperf.hw_evidence import EVIDENCE, reconcile

GAP_REVIEW = (
    "Reconcile signed Actual - Serial Oracle across matched nodes, calls, work, timing boundaries, and overlap; never sum nested counters or apportion family profiles to nodes.",
    "Check model omissions, software mapping/reuse, and instrumentation effects against source/history before proposing HW mechanisms.",
    "Collect paired disjoint RTL + model windows per `dynamic_plan` (`hw-evidence`), quantifying 4-level joint cycles (`demand >= blocked >= actionable >= exposed`); never infer joint events from marginal counts.",
    "Propose one falsifiable mechanism per anomaly with alternatives and rejection criteria (or `hypotheses=[]` for boundary-only probes); require verified evidence before findings or What-If.",
)

FIXED_ARCHITECTURE = (
    "Match Oracle to deployed build evidence first (`model_hw_align`, zero measured speedup); keep capacity, bank counts, PE geometry, bus widths, and peak BW fixed (no capacity/peak-BW microbenchmarks or resizing)."
)

WORKLOAD_BANDWIDTH = (
    "When relevant, measure workload L3 CHI / DRAM effective BW (`bytes / cycles`, same interface/direction/clock domain) alongside demand, queues, stalls, and compute utilization; never overwrite Oracle peak BW."
)


STAGE_CHECKLISTS: Dict[str, Dict[str, Any]] = {
    "A": {
        "name": "Model Alignment Audit (Model-SW / Model-HW)",
        "goal": (
            "Determine whether LLMCompass omits or underestimates unavoidable architectural/ISA/format "
            "overheads for the target operator, and compute Calibrated_Oracle = Oracle + delta_model_cycles."
        ),
        "primary_provider": "LLMCompass",
        "checklist": [
            FIXED_ARCHITECTURE,
            "Hardware config alignment: PE array, MatrixReg size, L1D/L2/L3 capacity & peak bandwidth, and platform dram_bpc.",
            "ISA / dtype capability alignment: does hardware actually support the modeled op (e.g., per-block Q8 accumulate, native vfexp2, zero-cost q8_0 unpack, sin/cos compute)?",
            "Unavoidable format & conversion passes: 2-pass dynamic quantization (absmax scan + scale/narrowing cvt), multi-step f32->i16->i8 or f16->f32->bf16.",
            "Coherence & sync constraints: L1D<->L2 fence flush, MSC vs vector memory deadlock serialization, shared L2 port/bank contention.",
            "Memory access amplification: Write-Allocate RFO traffic, scatter write cache-line amplification (e.g. SET_ROWS), strided layout traffic.",
        ],
    },
    "B": {
        "name": "SW Phase: Software & Optimal Mapping Audit",
        "goal": (
            "Given Calibrated_Oracle, inspect llama.cpp kernel implementation and runtime profile against "
            "LLMCompass best_mapping to isolate software optimization gap (delta_sw_cycles)."
        ),
        "primary_provider": "XSAI",
        "checklist": [
            "Dispatch & feature flags: verify expected execution path and flags (GGML_AME_PACKED_Q8, WHOLE_K_Q8, WHOLE_K_BF16, MSCT, double-buffer pipeline).",
            "Tiling & reuse vs best_mapping: compare actual tile sizes, loop order, L2/L3 reuse, redundant pack_a/pack_b, repeated quantization, per-call malloc/memset.",
            "Vectorization & library calls: check RVV utilization vs scalar fallbacks, scalar transcendental calls (expf/sinf/cosf), strided vlse/vsse bottlenecks.",
            "XSAI AME correctness guardrail: any proposed workspace resize or new MLA/MLB/MSC buffer MUST pre-fault pages via CPU write (memset) + `fence rw, rw` before matrix instructions (XSAI hardware does not support matrix page-fault recovery / reports invalid badaddr).",
            "Evidence gate: if node-level cycles cannot separate quant/pack/tile_call/scale/store, emit a ProbeRequest for XSAI (e.g., GGML_AME_PROFILE=1 or rdcycle instrumentation).",
        ],
    },
    "C": {
        "name": "HW Phase: XSAI Microarchitecture Bottleneck Audit",
        "goal": (
            "After model calibration and software gap isolation, test whether evidence supports attribution of a residual gap "
            "(delta_uarch_cycles) to specific XSAI microarchitectural units using hardware counters."
        ),
        "primary_provider": "XSAI",
        "checklist": [
            FIXED_ARCHITECTURE,
            *GAP_REVIEW,
            WORKLOAD_BANDWIDTH,
            "Compute engine utilization: MatrixTE issue efficiency, PE pipeline bubbles, VPU issue width & structural hazards.",
            "On-chip memory & interconnect: L1D miss/bank conflicts, L2 port/bank contention (VPU vs CUTE), L3 CHI queueing and latency.",
            "Control & sync stalls: CUTE macro-op FIFO depth (4-entry), mrelease/macquire wait cycles, MSC deadlock avoidance stalls.",
            "Off-chip memory subsystem: DRAM controller stalls, row-buffer hit rate, prefetcher behavior.",
            "Evidence gate: if hardware PMU / RTL counters are missing, emit a ProbeRequest listing only the missing evidence for this gap.",
        ],
    },
}


CO_DESIGN_PHASE_GUIDES: Dict[str, Dict[str, Any]] = {
    "SW": {
        "name": "Step 3 (SW Phase): Software Optimization & Model-SW Alignment",
        "goal": (
            "Profile sub-stages of the active target operator, isolate and optimize software "
            "bottlenecks (sw_opt), and calibrate software-side modeling assumptions in LLMCompass "
            "(model_sw_align) until phase budget expires or marginal gain converges."
        ),
        "allowed_actions": ["probe_sw", "sw_opt", "model_sw_align"],
        "checklist": [
            "Sub-stage profile gate: if node cycles cannot separate quant/pack/compute/epilogue, issue ProbeRequest (XSAI).",
            "Software optimization (sw_opt): check dispatch flags, tiling/reuse vs best_mapping, RVV vectorization, redundant packing/quantization.",
            "Model-SW alignment (model_sw_align): check fused vs unfused op semantics, ISA op counts (e.g. no vfexp2 / Zvfbfmin), multi-step conversion, coherence flush.",
            "XSAI AME guardrail: any new/resized MLA/MLB/MSC buffer MUST pre-fault pages via CPU write (memset) + `fence rw, rw`.",
        ],
    },
    "HW": {
        "name": "Step 3 (HW Phase): Fast-Path uArch Diagnosis & Slow-Path RTL Co-Design",
        "goal": (
            "Fast path (automated): verify architecture, reconcile Actual and Oracle, test alternatives, collect targeted PMU/RTL counters, perform Model-HW alignment "
            "(model_hw_align), and run LLMCompass What-If gain estimation. "
            "Slow path (approval-gated): if What-If proves significant E2E gain, apply RTL "
            "microarchitecture optimization (hw_opt) and return to SW Phase to exploit new HW."
        ),
        "allowed_actions": ["probe_hw", "model_hw_align", "hw_whatif", "hw_opt"],
        "subphases": {
            "fast": "Automated: align fixed configuration + explain gaps + targeted counters + implementation What-If.",
            "slow": "Approval-gated: modify XSAI RTL & rebuild Palladium image, then return to SW Phase.",
        },
        "checklist": [
            FIXED_ARCHITECTURE,
            *GAP_REVIEW,
            WORKLOAD_BANDWIDTH,
            "Hardware counter gate: if PMU / RTL counters are missing, emit ProbeRequest (XSAI) for missing boundaries or a discriminating test.",
            "Model-HW alignment (model_hw_align): calibrate measured arbitration stalls, PE bubbles, FIFO backpressure or sync overhead in LLMCompass.",
            "What-If gate: verify unchanged architecture parameters and quantify predicted E2E speedup of proposed uArch change before requesting slow-path RTL approval.",
            "Slow-path RTL optimization (hw_opt): only execute after human approval; once validated, switch back to SW Phase.",
        ],
    },
}


STAGE_RESULT_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "A": {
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
    "B": {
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
    "C": {
        "type": "object",
        "required": ["status", "delta_uarch_cycles", "findings", "next_action",
                     "boundary_alignment", "model_sw_review", "unexplained", "hypotheses"],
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
            "evidence_id": {"type": "string"},
            "alternative_review": {"type": "string"},
            "verification_evidence": {"type": "string"},
            "hypotheses": {"type": "array", "items": {
                "type": "object", "required": list(EVIDENCE),
                "properties": {k: {"type": "string", "minLength": 1} for k in EVIDENCE}}},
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


def build_audit_context(
    snapshot_dict: Dict[str, Any],
    ranking_dict: Dict[str, Any],
    ledger_entry: Dict[str, Any],
    target_id: str,
    stage: str,
    attached_probes: List[Dict[str, Any]],
    iteration_context: Dict[str, Any] = None,
    actual_records=(), oracle_nodes=(),
) -> Dict[str, Any]:
    """Assemble a self-contained JSON context packet for SW/HW Co-Design Auditor Agents."""
    stage_u = stage.upper()
    if stage_u in CO_DESIGN_PHASE_GUIDES:
        guide = CO_DESIGN_PHASE_GUIDES[stage_u]
        schema = STAGE_RESULT_SCHEMAS["B" if stage_u == "SW" else "C"]
    elif stage_u in STAGE_CHECKLISTS:
        guide = STAGE_CHECKLISTS[stage_u]
        schema = STAGE_RESULT_SCHEMAS[stage_u]
    else:
        raise ValueError(
            f"Unsupported stage/phase '{stage}', expected 'SW', 'HW', 'A', 'B', or 'C'."
        )

    # Locate target metrics in ranking (check family -> category -> node)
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
        **({"gap_review": reconcile(member_details, snapshot_dict.get("actual_metadata", {}).get("ame_profile"),
                                    actual_records, oracle_nodes)} if stage_u in ("HW", "C") else {}),
        "current_ledger_entry": ledger_entry,
        "attached_probes": attached_probes,
        "iteration_context": iteration_context or {},
        "provider_metadata": {
            "oracle": snapshot_dict.get("oracle_metadata", {}),
            "actual": snapshot_dict.get("actual_metadata", {}),
            "hardware_bw": snapshot_dict.get("hardware_bw", {}),
        },
    }
