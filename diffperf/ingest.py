"""Step 1: Validate and align OracleSnapshot (LLMCompass) and ActualSnapshot (XSAI) into a DAG."""

from collections import deque
from typing import Any, Dict, List, Set

from diffperf.adapters import _split_integer_proportional
from diffperf.schema import (
    ActualSnapshot,
    AlignedNode,
    AlignedSnapshot,
    OracleNodeRecord,
    OracleSnapshot,
)


def _check_dag_acyclic(nodes: List[OracleNodeRecord]) -> List[str]:
    """Verify DAG is acyclic via Kahn's algorithm; return topological order."""
    names = [n.name for n in nodes]
    name_set = set(names)
    indeg: Dict[str, int] = {n: 0 for n in names}
    adj: Dict[str, List[str]] = {n: [] for n in names}

    for n in nodes:
        for d in n.deps:
            if d not in name_set:
                raise ValueError(f"DAG node '{n.name}' depends on unknown node '{d}'")
            adj[d].append(n.name)
            indeg[n.name] += 1

    q = deque(n for n in names if indeg[n] == 0)
    topo: List[str] = []
    while q:
        u = q.popleft()
        topo.append(u)
        for v in adj[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)

    if len(topo) != len(names):
        raise ValueError("Runtime operator DAG contains a cycle.")
    return topo


def align_snapshots(
    oracle: OracleSnapshot,
    actual: ActualSnapshot,
    run_id: str = "",
    sum_tol_ratio: float = 0.005,
) -> AlignedSnapshot:
    """Align OracleSnapshot and ActualSnapshot 1-to-1 onto the runtime DAG with conservation checks."""
    effective_run_id = run_id or oracle.run_id or actual.run_id or "unnamed_run"
    if not oracle.nodes:
        raise ValueError("OracleSnapshot contains no nodes.")
    if not actual.records:
        raise ValueError("ActualSnapshot contains no records.")

    geometry = oracle.metadata.get("matrix_reg")
    firmware = actual.metadata.get("FIRMWARE")
    if geometry and firmware and (int(firmware["rows"]), int(firmware["row_bytes"])) != (
        geometry["tensor_mn"], geometry["tensor_k_byte"]
    ):
        raise ValueError("AM firmware and Oracle matrix register geometry differ")
    topo_order = _check_dag_acyclic(oracle.nodes)
    oracle_map: Dict[str, OracleNodeRecord] = {n.name: n for n in oracle.nodes}

    # Map each actual record to its covered Oracle DAG node(s)
    node_actual_cycles: Dict[str, int] = {}
    node_source_cat: Dict[str, str] = {}
    node_boundary: Dict[str, str] = {}
    node_substages: Dict[str, Dict[str, int]] = {}
    node_disagg_flag: Dict[str, bool] = {}
    covered_nodes: Set[str] = set()
    categories_summary: List[Dict[str, Any]] = []

    for rec in actual.records:
        members = rec.member_nodes if rec.member_nodes else [rec.name]
        for m in members:
            if m not in oracle_map:
                raise ValueError(
                    f"Actual record '{rec.name}' references node '{m}' not present in Oracle DAG."
                )
            if m in covered_nodes:
                raise ValueError(
                    f"Oracle DAG node '{m}' is covered by multiple Actual records (duplicate in '{rec.name}')."
                )
            covered_nodes.add(m)

        if len(members) == 1:
            m = members[0]
            node_actual_cycles[m] = rec.actual_cycles
            node_source_cat[m] = rec.name
            node_boundary[m] = rec.timing_boundary
            node_substages[m] = dict(rec.substage_cycles)
            node_disagg_flag[m] = False
        else:
            if rec.member_weights and len(rec.member_weights) == len(members):
                weights = rec.member_weights
            else:
                weights = [max(1, oracle_map[m].serial_cycles) for m in members]
            parts = _split_integer_proportional(rec.actual_cycles, weights)
            for m, part in zip(members, parts):
                node_actual_cycles[m] = part
                node_source_cat[m] = rec.name
                node_boundary[m] = rec.timing_boundary
                node_substages[m] = {}
                node_disagg_flag[m] = True

        cat_oracle_ser = sum(oracle_map[m].serial_cycles for m in members)
        cat_oracle_pip = sum(oracle_map[m].pipelined_cycles for m in members)
        categories_summary.append(
            {
                "name": rec.name,
                "exec_stream": rec.exec_stream,
                "timing_boundary": rec.timing_boundary,
                "member_nodes": list(members),
                "actual_cycles": rec.actual_cycles,
                "oracle_serial_cycles": cat_oracle_ser,
                "oracle_pipelined_cycles": cat_oracle_pip,
            }
        )

    missing_oracle = set(oracle_map.keys()) - covered_nodes
    if missing_oracle:
        raise ValueError(
            f"Oracle DAG nodes missing from ActualSnapshot: {sorted(missing_oracle)}"
        )

    # Conservation checks
    sum_actual = sum(node_actual_cycles.values())
    sum_oracle_serial = sum(n.serial_cycles for n in oracle.nodes)
    e2e_actual = actual.e2e_actual_cycles if actual.e2e_actual_cycles > 0 else sum_actual
    e2e_oracle_serial = (
        oracle.e2e_serial_cycles if oracle.e2e_serial_cycles > 0 else sum_oracle_serial
    )
    e2e_oracle_async = (
        oracle.e2e_async_cycles
        if oracle.e2e_async_cycles > 0
        else sum(n.pipelined_cycles for n in oracle.nodes)
    )

    actual_diff_ratio = abs(sum_actual - e2e_actual) / max(1, e2e_actual)
    serial_diff_ratio = abs(sum_oracle_serial - e2e_oracle_serial) / max(1, e2e_oracle_serial)
    if actual_diff_ratio > sum_tol_ratio:
        raise ValueError(
            f"Actual sum ({sum_actual}) diverges from reported E2E actual ({e2e_actual}) "
            f"by {actual_diff_ratio * 100:.3f}% (> {sum_tol_ratio * 100:.2f}%)."
        )
    if serial_diff_ratio > sum_tol_ratio:
        raise ValueError(
            f"Oracle serial sum ({sum_oracle_serial}) diverges from reported E2E serial ({e2e_oracle_serial}) "
            f"by {serial_diff_ratio * 100:.3f}% (> {sum_tol_ratio * 100:.2f}%)."
        )

    aligned_nodes: List[AlignedNode] = []
    for o_node in oracle.nodes:
        act_c = node_actual_cycles[o_node.name]
        ser_c = o_node.serial_cycles
        pip_c = o_node.pipelined_cycles if o_node.pipelined_cycles > 0 else ser_c
        aligned_nodes.append(
            AlignedNode(
                name=o_node.name,
                exec_stream=o_node.exec_stream,
                deps=list(o_node.deps),
                family=o_node.family,
                source_category=node_source_cat[o_node.name],
                timing_boundary=node_boundary[o_node.name],
                actual_cycles=act_c,
                oracle_serial_cycles=ser_c,
                oracle_pipelined_cycles=pip_c,
                headroom_serial_cycles=max(0, act_c - ser_c),
                headroom_pipelined_cycles=max(0, act_c - pip_c),
                actual_over_serial=round(act_c / ser_c, 4) if ser_c > 0 else 0.0,
                actual_over_pipelined=round(act_c / pip_c, 4) if pip_c > 0 else 0.0,
                matrix_ideal_cycles=o_node.matrix_ideal_cycles,
                pre_convert_cycles=o_node.pre_convert_cycles,
                post_convert_cycles=o_node.post_convert_cycles,
                l2_moved_bytes=o_node.l2_moved_bytes,
                l3_moved_bytes=o_node.l3_moved_bytes,
                dram_moved_bytes=o_node.dram_moved_bytes,
                mapping=dict(o_node.mapping),
                substage_cycles=dict(node_substages[o_node.name]),
                is_disaggregated_from_category=node_disagg_flag[o_node.name],
            )
        )

    return AlignedSnapshot(
        run_id=effective_run_id,
        oracle_metadata=dict(oracle.metadata),
        actual_metadata=dict(actual.metadata),
        hardware_bw=dict(oracle.hardware_bw),
        nodes=aligned_nodes,
        categories=categories_summary,
        validation={
            "dag_acyclic": True,
            "num_dag_nodes": len(aligned_nodes),
            "num_actual_categories": len(categories_summary),
            "topo_order_len": len(topo_order),
            "sum_actual_cycles": sum_actual,
            "e2e_actual_cycles": e2e_actual,
            "actual_conservation_diff_ratio": round(actual_diff_ratio, 6),
            "sum_oracle_serial_cycles": sum_oracle_serial,
            "e2e_oracle_serial_cycles": e2e_oracle_serial,
            "serial_conservation_diff_ratio": round(serial_diff_ratio, 6),
        },
        e2e_actual_cycles=e2e_actual,
        e2e_oracle_serial_cycles=e2e_oracle_serial,
        e2e_oracle_async_cycles=e2e_oracle_async,
    )
