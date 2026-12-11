"""Step 3: Standardized Checklists, JSON Output Schemas, and Probe Templates for Stages 3A/3B/3C."""

from typing import Any, Dict, List


STAGE_CHECKLISTS: Dict[str, Dict[str, Any]] = {
    "A": {
        "name": "Stage 3A: LLMCompass Model Alignment Audit",
        "goal": (
            "Determine whether LLMCompass omits or underestimates unavoidable architectural/ISA/format "
            "overheads for the target operator, and compute Calibrated_Oracle = Oracle + delta_model_cycles."
        ),
        "primary_provider": "LLMCompass",
        "checklist": [
            "Hardware config alignment: PE array, MatrixReg size, L1D/L2/L3 capacity & bandwidth, and platform dram_bpc.",
            "ISA / dtype capability alignment: does hardware actually support the modeled op (e.g., per-block Q8 accumulate, native vfexp2, zero-cost q8_0 unpack, sin/cos compute)?",
            "Unavoidable format & conversion passes: 2-pass dynamic quantization (absmax scan + scale/narrowing cvt), multi-step f32->i16->i8 or f16->f32->bf16.",
            "Coherence & sync constraints: L1D<->L2 fence flush, MSC vs vector memory deadlock serialization, shared L2 port/bank contention.",
            "Memory access amplification: Write-Allocate RFO traffic, scatter write cache-line amplification (e.g. SET_ROWS), strided layout traffic.",
        ],
    },
    "B": {
        "name": "Stage 3B: Software & Optimal Mapping Audit",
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
        "name": "Stage 3C: XSAI Microarchitecture Bottleneck Audit",
        "goal": (
            "After model calibration and software gap isolation, attribute remaining residual gap "
            "(delta_uarch_cycles) to specific XSAI microarchitectural units using hardware counters."
        ),
        "primary_provider": "XSAI",
        "checklist": [
            "Compute engine utilization: MatrixTE issue efficiency, PE pipeline bubbles, VPU issue width & structural hazards.",
            "On-chip memory & interconnect: L1D miss/bank conflicts, L2 port/bank contention (VPU vs CUTE), L3 CHI effective bandwidth & latency.",
            "Control & sync stalls: CUTE macro-op FIFO depth (4-entry), mrelease/macquire wait cycles, MSC deadlock avoidance stalls.",
            "Off-chip memory subsystem: DRAM controller effective bandwidth, row-buffer hit rate, prefetcher behavior.",
            "Evidence gate: if hardware PMU / RTL counters are missing, emit a ProbeRequest listing exact counters and falsifiable hypotheses.",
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
        "required": ["status", "delta_uarch_cycles", "findings", "next_action"],
        "properties": {
            "status": {"type": "string", "enum": ["DONE", "BLOCKED_ON_DATA"]},
            "conclusion_summary": {"type": "string"},
            "gate_decision": {
                "type": "string",
                "enum": ["PROCEED_NEXT_STAGE", "BLOCKED_ON_DATA", "CONVERGED_SKIP_NEXT"],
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
) -> Dict[str, Any]:
    """Assemble a self-contained JSON context packet for a Stage 3A/3B/3C Auditor Agent."""
    stage_u = stage.upper()
    if stage_u not in STAGE_CHECKLISTS:
        raise ValueError(f"Unsupported stage '{stage}', expected 'A', 'B', or 'C'.")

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
        "guide": STAGE_CHECKLISTS[stage_u],
        "expected_output_schema": STAGE_RESULT_SCHEMAS[stage_u],
        "target_ranking_summary": target_rank,
        "member_node_details": member_details,
        "current_ledger_entry": ledger_entry,
        "attached_probes": attached_probes,
        "iteration_context": iteration_context or {},
        "provider_metadata": {
            "oracle": snapshot_dict.get("oracle_metadata", {}),
            "actual": snapshot_dict.get("actual_metadata", {}),
            "hardware_bw": snapshot_dict.get("hardware_bw", {}),
        },
    }
