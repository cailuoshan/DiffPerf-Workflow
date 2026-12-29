"""PP256 layer-2 AM replay. Ranges are relative to graph nodes [72, 107)."""
import re

from diffperf.schema import ActualRecord, ActualSnapshot

# (begin, end, GGML op code) -> Oracle members. Metadata views take no kernel.
# Keep the fused boundaries intact. ingest labels Oracle-weighted splits as estimates.
OPS = {
    (0, 2, 25): ["attn_norm_rms", "attn_norm_scale"],
    (2, 3, 29): ["q_proj"],
    (4, 6, 25): ["q_norm_rms", "q_norm_scale"],
    (6, 7, 48): ["q_rope"],
    (7, 8, 29): ["v_proj"],
    (9, 10, 29): ["k_proj"],
    (11, 13, 25): ["k_norm_rms", "k_norm_scale"],
    (13, 14, 48): ["k_rope"],
    (15, 16, 42): ["k_cache_write"],
    (17, 18, 42): ["v_cache_write"],
    (24, 25, 73): ["kq", "attn_softmax", "kqv", "attention_reorder"],
    (26, 27, 29): ["o_proj"],
    (27, 28, 2): ["attn_residual"],
    (28, 30, 25): ["ffn_norm_rms", "ffn_norm_scale"],
    (30, 31, 29): ["ffn_gate"],
    (31, 32, 29): ["ffn_up"],
    (32, 33, 94): ["ffn_swiglu"],
    (33, 34, 29): ["ffn_down"],
    (34, 35, 2): ["ffn_residual"],
}


def parse_am(text, run_id, source):
    def one(prefix):
        rows = re.findall(r"^" + prefix + r" ([^\r\n]+)", text, re.M)
        if len(rows) != 1:
            raise ValueError(f"Expected one AM {prefix} row, found {len(rows)}")
        return dict(re.findall(r"(\w+)=([^\s]+)", rows[0]))

    meta = {k: one(k) for k in ("FIRMWARE", "CONFIG", "FIXTURE", "REPLAY", "SCHEDULE",
                                "CONNECTED", "MEASURE", "DIFF", "PROFILE", "COMPUTE",
                                "DISPATCH", "ROUTE")}
    if meta["FIRMWARE"].get("rows") not in {"64", "128"}:
        raise ValueError("Unsupported AM matrix rows")
    expected = {
        "FIRMWARE": dict(row_bytes=64, acc_bytes=4),
        "CONFIG": dict(scope="layer", fixture="dense", kv="xsai"),
        "REPLAY": dict(graph_sha256="244d06267e7b6a7e53d0f79e04fea2af9c65e002e9e4d77915acf4dfad4b4fb8"),
        "SCHEDULE": dict(begin=72, end=107, splits=1, xsai_q8=7),
        "MEASURE": dict(stage="pp256", part="layer"),
        "DIFF": dict(weights="channel", elements=262144, errors=0),
        "PROFILE": dict(cpu_cycles=0),
        "COMPUTE": dict(gemm_calls=7, failures=0),
        "ROUTE": dict(ame=7, prefill=7, direct=7, scalar=0, rvv=0),
    }
    for row, fields in expected.items():
        for key, value in fields.items():
            if meta[row].get(key) != str(value):
                raise ValueError(f"Unexpected {row} {key} in AM log")
    if text.count("XSAI PP256 dense channel PASS") != 1 or "warmup=0 reps=1" not in text:
        raise ValueError("Incomplete or repeated AM workload")
    records = []
    rows = re.findall(r"^AM_OP begin=(\d+) end=(\d+) op=(\d+) cycles=(\d+)\s*$", text, re.M)
    if len(rows) != len(OPS) or text.count("AM_OP begin=") != len(OPS):
        raise ValueError("Missing or duplicated AM operator samples")
    for row, (key, members) in zip(rows, OPS.items()):
        begin, end, op, cycles = map(int, row)
        if (begin, end, op) != key or cycles <= 0:
            raise ValueError(f"Unexpected AM operator {row}")
        records.append(ActualRecord(
            name="flash_attention" if op == 73 else "+".join(members),
            actual_cycles=cycles, member_nodes=members,
            exec_stream="matrix" if op in (29, 73) else "vector",
            timing_boundary="ggml-xsai fused" if len(members) > 1 else "ggml-xsai node",
            extra=dict(begin=begin+72, end=end+72, op=op)))
    layer = int(meta["MEASURE"]["cycles"])
    total = sum(r.actual_cycles for r in records)
    if total > layer or int(meta["MEASURE"]["instret"]) <= 0:
        raise ValueError("Invalid AM counters")
    meta.update(source=source, source_type="llama-bench-am", block_only=True,
                layer_cycles=layer, outside_operator_cycles=layer-total,
                timing_boundary="Sum of timed XSAI operations excluding scheduler overhead")
    return ActualSnapshot(run_id=run_id, metadata=meta, records=records, e2e_actual_cycles=total)
