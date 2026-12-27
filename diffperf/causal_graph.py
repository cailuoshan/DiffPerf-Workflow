"""Dual-Graph Causal Differential Engine (Transaction Lifecycle Tracking & Time-Proportional Attribution).

Implements HW_FLOW.md §1, §2 (HW/analyze A1-A5), and §4.2 verification semantics:
- Unified Execution Dependency Graph validation (G_E Expected vs G_A Actual) with transaction flow/resource IDs (FID/RID)
- Confluence (join-node) latest-permission timing, slack, explicit wait, and joint-control preservation
- Dual-graph alignment (supporting 1-to-many RTL split/merge and replay without double-counting work)
- A4 Diagnostic Decision Tree (endpoint diff, controlling-predecessor switch, segment Δδ attribution, and time-proportional breakdown)
- Closed-loop DAG candidate replay with bottleneck-shift detection
- A5 Diagnosis Conclusion & content-hashed Bottleneck Report archival
"""

from collections import deque
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple


EDGE_KINDS = ("control", "data", "resource", "handshake", "barrier", "feedback")
NODE_KINDS = ("normal", "split", "merge", "replay", "retry", "extra")
TIME_ATTRIBUTION_CATEGORIES = (
    "progress",
    "data_starvation",
    "resource_wait",
    "output_backpressure",
    "control_overhead",
    "unknown",
)
DIAGNOSIS_CONCLUSIONS = (
    "NEED_DATA",
    "CONSTRAINT_BOUND",
    "LOCALIZED",
    "OPPORTUNITY_CONFIRMED",
)
GRAPH_IDENTITY_FIELDS = ("run_id", "iteration", "target", "snapshot_sha256")
GRAPH_PAIR_FIELDS = (
    "workload",
    "architecture",
    "mapping",
    "cycle_domain",
    "fragment_id",
    "completion_event",
)


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require(cond: Any, reason: str) -> None:
    if not cond:
        raise ValueError(reason)


def _req_strings(obj: Any, fields: Sequence[str]) -> None:
    _require(isinstance(obj, dict), "Expected JSON object")
    for key in fields:
        _require(isinstance(obj.get(key), str) and obj[key].strip(), f"Missing or empty '{key}'")


def _req_int(obj: Dict[str, Any], key: str, minimum: int = 0) -> int:
    val = obj.get(key)
    _require(type(val) is int and val >= minimum, f"Invalid integer '{key}' (must be >= {minimum})")
    return val


def graph_identity(iter_dir: Any, target: str) -> Dict[str, str]:
    path = Path(iter_dir)
    raw = (path / "snapshot.json").read_bytes()
    return {
        "run_id": json.loads(raw)["run_id"],
        "iteration": path.name,
        "target": target,
        "snapshot_sha256": _digest(raw),
    }


# ---------------------------------------------------------------------------
# 1. Execution Dependency Graph Validation & Confluence Analysis
# ---------------------------------------------------------------------------

def _topological_order(node_ids: Sequence[str], edges: Sequence[Dict[str, Any]]) -> List[str]:
    in_deg: Dict[str, int] = {nid: 0 for nid in node_ids}
    adj: Dict[str, List[str]] = {nid: [] for nid in node_ids}
    for e in edges:
        adj[e["src"]].append(e["dst"])
        in_deg[e["dst"]] += 1
    q = deque(nid for nid in node_ids if in_deg[nid] == 0)
    order: List[str] = []
    while q:
        u = q.popleft()
        order.append(u)
        for v in adj[u]:
            in_deg[v] -= 1
            if in_deg[v] == 0:
                q.append(v)
    _require(len(order) == len(node_ids), "Execution dependency graph contains a cycle")
    return order


def _resolve_completion_node(graph: Dict[str, Any], nodes_by_id: Dict[str, Dict[str, Any]]) -> str:
    explicit = graph.get("completion_node_id")
    if explicit is not None:
        _require(explicit in nodes_by_id, f"Unknown completion_node_id '{explicit}'")
        return explicit
    comp_ev = graph["completion_event"]
    matches = [n["id"] for n in graph["nodes"] if n["event_type"] == comp_ev]
    _require(matches, f"No node matches completion_event '{comp_ev}'")
    return max(matches, key=lambda nid: nodes_by_id[nid]["time"])


def _validate_time_attribution(breakdown: Any, duration: int, side: str) -> Dict[str, int]:
    _require(isinstance(breakdown, dict) and breakdown, f"{side}: time_attribution must be a non-empty object")
    out: Dict[str, int] = {}
    for k, v in breakdown.items():
        _require(
            k in TIME_ATTRIBUTION_CATEGORIES or (isinstance(k, str) and k.startswith("joint:")),
            f"{side}: invalid time attribution category '{k}'",
        )
        _require(type(v) is int and v >= 0, f"{side}: time attribution category '{k}' must be non-negative int")
        out[k] = v
    total = sum(out.values())
    _require(
        total == duration,
        f"{side}: time-proportional attribution sum ({total}) != window duration ({duration})",
    )
    return out


def validate_graph(
    graph: Dict[str, Any],
    expected_side: Optional[str] = None,
    scope: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Validate an Execution Dependency Graph (G_E or G_A) and return normalized structure."""
    _require(isinstance(graph, dict), "Graph must be a JSON object")
    if scope is not None:
        for k, v in scope.items():
            _require(graph.get(k) == v, f"Stale or mismatched graph identity '{k}'")
    else:
        _req_strings(graph, GRAPH_IDENTITY_FIELDS)

    _req_strings(graph, GRAPH_PAIR_FIELDS + ("side", "revision", "source"))
    side = graph["side"]
    _require(side in ("expected", "actual"), f"Invalid side '{side}' (expected 'expected' or 'actual')")
    if expected_side is not None:
        _require(side == expected_side, f"Expected side '{expected_side}', got '{side}'")

    raw_nodes = graph.get("nodes")
    _require(isinstance(raw_nodes, list) and raw_nodes, f"{side}: graph must contain at least one node")
    nodes_by_id: Dict[str, Dict[str, Any]] = {}
    node_order: List[str] = []
    for raw in raw_nodes:
        _req_strings(raw, ("id", "work_key", "event_type", "unit"))
        nid = raw["id"]
        _require(nid not in nodes_by_id, f"{side}: duplicate node id '{nid}'")
        t = _req_int(raw, "time", 0)
        _require("fid" in raw and raw["fid"] is not None and str(raw["fid"]).strip(), f"{side}: node '{nid}' missing fid")
        kind = raw.get("kind", "normal")
        _require(kind in NODE_KINDS, f"{side}: node '{nid}' invalid kind '{kind}'")
        eff_work = raw.get("effective_work", 0)
        _require(type(eff_work) is int and eff_work >= 0, f"{side}: node '{nid}' invalid effective_work")
        node = dict(raw)
        node["time"] = t
        node["kind"] = kind
        node["effective_work"] = eff_work
        nodes_by_id[nid] = node
        node_order.append(nid)

    raw_edges = graph.get("edges", [])
    _require(isinstance(raw_edges, list), f"{side}: edges must be a list")
    edges: List[Dict[str, Any]] = []
    for e in raw_edges:
        _require(isinstance(e, dict), f"{side}: edge must be an object")
        src, dst = e.get("src"), e.get("dst")
        _require(src in nodes_by_id and dst in nodes_by_id, f"{side}: edge ({src} -> {dst}) references unknown node")
        _require(src != dst, f"{side}: self-loop on '{src}'")
        kind = e.get("kind")
        _require(kind in EDGE_KINDS, f"{side}: edge ({src} -> {dst}) invalid kind '{kind}'")
        lat = e.get("intrinsic_latency", 0)
        _require(type(lat) is int and lat >= 0, f"{side}: edge ({src} -> {dst}) invalid intrinsic_latency")
        edge = dict(e)
        edge["intrinsic_latency"] = lat
        edges.append(edge)

    topo = _topological_order(node_order, edges)
    comp_id = _resolve_completion_node(graph, nodes_by_id)
    start_time = graph.get("window_start_time", 0)
    _require(type(start_time) is int and start_time >= 0, f"{side}: invalid window_start_time")
    duration = nodes_by_id[comp_id]["time"] - start_time
    _require(duration >= 0, f"{side}: completion time before window_start_time")

    time_attr = None
    if graph.get("time_attribution") is not None:
        time_attr = _validate_time_attribution(graph["time_attribution"], duration, side)

    return {
        "raw": graph,
        "side": side,
        "nodes_by_id": nodes_by_id,
        "node_order": node_order,
        "topo_order": topo,
        "edges": edges,
        "completion_node_id": comp_id,
        "window_start_time": start_time,
        "duration": duration,
        "time_attribution": time_attr,
    }


def analyze_confluence(validated: Dict[str, Any]) -> Dict[str, Any]:
    """Compute latest-permission timing, slack, explicit wait, and critical paths with joint control."""
    nodes = validated["nodes_by_id"]
    edges = validated["edges"]
    comp_id = validated["completion_node_id"]

    in_edges: Dict[str, List[Dict[str, Any]]] = {nid: [] for nid in nodes}
    for e in edges:
        in_edges[e["dst"]].append(e)

    node_timing: Dict[str, Dict[str, Any]] = {}
    for nid in validated["topo_order"]:
        t_v = nodes[nid]["time"]
        incoming = in_edges[nid]
        if not incoming:
            node_timing[nid] = {
                "time": t_v,
                "t_ready": t_v,
                "explicit_wait": 0,
                "controlling_predecessors": [],
                "is_joint_control": False,
                "incoming": [],
            }
            continue

        arrivals: List[Tuple[Dict[str, Any], int, int]] = []
        for e in incoming:
            t_u = nodes[e["src"]]["time"]
            arr = t_u + e["intrinsic_latency"]
            obs = t_v - t_u
            arrivals.append((e, arr, obs))
        t_ready = max(a for _, a, _ in arrivals)
        ctrl_preds: List[str] = []
        inc_details: List[Dict[str, Any]] = []
        for e, arr, obs in arrivals:
            slack = t_ready - arr
            is_ctrl = arr == t_ready
            if is_ctrl and e["src"] not in ctrl_preds:
                ctrl_preds.append(e["src"])
            inc_details.append({
                "src": e["src"],
                "kind": e["kind"],
                "intrinsic_latency": e["intrinsic_latency"],
                "observed_interval": obs,
                "arrival_time": arr,
                "slack": slack,
                "is_controlling": is_ctrl,
            })

        node_timing[nid] = {
            "time": t_v,
            "t_ready": t_ready,
            "explicit_wait": t_v - t_ready,
            "controlling_predecessors": ctrl_preds,
            "is_joint_control": len(ctrl_preds) > 1,
            "incoming": inc_details,
        }

    # Backward traversal along ALL controlling predecessors to preserve joint control
    critical_nodes: Set[str] = {comp_id}
    critical_edges: List[Tuple[str, str]] = []
    joint_control_nodes: List[Dict[str, Any]] = []
    visited: Set[str] = {comp_id}
    q = deque([comp_id])
    while q:
        v = q.popleft()
        nt = node_timing[v]
        if nt["is_joint_control"]:
            joint_control_nodes.append({
                "node_id": v,
                "work_key": nodes[v]["work_key"],
                "event_type": nodes[v]["event_type"],
                "controlling_predecessors": list(nt["controlling_predecessors"]),
                "t_ready": nt["t_ready"],
                "time": nt["time"],
            })
        for u in nt["controlling_predecessors"]:
            critical_edges.append((u, v))
            critical_nodes.add(u)
            if u not in visited:
                visited.add(u)
                q.append(u)

    return {
        "completion_node_id": comp_id,
        "duration": validated["duration"],
        "node_timing": node_timing,
        "critical_nodes": [nid for nid in validated["topo_order"] if nid in critical_nodes],
        "critical_edges": critical_edges,
        "joint_control_nodes": joint_control_nodes,
    }


# ---------------------------------------------------------------------------
# 2. Dual-Graph Alignment & A4 Diagnostic Decision Tree
# ---------------------------------------------------------------------------

def _event_key(node: Dict[str, Any]) -> Tuple[str, str]:
    return (node["work_key"], node["event_type"])


def _key_str(key: Tuple[str, str]) -> str:
    return f"{key[0]}::{key[1]}"


def _detect_id_wraparound(val_a: Dict[str, Any], crit_nodes_a: Set[str]) -> List[str]:
    issues: List[str] = []
    raw_a = val_a["raw"]
    if raw_a.get("id_wrap_detected") is True:
        issues.append("Graph explicitly flags id_wrap_detected=true without generation disambiguation")

    # Check nodes in critical window for explicit wrap/gen_lost flags
    seen_fid_event: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for nid in val_a["topo_order"]:
        n = val_a["nodes_by_id"][nid]
        if n.get("id_wrap") is True or n.get("gen_lost") is True:
            issues.append(f"Node '{nid}' ({n['work_key']}::{n['event_type']}) lost ID generation on wraparound")
        if n.get("fid_gen") is None and n["kind"] == "normal":
            seen_fid_event.setdefault((str(n["fid"]), n["event_type"]), []).append(n)

    for (fid, ev), group in seen_fid_event.items():
        work_keys = {n["work_key"] for n in group}
        if len(work_keys) > 1 and any(n["id"] in crit_nodes_a for n in group):
            issues.append(
                f"FID '{fid}' reused across distinct work_keys {sorted(work_keys)} for event '{ev}' without fid_gen"
            )
    return issues


def _detect_ge_violations(val_e: Dict[str, Any]) -> List[str]:
    violations: List[str] = []
    raw_e = val_e["raw"]
    for v in raw_e.get("constraint_violations", []) or []:
        violations.append(str(v))
    for nid, n in val_e["nodes_by_id"].items():
        if n.get("constraint_violation"):
            violations.append(f"Node '{nid}': {n['constraint_violation']}")
    for e in val_e["edges"]:
        if e.get("constraint_violation"):
            violations.append(f"Edge ({e['src']} -> {e['dst']}): {e['constraint_violation']}")
    return violations


def diff_graphs(
    expected_graph: Dict[str, Any],
    actual_graph: Dict[str, Any],
    scope: Optional[Dict[str, str]] = None,
    tolerance: int = 0,
) -> Dict[str, Any]:
    """Run HW/analyze A4: align G_E & G_A, run confluence analysis, and execute decision tree."""
    val_e = validate_graph(expected_graph, expected_side="expected", scope=scope)
    val_a = validate_graph(actual_graph, expected_side="actual", scope=scope)

    for key in GRAPH_IDENTITY_FIELDS + GRAPH_PAIR_FIELDS:
        _require(
            expected_graph.get(key) == actual_graph.get(key),
            f"G_E vs G_A pairing mismatch on '{key}': {expected_graph.get(key)!r} != {actual_graph.get(key)!r}",
        )

    conf_e = analyze_confluence(val_e)
    conf_a = analyze_confluence(val_a)
    crit_a_set = set(conf_a["critical_nodes"])

    # Check ID wraparound and G_E legality first (HW_FLOW.md §4.2 scenarios 6 & 7)
    wrap_issues = _detect_id_wraparound(val_a, crit_a_set)
    ge_violations = _detect_ge_violations(val_e)

    # Align events by (work_key, event_type), handling 1-to-many RTL split/merge & replay
    e_by_key: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for nid in val_e["topo_order"]:
        n = val_e["nodes_by_id"][nid]
        k = _event_key(n)
        _require(k not in e_by_key, f"G_E has duplicate (work_key, event_type) '{_key_str(k)}'")
        e_by_key[k] = n

    a_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    replay_nodes: List[Dict[str, Any]] = []
    extra_nodes: List[Dict[str, Any]] = []
    for nid in val_a["topo_order"]:
        n = val_a["nodes_by_id"][nid]
        if n["kind"] in ("replay", "retry"):
            replay_nodes.append(n)
            continue
        k = _event_key(n)
        if k in e_by_key:
            a_groups.setdefault(k, []).append(n)
        else:
            extra_nodes.append(n)

    # Compute effective work accounting (count split/merge effective work once!)
    aligned_events: Dict[str, Dict[str, Any]] = {}
    a_node_to_key: Dict[str, Tuple[str, str]] = {}
    e_node_to_key: Dict[str, Tuple[str, str]] = {n["id"]: k for k, n in e_by_key.items()}
    split_groups: List[Dict[str, Any]] = []
    total_e_work = 0
    total_a_effective_work = 0
    unmatched_e_keys: List[str] = []

    for k, en in e_by_key.items():
        ks = _key_str(k)
        total_e_work += en["effective_work"]
        group = a_groups.get(k, [])
        if not group:
            unmatched_e_keys.append(ks)
            continue
        for an in group:
            a_node_to_key[an["id"]] = k
        # Representative completion time for split/merge group is max time across slices
        rep_a = max(group, key=lambda x: x["time"])
        t_e = en["time"]
        t_a = rep_a["time"]
        if len(group) > 1 or any(x["kind"] in ("split", "merge") for x in group):
            # Count logical effective work once (either logical_work or single slice's work if uniform, or en["effective_work"])
            group_eff_work = en["effective_work"] if en["effective_work"] > 0 else max(x["effective_work"] for x in group)
            total_a_effective_work += group_eff_work
            split_groups.append({
                "event_key": ks,
                "expected_node": en["id"],
                "actual_nodes": [x["id"] for x in group],
                "num_slices": len(group),
                "effective_work_counted_once": group_eff_work,
                "first_slice_time": min(x["time"] for x in group),
                "last_slice_time": t_a,
            })
        else:
            total_a_effective_work += rep_a["effective_work"]

        aligned_events[ks] = {
            "event_key": ks,
            "work_key": k[0],
            "event_type": k[1],
            "e_node_id": en["id"],
            "a_node_ids": [x["id"] for x in group],
            "rep_a_node_id": rep_a["id"],
            "t_e": t_e,
            "t_a": t_a,
            "delta": t_a - t_e,
            "explicit_wait_e": conf_e["node_timing"][en["id"]]["explicit_wait"],
            "explicit_wait_a": conf_a["node_timing"][rep_a["id"]]["explicit_wait"],
            "explicit_wait_delta": (
                conf_a["node_timing"][rep_a["id"]]["explicit_wait"]
                - conf_e["node_timing"][en["id"]]["explicit_wait"]
            ),
        }

    replay_cycles = 0
    for rn in replay_nodes:
        # Estimate replay overhead from outgoing/incoming edges involving the replay node
        nt = conf_a["node_timing"][rn["id"]]
        in_obs = max((inc["observed_interval"] for inc in nt["incoming"]), default=0)
        replay_cycles += in_obs

    split_replay_summary = {
        "expected_effective_work": total_e_work,
        "actual_effective_work_deduped": total_a_effective_work,
        "work_conserved": total_e_work == total_a_effective_work,
        "split_groups": split_groups,
        "extra_requests_count": sum(max(0, g["num_slices"] - 1) for g in split_groups) + len(extra_nodes),
        "replay_events": [
            {"node_id": rn["id"], "work_key": rn["work_key"], "event_type": rn["event_type"], "time": rn["time"], "kind": rn["kind"]}
            for rn in replay_nodes
        ],
        "replay_overhead_cycles": replay_cycles,
    }

    coverage = len(aligned_events) / max(1, len(e_by_key))
    t_e_total = conf_e["duration"]
    t_a_total = conf_a["duration"]
    delta_t = t_a_total - t_e_total

    # Build E edge lookup by aligned keys
    e_edge_keys: Set[Tuple[str, str]] = {
        (_key_str(e_node_to_key[e["src"]]), _key_str(e_node_to_key[e["dst"]]))
        for e in val_e["edges"]
    }

    # Compare controlling predecessors & compute segment Δδ along G_A critical edges
    predecessor_switches: List[Dict[str, Any]] = []
    added_critical_edges: List[Dict[str, Any]] = []
    segment_deltas: List[Dict[str, Any]] = []
    slack_changes: List[Dict[str, Any]] = []

    # Check slack changes on all aligned incoming edges (catches scenario 2: slack shrinkage without endpoint impact)
    for ks, info in aligned_events.items():
        en_id = info["e_node_id"]
        an_id = info["rep_a_node_id"]
        e_slacks = {
            _key_str(e_node_to_key[inc["src"]]): inc["slack"]
            for inc in conf_e["node_timing"][en_id]["incoming"]
        }
        for inc in conf_a["node_timing"][an_id]["incoming"]:
            src_k = a_node_to_key.get(inc["src"])
            if not src_k:
                continue
            sks = _key_str(src_k)
            if sks in e_slacks and inc["slack"] != e_slacks[sks]:
                slack_changes.append({
                    "src": sks,
                    "dst": ks,
                    "slack_e": e_slacks[sks],
                    "slack_a": inc["slack"],
                    "slack_delta": inc["slack"] - e_slacks[sks],
                })

    # Inspect critical nodes in G_A (in topological order)
    for an_id in conf_a["critical_nodes"]:
        ak = a_node_to_key.get(an_id)
        if not ak:
            continue
        ks = _key_str(ak)
        en = e_by_key[ak]
        e_ctrl_keys = sorted(
            _key_str(e_node_to_key[u]) for u in conf_e["node_timing"][en["id"]]["controlling_predecessors"]
        )
        a_ctrl_keys = sorted(
            _key_str(a_node_to_key[u]) if u in a_node_to_key else f"unaligned:{u}"
            for u in conf_a["node_timing"][an_id]["controlling_predecessors"]
        )
        if e_ctrl_keys != a_ctrl_keys:
            predecessor_switches.append({
                "node_key": ks,
                "a_node_id": an_id,
                "e_node_id": en["id"],
                "t_e": en["time"],
                "t_a": val_a["nodes_by_id"][an_id]["time"],
                "delta": val_a["nodes_by_id"][an_id]["time"] - en["time"],
                "expected_controlling_predecessors": e_ctrl_keys,
                "actual_controlling_predecessors": a_ctrl_keys,
            })

    # Compute segment Δδ along G_A critical edges
    a_edge_map: Dict[Tuple[str, str], Dict[str, Any]] = {(e["src"], e["dst"]): e for e in val_a["edges"]}
    for u_a, v_a in conf_a["critical_edges"]:
        edge_obj = a_edge_map[(u_a, v_a)]
        uk = a_node_to_key.get(u_a)
        vk = a_node_to_key.get(v_a)
        u_ks = _key_str(uk) if uk else f"unaligned:{u_a}"
        v_ks = _key_str(vk) if vk else f"unaligned:{v_a}"

        is_added = (u_ks, v_ks) not in e_edge_keys
        if is_added:
            added_critical_edges.append({
                "src": u_ks,
                "dst": v_ks,
                "a_src_id": u_a,
                "a_dst_id": v_a,
                "kind": edge_obj["kind"],
                "intrinsic_latency": edge_obj["intrinsic_latency"],
                "observed_interval": val_a["nodes_by_id"][v_a]["time"] - val_a["nodes_by_id"][u_a]["time"],
                "note": edge_obj.get("note", ""),
            })

        if uk and vk:
            d_u = aligned_events[u_ks]["delta"]
            d_v = aligned_events[v_ks]["delta"]
            dd = d_v - d_u
            role = "originating" if dd > 0 else ("pass_through" if dd == 0 else "slack_absorbed")
            segment_deltas.append({
                "src": u_ks,
                "dst": v_ks,
                "edge_kind": edge_obj["kind"],
                "delta_src": d_u,
                "delta_dst": d_v,
                "delta_diff": dd,
                "role": role,
                "added_in_actual": is_added,
            })

    # Sort segment deltas in topological order of dst
    topo_idx = {nid: i for i, nid in enumerate(val_a["topo_order"])}
    segment_deltas.sort(
        key=lambda s: (
            topo_idx.get(aligned_events[s["src"]]["rep_a_node_id"], 0),
            topo_idx.get(aligned_events[s["dst"]]["rep_a_node_id"], 0),
        )
    )

    # A4 Diagnostic Decision Tree
    if wrap_issues:
        branch = "ID_WRAPAROUND_UNKNOWN"
        suggested_diagnosis = "NEED_DATA"
    elif ge_violations:
        branch = "GE_REVISION_REQUIRED"
        suggested_diagnosis = "NEED_DATA"
    elif delta_t <= tolerance:
        branch = "NO_EXPOSED_BOTTLENECK"
        suggested_diagnosis = "CONSTRAINT_BOUND"
    elif predecessor_switches:
        branch = "PREDECESSOR_SWITCH"
        suggested_diagnosis = "LOCALIZED"
    else:
        branch = "SAME_PATH_SLOWDOWN"
        suggested_diagnosis = "LOCALIZED"

    # Build anomaly subgraph
    originating_segments = [s for s in segment_deltas if s["delta_diff"] > 0]
    pass_through_segments = [s for s in segment_deltas if s["delta_diff"] == 0]
    slack_absorbed_segments = [s for s in segment_deltas if s["delta_diff"] < 0]
    explicit_wait_increases = [
        info for info in aligned_events.values() if info["explicit_wait_delta"] > 0
    ]

    # Time-proportional attribution diff if both sides provide per-category cycle splits
    time_attr_diff = None
    if val_e["time_attribution"] is not None and val_a["time_attribution"] is not None:
        all_cats = sorted(set(val_e["time_attribution"]) | set(val_a["time_attribution"]))
        time_attr_diff = {
            cat: {
                "expected": val_e["time_attribution"].get(cat, 0),
                "actual": val_a["time_attribution"].get(cat, 0),
                "delta": val_a["time_attribution"].get(cat, 0) - val_e["time_attribution"].get(cat, 0),
            }
            for cat in all_cats
        }

    return {
        "identity": {k: expected_graph[k] for k in GRAPH_IDENTITY_FIELDS},
        "pairing": {k: expected_graph[k] for k in GRAPH_PAIR_FIELDS},
        "expected_meta": {"revision": expected_graph["revision"], "source": expected_graph["source"]},
        "actual_meta": {"revision": actual_graph["revision"], "source": actual_graph["source"]},
        "t_expected": t_e_total,
        "t_actual": t_a_total,
        "delta_t": delta_t,
        "tolerance": tolerance,
        "decision_branch": branch,
        "suggested_diagnosis": suggested_diagnosis,
        "id_wraparound_unknown": bool(wrap_issues),
        "id_wraparound_issues": wrap_issues,
        "ge_revision_required": bool(ge_violations),
        "ge_violations": ge_violations,
        "alignment": {
            "expected_nodes": len(e_by_key),
            "aligned_events": len(aligned_events),
            "coverage_ratio": round(coverage, 4),
            "unmatched_expected_events": unmatched_e_keys,
        },
        "split_replay_summary": split_replay_summary,
        "confluence": {
            "expected_critical_nodes": conf_e["critical_nodes"],
            "actual_critical_nodes": conf_a["critical_nodes"],
            "expected_joint_control_nodes": conf_e["joint_control_nodes"],
            "actual_joint_control_nodes": conf_a["joint_control_nodes"],
        },
        "predecessor_switches": predecessor_switches,
        "first_switch_node": predecessor_switches[0] if predecessor_switches else None,
        "added_critical_edges": added_critical_edges,
        "segment_deltas": segment_deltas,
        "originating_segments": originating_segments,
        "pass_through_segments": pass_through_segments,
        "slack_absorbed_segments": slack_absorbed_segments,
        "explicit_wait_increases": explicit_wait_increases,
        "slack_changes": slack_changes,
        "event_deltas": aligned_events,
        "time_attribution_diff": time_attr_diff,
    }


# ---------------------------------------------------------------------------
# 3. Closed-Loop Candidate Replay (Bottleneck Shift Detection)
# ---------------------------------------------------------------------------

def replay_candidate(
    actual_graph: Dict[str, Any],
    modifications: Dict[str, Any],
    scope: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Closed-loop DAG replay on G_A to compute candidate completion time & detect bottleneck shift."""
    val_a = validate_graph(actual_graph, expected_side="actual", scope=scope)
    base_conf = analyze_confluence(val_a)
    nodes = val_a["nodes_by_id"]

    remove_set = {
        (e["src"], e["dst"]) for e in modifications.get("remove_edges", [])
    }
    lat_overrides = {
        (e["src"], e["dst"]): int(e["intrinsic_latency"])
        for e in modifications.get("override_edge_latency", [])
    }
    wait_overrides = {
        k: int(v) for k, v in (modifications.get("override_explicit_wait") or {}).items()
    }
    time_overrides = {
        k: int(v) for k, v in (modifications.get("override_node_time") or {}).items()
    }

    # Construct modified edge list
    new_edges: List[Dict[str, Any]] = []
    in_edges: Dict[str, List[Dict[str, Any]]] = {nid: [] for nid in nodes}
    for e in val_a["edges"]:
        pair = (e["src"], e["dst"])
        if pair in remove_set:
            continue
        ne = dict(e)
        if pair in lat_overrides:
            _require(lat_overrides[pair] >= 0, "Modified intrinsic_latency must be >= 0")
            ne["intrinsic_latency"] = lat_overrides[pair]
        new_edges.append(ne)
        in_edges[ne["dst"]].append(ne)

    # Topological earliest-time propagation preserving unmodified explicit waits
    new_times: Dict[str, int] = {}
    for nid in val_a["topo_order"]:
        incoming = in_edges[nid]
        if nid in time_overrides:
            new_times[nid] = time_overrides[nid]
            continue
        if not incoming:
            new_times[nid] = nodes[nid]["time"]
            continue
        t_ready = max(new_times[e["src"]] + e["intrinsic_latency"] for e in incoming)
        base_wait = max(0, base_conf["node_timing"][nid]["explicit_wait"])
        wait = wait_overrides.get(nid, base_wait)
        _require(wait >= 0, "Modified explicit_wait must be >= 0")
        new_times[nid] = t_ready + wait

    # Build replayed graph and run confluence analysis
    cand_graph = dict(actual_graph)
    cand_graph["nodes"] = [
        dict(n, time=new_times[n["id"]]) for n in actual_graph["nodes"]
    ]
    cand_graph["edges"] = new_edges
    cand_graph.pop("time_attribution", None)  # replayed timing invalidates raw time-attribution totals

    val_cand = validate_graph(cand_graph, expected_side="actual", scope=scope)
    cand_conf = analyze_confluence(val_cand)

    base_crit_edges = set(base_conf["critical_edges"])
    cand_crit_edges = set(cand_conf["critical_edges"])
    new_limiting_edges = sorted(cand_crit_edges - base_crit_edges)
    bottleneck_shifted = bool(new_limiting_edges)

    base_dur = base_conf["duration"]
    cand_dur = cand_conf["duration"]
    return {
        "baseline_cycles": base_dur,
        "candidate_cycles": cand_dur,
        "predicted_saving": base_dur - cand_dur,
        "baseline_critical_nodes": base_conf["critical_nodes"],
        "candidate_critical_nodes": cand_conf["critical_nodes"],
        "candidate_joint_control_nodes": cand_conf["joint_control_nodes"],
        "bottleneck_shifted": bottleneck_shifted,
        "new_limiting_edges": [{"src": u, "dst": v} for u, v in new_limiting_edges],
    }


# ---------------------------------------------------------------------------
# 4. Archival, A5 Bottleneck Report, Probe Templates & Markdown Rendering
# ---------------------------------------------------------------------------

def _diagnosis_dir(iter_dir: Any, target: str) -> Path:
    return Path(iter_dir) / "hw_diagnosis" / _digest(target.encode())


def archive_graph_diff(
    iter_dir: Any,
    target: str,
    expected_graph: Dict[str, Any],
    actual_graph: Dict[str, Any],
    tolerance: int = 0,
) -> Dict[str, Any]:
    """Validate, diff, and archive G_E + G_A + diff report with content-hashed diff_id."""
    scope = graph_identity(iter_dir, target)
    diff = diff_graphs(expected_graph, actual_graph, scope=scope, tolerance=tolerance)
    payload = {
        "expected_graph": expected_graph,
        "actual_graph": actual_graph,
        "tolerance": tolerance,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    diff_id = _digest(raw)
    folder = _diagnosis_dir(iter_dir, target)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"diff_{diff_id}.json").write_bytes(raw)
    (folder / "current_diff").write_text(diff_id)
    return {**diff, "diff_id": diff_id}


def current_graph_diff(iter_dir: Any, target: str) -> Optional[Dict[str, Any]]:
    folder = _diagnosis_dir(iter_dir, target)
    pointer = folder / "current_diff"
    if not pointer.exists():
        return None
    diff_id = pointer.read_text().strip()
    _require(len(diff_id) == 64 and all(c in "0123456789abcdef" for c in diff_id), "Invalid diff_id")
    raw = (folder / f"diff_{diff_id}.json").read_bytes()
    _require(_digest(raw) == diff_id, "Graph diff archive corrupted; re-import G_E and G_A")
    payload = json.loads(raw)
    scope = graph_identity(iter_dir, target)
    diff = diff_graphs(
        payload["expected_graph"],
        payload["actual_graph"],
        scope=scope,
        tolerance=payload.get("tolerance", 0),
    )
    return {**diff, "diff_id": diff_id}


def load_current_actual_graph(iter_dir: Any, target: str) -> Dict[str, Any]:
    folder = _diagnosis_dir(iter_dir, target)
    pointer = folder / "current_diff"
    _require(pointer.exists(), "No archived graph diff for this target; run `hw-graph-diff` first")
    diff_id = pointer.read_text().strip()
    raw = (folder / f"diff_{diff_id}.json").read_bytes()
    _require(_digest(raw) == diff_id, "Graph diff archive corrupted")
    return json.loads(raw)["actual_graph"]


def record_bottleneck_report(
    iter_dir: Any,
    target: str,
    report: Dict[str, Any],
) -> Dict[str, Any]:
    """Validate and archive an A5 Diagnosis Conclusion & Bottleneck Report bound to current diff_id."""
    diff = current_graph_diff(iter_dir, target)
    _require(diff is not None, "Run `hw-graph-diff` before recording an A5 diagnosis/bottleneck report")
    _require(isinstance(report, dict), "Bottleneck report must be a JSON object")

    diagnosis = report.get("diagnosis")
    _require(
        diagnosis in DIAGNOSIS_CONCLUSIONS,
        f"Invalid diagnosis '{diagnosis}'; expected one of {DIAGNOSIS_CONCLUSIONS}",
    )
    _require(
        report.get("diff_id") == diff["diff_id"],
        "Bottleneck report diff_id must match current archived graph diff",
    )

    if diagnosis == "OPPORTUNITY_CONFIRMED":
        _require(not diff["id_wraparound_unknown"], "Cannot confirm opportunity when ID wraparound broke causality")
        _require(not diff["ge_revision_required"], "Cannot confirm opportunity when G_E has constraint violations")
        _require(report.get("ge_legality_verified") is True, "OPPORTUNITY_CONFIRMED requires ge_legality_verified=true")
        _require(diff["delta_t"] > 0, "OPPORTUNITY_CONFIRMED requires positive endpoint delay (T_A > T_E)")
        _req_strings(report, ("rtl_location", "summary"))
        earliest = _req_int(report, "earliest_legal_time", 0)
        actual_t = _req_int(report, "actual_time", 1)
        _require(actual_t > earliest, "actual_time must exceed earliest_legal_time")
        avoidable = _req_int(report, "avoidable_wait_cycles", 1)
        _require(avoidable <= diff["delta_t"], "avoidable_wait_cycles cannot exceed endpoint delta_t")
        competing = report.get("competing_explanations")
        _require(isinstance(competing, list) and competing, "OPPORTUNITY_CONFIRMED requires competing_explanations")
        metrics = report.get("expected_intermediate_metrics")
        _require(isinstance(metrics, list) and metrics, "OPPORTUNITY_CONFIRMED requires expected_intermediate_metrics")
    elif diagnosis == "CONSTRAINT_BOUND":
        _req_strings(report, ("constraint_reason", "summary"))
    elif diagnosis == "NEED_DATA":
        missing = report.get("missing_evidence")
        _require(isinstance(missing, list) and missing, "NEED_DATA requires non-empty missing_evidence list")
    elif diagnosis == "LOCALIZED":
        _req_strings(report, ("summary",))

    record = {
        **report,
        "identity": diff["identity"],
        "pairing": diff["pairing"],
        "t_expected": diff["t_expected"],
        "t_actual": diff["t_actual"],
        "delta_t": diff["delta_t"],
        "decision_branch": diff["decision_branch"],
    }
    raw = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    bid = _digest(raw)
    folder = _diagnosis_dir(iter_dir, target)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"bottleneck_{bid}.json").write_bytes(raw)
    (folder / "current_bottleneck").write_text(bid)
    return {**record, "bottleneck_id": bid}


def current_bottleneck_report(iter_dir: Any, target: str) -> Optional[Dict[str, Any]]:
    folder = _diagnosis_dir(iter_dir, target)
    pointer = folder / "current_bottleneck"
    if not pointer.exists():
        return None
    bid = pointer.read_text().strip()
    _require(len(bid) == 64 and all(c in "0123456789abcdef" for c in bid), "Invalid bottleneck_id")
    raw = (folder / f"bottleneck_{bid}.json").read_bytes()
    _require(_digest(raw) == bid, "Bottleneck report archive corrupted")
    rec = json.loads(raw)
    # Verify snapshot identity is still current
    scope = graph_identity(iter_dir, target)
    _require(rec.get("identity") == scope, "Bottleneck report is stale for current snapshot")
    return {**rec, "bottleneck_id": bid}


def graph_probe_specs(iter_dir: Any, target: str, fragment_desc: str) -> Dict[str, Dict[str, Any]]:
    """Emit paired G_E (LLMCompass) and G_A (XSAI) execution-graph probe templates."""
    scope = graph_identity(iter_dir, target)
    specs: Dict[str, Dict[str, Any]] = {}
    for side, provider in (("expected", "LLMCompass"), ("actual", "XSAI")):
        tag = _digest(json.dumps([scope, fragment_desc, side], sort_keys=True).encode())[:16]
        specs[side] = {
            "probe_id": f"hw_graph_{side}_{tag}",
            "provider": provider,
            "reason": f"Causal graph ({side}) for {fragment_desc} | {json.dumps(scope, ensure_ascii=False)}",
            "requested_fields": (
                list(GRAPH_IDENTITY_FIELDS)
                + list(GRAPH_PAIR_FIELDS)
                + [
                    "side",
                    "revision",
                    "source",
                    "nodes[].id",
                    "nodes[].work_key",
                    "nodes[].event_type",
                    "nodes[].time",
                    "nodes[].unit",
                    "nodes[].fid",
                    "nodes[].fid_gen",
                    "nodes[].rid",
                    "nodes[].rid_gen",
                    "nodes[].effective_work",
                    "nodes[].kind",
                    "edges[].src",
                    "edges[].dst",
                    "edges[].kind",
                    "edges[].intrinsic_latency",
                    "time_attribution",
                ]
            ),
            "suggested_commands": [],
        }
    return specs


def render_hw_diagnosis_md(target_id: str, diff: Optional[Dict[str, Any]], bottleneck: Optional[Dict[str, Any]]) -> List[str]:
    """Render concise HW/analyze dual-graph diagnosis section for report.md."""
    if not diff and not bottleneck:
        return []
    lines = ["", f"#### HW/analyze Causal Graph Diagnosis · `{target_id}`", ""]
    if diff:
        lines.append(
            f"- **Graph Diff `{diff['diff_id'][:12]}`**: fragment=`{diff['pairing']['fragment_id']}`, "
            f"$T_E$={diff['t_expected']} cyc vs $T_A$={diff['t_actual']} cyc "
            f"($\\Delta T$={diff['delta_t']:+} cyc), branch=`{diff['decision_branch']}`, "
            f"alignment={diff['alignment']['aligned_events']}/{diff['alignment']['expected_nodes']} "
            f"({diff['alignment']['coverage_ratio']*100:.0f}%)."
        )
        if diff.get("first_switch_node"):
            sw = diff["first_switch_node"]
            lines.append(
                f"- **First Predecessor Switch**: `{sw['node_key']}` ($\\delta$={sw['delta']:+} cyc; "
                f"expected `{', '.join(sw['expected_controlling_predecessors'])}` → "
                f"actual `{', '.join(sw['actual_controlling_predecessors'])}`)."
            )
        if diff.get("originating_segments"):
            orig_str = "; ".join(
                f"`{s['src']} → {s['dst']}` ($\\Delta\\delta$={s['delta_diff']:+})"
                for s in diff["originating_segments"][:4]
            )
            lines.append(f"- **Originating Delays ($\\Delta\\delta > 0$)**: {orig_str}")
        if diff.get("time_attribution_diff"):
            attr_parts = [
                f"{cat}={vals['actual']} ({vals['delta']:+})"
                for cat, vals in diff["time_attribution_diff"].items()
                if vals["actual"] or vals["expected"]
            ]
            if attr_parts:
                lines.append(f"- **Time-Proportional Attribution (Actual vs Expected)**: {', '.join(attr_parts)}")
    if bottleneck:
        lines.append(
            f"- **A5 Diagnosis (`{bottleneck['diagnosis']}`) · Bottleneck `{bottleneck['bottleneck_id'][:12]}`**: "
            f"{bottleneck.get('summary', '')}"
        )
        if bottleneck["diagnosis"] == "OPPORTUNITY_CONFIRMED":
            lines.append(
                f"  - RTL=`{bottleneck['rtl_location']}`, earliest_legal={bottleneck['earliest_legal_time']}, "
                f"actual={bottleneck['actual_time']}, avoidable_wait={bottleneck['avoidable_wait_cycles']} cyc."
            )
    return lines
