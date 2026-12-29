"""Adapters to convert existing CSV/log artifacts into standard Oracle/Actual JSON contracts."""

import csv
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from diffperf.schema import (
    ActualRecord,
    ActualSnapshot,
    OracleNodeRecord,
    OracleSnapshot,
)


# Canonical 26-node Qwen3 Transformer Block DAG aligned with llama.cpp (-fa 0, split_norm_scale=True)
# and LLMCompass/workloads/qwen3.py.
QWEN3_26_NODE_DAG: List[Tuple[str, str, List[str], str]] = [
    ("attn_norm_rms", "vector", [], "rmsnorm_family"),
    ("attn_norm_scale", "vector", ["attn_norm_rms"], "norm_scale_family"),
    ("q_proj", "matrix", ["attn_norm_scale"], "q8_linear_family"),
    ("q_norm_rms", "vector", ["q_proj"], "rmsnorm_family"),
    ("q_norm_scale", "vector", ["q_norm_rms"], "norm_scale_family"),
    ("q_rope", "vector", ["q_norm_scale"], "rope_family"),
    ("v_proj", "matrix", ["attn_norm_scale"], "q8_linear_family"),
    ("k_proj", "matrix", ["attn_norm_scale"], "q8_linear_family"),
    ("k_norm_rms", "vector", ["k_proj"], "rmsnorm_family"),
    ("k_norm_scale", "vector", ["k_norm_rms"], "norm_scale_family"),
    ("k_rope", "vector", ["k_norm_scale"], "rope_family"),
    ("k_cache_write", "vector", ["k_rope"], "kv_cache_write_family"),
    ("v_cache_write", "vector", ["v_proj"], "kv_cache_write_family"),
    ("kq", "matrix", ["q_rope", "k_cache_write"], "attn_bf16_family"),
    ("attn_softmax", "vector", ["kq"], "softmax_family"),
    ("kqv", "matrix", ["attn_softmax", "v_cache_write"], "attn_bf16_family"),
    ("attention_reorder", "vector", ["kqv"], "memory_reorder_family"),
    ("o_proj", "matrix", ["attention_reorder"], "q8_linear_family"),
    ("attn_residual", "vector", ["o_proj"], "residual_add_family"),
    ("ffn_norm_rms", "vector", ["attn_residual"], "rmsnorm_family"),
    ("ffn_norm_scale", "vector", ["ffn_norm_rms"], "norm_scale_family"),
    ("ffn_gate", "matrix", ["ffn_norm_scale"], "q8_linear_family"),
    ("ffn_up", "matrix", ["ffn_norm_scale"], "q8_linear_family"),
    ("ffn_swiglu", "vector", ["ffn_gate", "ffn_up"], "swiglu_family"),
    ("ffn_down", "matrix", ["ffn_swiglu"], "q8_linear_family"),
    ("ffn_residual", "vector", ["ffn_down"], "residual_add_family"),
]

# Category-to-node expansion rules (with proportional element weights for Qwen3-0.6B: D=1024, Hq*dh=2048, Hkv*dh=1024)
QWEN3_CATEGORY_EXPANSION: Dict[str, Tuple[List[str], List[float]]] = {
    "RMS_NORM (4x sum)": (
        ["attn_norm_rms", "q_norm_rms", "k_norm_rms", "ffn_norm_rms"],
        [1.0, 2.0, 1.0, 1.0],
    ),
    "ADD (2x residual sum)": (
        ["attn_residual", "ffn_residual"],
        [1.0, 1.0],
    ),
}


def _split_integer_proportional(total: int, weights: List[float]) -> List[int]:
    """Split an integer total across weights while preserving exact sum."""
    if not weights:
        return []
    w_sum = sum(weights)
    raw = [total * (w / w_sum) for w in weights]
    floored = [int(x) for x in raw]
    remainder = total - sum(floored)
    frac_order = sorted(
        range(len(weights)),
        key=lambda i: raw[i] - floored[i],
        reverse=True,
    )
    for idx in frac_order[:remainder]:
        floored[idx] += 1
    return floored


def adapt_compare_csv(
    csv_path: str,
    run_id: str,
    actual_col: str = "baseline_actual_m_cycles",
    layers: int = 3,
) -> Tuple[OracleSnapshot, ActualSnapshot]:
    """Convert an existing Oracle-vs-Actual compare CSV into standard OracleSnapshot + ActualSnapshot."""
    abs_csv = os.path.abspath(csv_path)
    rows_by_name: Dict[str, Dict[str, str]] = {}
    summary_row: Dict[str, str] = {}

    with open(abs_csv, "r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        if actual_col not in (reader.fieldnames or []):
            raise ValueError(
                f"Column '{actual_col}' not found in {abs_csv}. Available: {reader.fieldnames}"
            )
        for row in reader:
            name = row["node_or_category"].strip()
            if name.startswith("End-to-End Makespan"):
                summary_row = row
            else:
                rows_by_name[name] = row

    # Build node-level Oracle records in canonical DAG order
    oracle_by_node: Dict[str, OracleNodeRecord] = {}
    actual_records: List[ActualRecord] = []

    dag_meta: Dict[str, Tuple[str, List[str], str]] = {
        name: (stream, deps, family)
        for name, stream, deps, family in QWEN3_26_NODE_DAG
    }

    for cat_name, row in rows_by_name.items():
        actual_cycles = int(round(float(row[actual_col]) * 1e6))
        serial_cycles = int(round(float(row["serial_cold_cycles"])))
        pipelined_cycles = int(round(float(row["async_op_cold_cycles"])))
        stream = row["exec_stream"].strip()
        boundary = row.get("timing_boundary", "GGML node").strip()

        if cat_name in QWEN3_CATEGORY_EXPANSION:
            members, weights = QWEN3_CATEGORY_EXPANSION[cat_name]
            ser_parts = _split_integer_proportional(serial_cycles, weights)
            pip_parts = _split_integer_proportional(pipelined_cycles, weights)
            actual_records.append(
                ActualRecord(
                    name=cat_name,
                    actual_cycles=actual_cycles,
                    timing_boundary=boundary,
                    exec_stream=stream,
                    member_nodes=list(members),
                    member_weights=list(weights),
                )
            )
            for m_name, s_c, p_c in zip(members, ser_parts, pip_parts):
                m_stream, m_deps, m_family = dag_meta[m_name]
                oracle_by_node[m_name] = OracleNodeRecord(
                    name=m_name,
                    exec_stream=m_stream,
                    deps=list(m_deps),
                    family=m_family,
                    serial_cycles=s_c,
                    pipelined_cycles=p_c,
                    repeat=layers,
                    source_category=cat_name,
                )
        else:
            if cat_name not in dag_meta:
                dag_meta[cat_name] = (stream, [], "other")
            m_stream, m_deps, m_family = dag_meta[cat_name]
            actual_records.append(
                ActualRecord(
                    name=cat_name,
                    actual_cycles=actual_cycles,
                    timing_boundary=boundary,
                    exec_stream=m_stream,
                    member_nodes=[cat_name],
                    member_weights=[1.0],
                )
            )
            oracle_by_node[cat_name] = OracleNodeRecord(
                name=cat_name,
                exec_stream=m_stream,
                deps=list(m_deps),
                family=m_family,
                serial_cycles=serial_cycles,
                pipelined_cycles=pipelined_cycles,
                repeat=layers,
                source_category=cat_name,
            )

    # Order Oracle nodes according to canonical DAG first, then any extra nodes
    ordered_oracle_nodes: List[OracleNodeRecord] = []
    seen = set()
    for name, _, _, _ in QWEN3_26_NODE_DAG:
        if name in oracle_by_node:
            ordered_oracle_nodes.append(oracle_by_node[name])
            seen.add(name)
    for name, rec in oracle_by_node.items():
        if name not in seen:
            ordered_oracle_nodes.append(rec)

    e2e_serial = (
        int(round(float(summary_row["serial_cold_cycles"])))
        if summary_row
        else sum(n.serial_cycles for n in ordered_oracle_nodes)
    )
    e2e_async = (
        int(round(float(summary_row["async_op_cold_cycles"])))
        if summary_row
        else sum(n.pipelined_cycles for n in ordered_oracle_nodes)
    )
    e2e_actual = (
        int(round(float(summary_row[actual_col]) * 1e6))
        if summary_row
        else sum(r.actual_cycles for r in actual_records)
    )

    oracle_snap = OracleSnapshot(
        run_id=run_id,
        provider="LLMCompass",
        metadata={
            "source_type": "compare_csv_adapter",
            "source_path": abs_csv,
            "layers": layers,
            "dag_template": "QWEN3_26_NODE_DAG",
            "note": "Adapted from compare CSV; attach LLMCompass JSON probe for full tile mapping & byte breakdown.",
        },
        nodes=ordered_oracle_nodes,
        e2e_serial_cycles=e2e_serial,
        e2e_async_cycles=e2e_async,
        hardware_bw={
            "l3_bpc": 32.0,
            "dram_bpc": 25.6,
        },
    )

    actual_snap = ActualSnapshot(
        run_id=run_id,
        provider="XSAI",
        metadata={
            "source_type": "compare_csv_adapter",
            "source_path": abs_csv,
            "actual_col": actual_col,
            "layers": layers,
        },
        records=actual_records,
        e2e_actual_cycles=e2e_actual,
    )
    return oracle_snap, actual_snap


def _parse_kv_tokens(text: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for tok in text.strip().split():
        if "=" not in tok:
            continue
        k, v = tok.split("=", 1)
        if re.fullmatch(r"-?\d+", v):
            out[k] = int(v)
        else:
            try:
                out[k] = float(v)
            except ValueError:
                out[k] = v
    return out


def adapt_xsai_log(
    log_path: str,
    run_id: str,
    source_label: Optional[str] = None,
) -> ActualSnapshot:
    """Parse an XSAI llama-bench log (supporting both -fa 0 and -fa 1) into ActualSnapshot."""
    abs_log = os.path.abspath(log_path)
    with open(abs_log, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()

    if "llama-bench-am Qwen3-" in text or "AM_OP begin=" in text:
        from diffperf.bench_am import parse_am
        return parse_am(text, run_id, source_label or abs_log)

    # Launch command & GGML_AME_* environment flags
    cmd_m = re.search(r"(/bin/llama-bench[^\r\n]+)", text)
    cmd_str = cmd_m.group(1).strip() if cmd_m else ""
    env_flags: Dict[str, str] = {}
    for m in re.finditer(r"export\s+'?(GGML_[A-Z0-9_]+)=([^'\r\n]+)'?", text):
        env_flags[m.group(1)] = m.group(2).strip()

    bench_m = re.search(r"^(\|\s*qwen3[^\r\n]+)$", text, re.M)
    bench_row = bench_m.group(1).strip() if bench_m else ""
    build_m = re.search(r"^build:\s*(.+)$", text, re.M)
    llama_build = build_m.group(1).strip() if build_m else ""

    # [AME_PROFILE]
    ame_profile: Dict[str, Dict[str, Any]] = {"calls": {}, "cycles": {}, "derived": {}}
    for section in ("calls", "cycles", "derived"):
        m = re.search(rf"^\[AME_PROFILE\] {section} (.+)$", text, re.M)
        if m:
            ame_profile[section] = _parse_kv_tokens(m.group(1))

    # [AME_FLASH_ATTN_PROFILE] (multiple calls across layers -> sum numeric counters)
    fa_profiles: List[Dict[str, Any]] = []
    for m in re.finditer(r"^\[AME_FLASH_ATTN_PROFILE\] (.+)$", text, re.M):
        fa_profiles.append(_parse_kv_tokens(m.group(1)))
    fa_profile_sum: Dict[str, Any] = {}
    if fa_profiles:
        fa_profile_sum["calls"] = len(fa_profiles)
        for p in fa_profiles:
            for k, v in p.items():
                if isinstance(v, (int, float)):
                    fa_profile_sum[k] = fa_profile_sum.get(k, 0) + v
                else:
                    fa_profile_sum[k] = v

    # [GGML_XSAI_OP_PROFILE]
    sum_m = re.search(r"^\[GGML_XSAI_OP_PROFILE\] summary (.+)$", text, re.M)
    if not sum_m:
        raise ValueError(f"Missing '[GGML_XSAI_OP_PROFILE] summary' in {abs_log}")
    ggml_summary = _parse_kv_tokens(sum_m.group(1))

    op_totals: List[Dict[str, Any]] = []
    for m in re.finditer(
        r"^\[GGML_XSAI_OP_PROFILE\] op rank=(\d+) op=(\S+) calls=(\d+) cycles=(\d+)",
        text,
        re.M,
    ):
        op_totals.append(
            {
                "rank": int(m.group(1)),
                "op": m.group(2),
                "calls": int(m.group(3)),
                "cycles": int(m.group(4)),
            }
        )

    name_entries: List[Dict[str, Any]] = []
    for m in re.finditer(
        r"^\[GGML_XSAI_OP_PROFILE\] name rank=(\d+) name=(.+?) op=(\S+) calls=(\d+) cycles=(\d+)(.*)$",
        text,
        re.M,
    ):
        name_entries.append(
            {
                "rank": int(m.group(1)),
                "ggml_name": m.group(2),
                "ggml_op": m.group(3),
                "calls": int(m.group(4)),
                "cycles": int(m.group(5)),
                "extra": _parse_kv_tokens(m.group(6)),
            }
        )

    direct_map: Dict[Tuple[str, str], Tuple[str, str]] = {
        ("ffn_gate", "MUL_MAT"): ("ffn_gate", "matrix"),
        ("ffn_out", "MUL_MAT"): ("ffn_down", "matrix"),
        ("ffn_up", "MUL_MAT"): ("ffn_up", "matrix"),
        ("Qcur", "MUL_MAT"): ("q_proj", "matrix"),
        ("(unnamed)", "MUL_MAT"): ("o_proj", "matrix"),
        ("Vcur", "MUL_MAT"): ("v_proj", "matrix"),
        ("Kcur", "MUL_MAT"): ("k_proj", "matrix"),
        ("kq", "MUL_MAT"): ("kq", "matrix"),
        ("kqv", "MUL_MAT"): ("kqv", "matrix"),
        ("kq_soft_max_ext", "SOFT_MAX"): ("attn_softmax", "vector"),
        ("kqv_out", "CONT"): ("attention_reorder", "vector"),
        ("ffn_swiglu", "GLU"): ("ffn_swiglu", "vector"),
        ("Qcur", "ROPE"): ("q_rope", "vector"),
        ("Kcur", "ROPE"): ("k_rope", "vector"),
        ("Qcur_normed", "MUL"): ("q_norm_scale", "vector"),
        ("Kcur_normed", "MUL"): ("k_norm_scale", "vector"),
        ("attn_norm", "MUL"): ("attn_norm_scale", "vector"),
        ("ffn_norm", "MUL"): ("ffn_norm_scale", "vector"),
        ("l_out", "ADD"): ("ffn_residual", "vector"),
        ("ffn_inp", "ADD"): ("attn_residual", "vector"),
    }

    records: List[ActualRecord] = []
    k_cache_sub: Dict[str, int] = {}
    v_cache_sub: Dict[str, int] = {}
    excluded: Dict[str, int] = {}

    for e in name_entries:
        key = (e["ggml_name"], e["ggml_op"])
        if key == ("__fattn__", "FLASH_ATTN_EXT"):
            records.append(
                ActualRecord(
                    name="flash_attn",
                    actual_cycles=e["cycles"],
                    timing_boundary="GGML node (fused FA)",
                    exec_stream="matrix",
                    member_nodes=["kq", "attn_softmax", "kqv", "attention_reorder"],
                    member_weights=[],
                    substage_cycles={
                        k: int(v)
                        for k, v in fa_profile_sum.items()
                        if isinstance(v, int) and k not in ("calls", "qk_tiles", "pv_tiles")
                    },
                    extra={
                        "ggml_name": e["ggml_name"],
                        "ggml_op": e["ggml_op"],
                        "calls": e["calls"],
                    },
                )
            )
        elif key == ("norm", "RMS_NORM"):
            records.append(
                ActualRecord(
                    name="RMS_NORM (4x sum)",
                    actual_cycles=e["cycles"],
                    timing_boundary="GGML node",
                    exec_stream="vector",
                    member_nodes=[
                        "attn_norm_rms",
                        "q_norm_rms",
                        "k_norm_rms",
                        "ffn_norm_rms",
                    ],
                    member_weights=[1.0, 2.0, 1.0, 1.0],
                    substage_cycles={},
                    extra={
                        "ggml_name": e["ggml_name"],
                        "ggml_op": e["ggml_op"],
                        "calls": e["calls"],
                    },
                )
            )
        elif e["ggml_op"] == "SET_ROWS" and e["ggml_name"].startswith("cache_k_"):
            k_cache_sub[e["ggml_name"]] = e["cycles"]
        elif e["ggml_op"] == "SET_ROWS" and e["ggml_name"].startswith("cache_v_"):
            v_cache_sub[e["ggml_name"]] = e["cycles"]
        elif key in direct_map:
            node_name, stream = direct_map[key]
            ext = {
                "ggml_name": e["ggml_name"],
                "ggml_op": e["ggml_op"],
                "calls": e["calls"],
            }
            ext.update(e["extra"])
            records.append(
                ActualRecord(
                    name=node_name,
                    actual_cycles=e["cycles"],
                    timing_boundary="GGML node",
                    exec_stream=stream,
                    member_nodes=[node_name],
                    member_weights=[1.0],
                    substage_cycles={},
                    extra=ext,
                )
            )
        else:
            excluded[f"{e['ggml_name'].strip()} ({e['ggml_op']})"] = e["cycles"]

    if k_cache_sub:
        records.append(
            ActualRecord(
                name="k_cache_write",
                actual_cycles=sum(k_cache_sub.values()),
                timing_boundary="GGML node",
                exec_stream="vector",
                member_nodes=["k_cache_write"],
                member_weights=[1.0],
                substage_cycles=k_cache_sub,
                extra={"ggml_op": "SET_ROWS", "calls": len(k_cache_sub)},
            )
        )
    if v_cache_sub:
        records.append(
            ActualRecord(
                name="v_cache_write",
                actual_cycles=sum(v_cache_sub.values()),
                timing_boundary="GGML node",
                exec_stream="vector",
                member_nodes=["v_cache_write"],
                member_weights=[1.0],
                substage_cycles=v_cache_sub,
                extra={"ggml_op": "SET_ROWS", "calls": len(v_cache_sub)},
            )
        )

    e2e_block = sum(r.actual_cycles for r in records)
    total_reported = int(ggml_summary.get("cycles", e2e_block))
    if abs((e2e_block + sum(excluded.values())) - total_reported) > 10:
        raise ValueError(
            f"Log cycle conservation failed: block({e2e_block}) + excluded({sum(excluded.values())}) != {total_reported}"
        )

    return ActualSnapshot(
        run_id=run_id,
        provider="XSAI",
        metadata={
            "source_type": "xsai_llama_log_direct_export",
            "source": source_label or abs_log,
            "llama_build": llama_build,
            "cmd": cmd_str,
            "env_flags": env_flags,
            "benchmark_row": bench_row,
            "ggml_profile_summary": ggml_summary,
            "ggml_op_totals": op_totals,
            "ame_profile": ame_profile,
            "ame_flash_attn_profile": fa_profile_sum,
            "excluded_non_block_nodes": excluded,
            "block_only": True,
        },
        records=records,
        e2e_actual_cycles=e2e_block,
    )
