"""Step 3 & Step 4: Attribution Ledger, Probe Management, Markdown Reporting, and Cross-Run Diff."""

import json
import os
import shutil
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from diffperf.storage import component, local, iteration, check_layout, transient
from diffperf.schema import ProbeRequest
from diffperf.causal_graph import (
    current_bottleneck_report,
    current_graph_diff,
    render_hw_diagnosis_md,
)
from diffperf.hw_evidence import render_hw_review_md, validate_hw_review


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _save_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _find_target_in_ranking(ranking: Dict[str, Any], target_id: str) -> Dict[str, Any]:
    for bucket in ("family_rankings", "category_rankings", "node_rankings"):
        for item in ranking.get(bucket, []):
            if item["target_id"] == target_id:
                return item
    raise ValueError(f"Target '{target_id}' not found in ranking.")


def _load_case_meta(run_dir: str) -> Optional[Dict[str, Any]]:
    meta_path = os.path.join(run_dir, "case_meta.json")
    if os.path.exists(meta_path):
        return _load_json(meta_path)
    return None


def active_iter_dir(run_dir: str) -> str:
    """Return the active iteration directory (runs/<id>/iterations/<current_iter>)."""
    meta = _load_case_meta(run_dir)
    if meta and meta.get("current_iter"):
        return str(iteration(run_dir))
    default_iter = str(local(run_dir, "iterations", "iter_001_baseline"))
    if os.path.isdir(default_iter):
        return default_iter
    # Direct iter dir (e.g. when generating iter_report.md inside iterations/iter_NNN/)
    if os.path.exists(os.path.join(run_dir, "snapshot.json")) or os.path.exists(
        os.path.join(run_dir, "ranking.json")
    ):
        return run_dir
    return default_iter


def ensure_initial_iteration(
    run_dir: str,
    run_id: str,
    ranking: Dict[str, Any],
    tag: str = "baseline",
    note: str = "Initial snapshot",
) -> Dict[str, Any]:
    """Initialize case_meta.json at iter_001 for a newly created run."""
    meta = _load_case_meta(run_dir)
    if meta is not None:
        # Refresh current iter summary in case rank was re-run
        curr_id = meta.get("current_iter")
        for idx, it in enumerate(meta.get("iterations", [])):
            if it["iter_id"] == curr_id:
                meta["iterations"][idx] = _iter_summary_entry(
                    curr_id, it.get("kind", "baseline"), it.get("note", note), ranking
                )
        meta["updated_at"] = _now_iso()
        _save_json(os.path.join(run_dir, "case_meta.json"), meta)
        return meta
    iter_id = f"iter_001_{component(tag)}"
    os.makedirs(os.path.join(run_dir, "iterations", iter_id), exist_ok=True)
    meta = {
        "case_id": run_id,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "current_iter": iter_id,
        "iterations": [_iter_summary_entry(iter_id, "baseline", note, ranking)],
    }
    _save_json(os.path.join(run_dir, "case_meta.json"), meta)
    return meta


def load_or_init_ledger(run_dir: str, ranking: Dict[str, Any]) -> Dict[str, Any]:
    ledger_path = os.path.join(run_dir, "ledger.json")
    if os.path.exists(ledger_path):
        return _load_json(ledger_path)

    ledger = {
        "run_id": ranking["run_id"],
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "targets": {},
        "probes": [],
    }
    _save_json(ledger_path, ledger)
    return ledger


def ensure_target_entry(
    ledger: Dict[str, Any], ranking: Dict[str, Any], target_id: str
) -> Dict[str, Any]:
    targets = ledger.setdefault("targets", {})
    if target_id not in targets:
        info = _find_target_in_ranking(ranking, target_id)
        total_gap = max(0, info["actual_cycles"] - info["oracle_serial_cycles"])
        targets[target_id] = {
            "target_id": target_id,
            "target_type": info["target_type"],
            "member_nodes": info["member_nodes"],
            "actual_cycles": info["actual_cycles"],
            "oracle_serial_cycles": info["oracle_serial_cycles"],
            "oracle_pipelined_cycles": info["oracle_pipelined_cycles"],
            "initial_gap_cycles": total_gap,
            "calibrated_oracle_cycles": info["oracle_serial_cycles"],
            "waterfall": {
                "delta_model_cycles": 0,
                "delta_sw_cycles": 0,
                "delta_uarch_cycles": 0,
                "residual_cycles": total_gap,
            },
            "status": "PENDING",
            "stages": {"MODEL": None, "SW": None, "HW": None},
            "history": [],
        }
    return targets[target_id]


def _normalize_stage_key(stage: str) -> str:
    s = stage.upper()
    if s not in ("MODEL", "SW", "HW"):
        raise ValueError(f"Invalid stage '{stage}'. Must be 'MODEL', 'SW', or 'HW'.")
    return s


def record_stage_result(
    run_dir: str,
    target_id: str,
    stage: str,
    result: Dict[str, Any],
    force: bool = False,
) -> Dict[str, Any]:
    """Record a MODEL/SW/HW attribution result into ledger.json."""
    stage_u = _normalize_stage_key(stage)

    ranking = _load_json(os.path.join(active_iter_dir(run_dir), "ranking.json"))
    ledger = load_or_init_ledger(run_dir, ranking)
    entry = ensure_target_entry(ledger, ranking, target_id)

    if stage_u == "HW":
        remaining = entry["initial_gap_cycles"] - sum(
            entry["waterfall"][k] for k in ("delta_model_cycles", "delta_sw_cycles")
        )
        result = validate_hw_review(active_iter_dir(run_dir), target_id, result, remaining)
    status = result.get("status", "DONE")
    entry["stages"][stage_u] = dict(result)
    wf = entry["waterfall"]

    if stage_u == "MODEL":
        wf["delta_model_cycles"] = int(result.get("delta_model_cycles", 0))
        entry["calibrated_oracle_cycles"] = (
            entry["oracle_serial_cycles"] + wf["delta_model_cycles"]
        )
    elif stage_u == "SW":
        wf["delta_sw_cycles"] = int(result.get("delta_sw_cycles", 0))
    elif stage_u == "HW":
        wf["delta_uarch_cycles"] = int(result.get("delta_uarch_cycles", 0))

    wf["residual_cycles"] = (
        entry["initial_gap_cycles"]
        - wf["delta_model_cycles"]
        - wf["delta_sw_cycles"]
        - wf["delta_uarch_cycles"]
    )

    if status == "BLOCKED_ON_DATA":
        entry["status"] = f"{stage_u}_BLOCKED_ON_DATA"
    elif stage_u == "HW" and status == "DONE":
        entry["status"] = "CLOSED"
    else:
        entry["status"] = f"{stage_u}_DONE"

    entry["history"].append(
        {
            "timestamp": _now_iso(),
            "event": f"record_{stage_u}",
            "status": entry["status"],
        }
    )
    ledger["updated_at"] = _now_iso()
    _save_json(os.path.join(run_dir, "ledger.json"), ledger)
    return entry


def create_probe_request(run_dir: str, probe: ProbeRequest) -> str:
    """Persist a standardized ProbeRequest under the owning iteration and mark target blocked."""
    ranking = _load_json(os.path.join(active_iter_dir(run_dir), "ranking.json"))
    ledger = load_or_init_ledger(run_dir, ranking)
    entry = ensure_target_entry(ledger, ranking, probe.target)

    component(probe.probe_id)
    if any(p["probe_id"] == probe.probe_id for p in ledger.get("probes", [])):
        raise ValueError("Duplicate probe ID")
    owner = iteration(run_dir)
    probes_dir = local(owner, "probes")
    os.makedirs(probes_dir, exist_ok=True)
    req_path = os.path.join(probes_dir, f"req_{probe.probe_id}.json")
    request = dict(probe.to_dict(), owner=owner.name)
    _save_json(req_path, request)

    ledger.setdefault("probes", []).append(request)
    entry["status"] = f"{probe.stage.upper()}_BLOCKED_ON_DATA"
    entry["history"].append(
        {
            "timestamp": _now_iso(),
            "event": "probe_requested",
            "probe_id": probe.probe_id,
            "provider": probe.provider,
        }
    )
    ledger["updated_at"] = _now_iso()
    _save_json(os.path.join(run_dir, "ledger.json"), ledger)
    return req_path


def attach_probe_result(
    run_dir: str, probe_id: str, result_file: str
) -> Dict[str, Any]:
    """Attach an external provider's probe result JSON, fulfilling the ProbeRequest."""
    ledger_path = os.path.join(run_dir, "ledger.json")
    if not os.path.exists(ledger_path):
        raise FileNotFoundError(f"Ledger not found at {ledger_path}")
    ledger = _load_json(ledger_path)

    matched = None
    for p in ledger.get("probes", []):
        if p["probe_id"] == probe_id:
            matched = p
            break
    if matched is None:
        raise ValueError(f"Probe '{probe_id}' not found in ledger.")

    component(probe_id)
    owner = iteration(run_dir, matched.get("owner"))
    probes_dir = local(owner, "probes")
    os.makedirs(probes_dir, exist_ok=True)
    dst_path = str(local(probes_dir, f"res_{probe_id}.json"))
    if os.path.abspath(result_file) != os.path.abspath(dst_path):
        shutil.copyfile(result_file, dst_path)

    # Validate JSON readable
    _load_json(dst_path)

    matched["status"] = "FULFILLED"
    matched["result_path"] = dst_path
    req_path = os.path.join(probes_dir, f"req_{probe_id}.json")
    if os.path.exists(req_path):
        _save_json(req_path, matched)

    target_entry = ledger.get("targets", {}).get(matched["target"])
    if target_entry is not None:
        stage_u = matched["stage"].upper()
        target_entry["status"] = f"{stage_u}_READY_TO_RESUME"
        target_entry["history"].append(
            {
                "timestamp": _now_iso(),
                "event": "probe_fulfilled",
                "probe_id": probe_id,
                "result_path": dst_path,
            }
        )

    ledger["updated_at"] = _now_iso()
    _save_json(ledger_path, ledger)
    return matched


def get_attached_probes(run_dir: str, target_id: str) -> List[Dict[str, Any]]:
    ledger_path = os.path.join(run_dir, "ledger.json")
    if not os.path.exists(ledger_path):
        return []
    ledger = _load_json(ledger_path)
    out: List[Dict[str, Any]] = []
    for p in ledger.get("probes", []):
        if p.get("target") == target_id:
            item = dict(p)
            if p.get("result_path") and os.path.exists(p["result_path"]):
                item["result_payload"] = _load_json(p["result_path"])
            out.append(item)
    return out


def _short_text(text: str, limit: int = 110) -> str:
    clean = " ".join(str(text or "").split()).replace("|", "/")
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1].rstrip() + "…"


def load_iteration_context(run_dir: str) -> Dict[str, Any]:
    """Return iteration metadata & diff-from-prev for audit-context."""
    meta = _load_case_meta(run_dir)
    if not meta:
        return {"current_iter": "iter_001_baseline", "num_iterations": 1}
    curr_iter = meta.get("current_iter")
    ctx: Dict[str, Any] = {
        "current_iter": curr_iter,
        "num_iterations": len(meta.get("iterations", [])),
        "iterations_summary": meta.get("iterations", []),
    }
    if curr_iter:
        diff_path = os.path.join(run_dir, "iterations", curr_iter, "diff_from_prev.json")
        if os.path.exists(diff_path):
            ctx["diff_from_prev"] = _load_json(diff_path)
    return ctx


def generate_report_md(
    run_dir: str,
    top_k: int = 6,
    out_path: Optional[str] = None,
    include_evolution: bool = True,
) -> str:
    """Generate a concise, traceable Markdown report covering S1, S2, Step 3 SW/HW Co-Design, Probes, and Iteration Evolution."""
    data_dir = active_iter_dir(run_dir)
    snapshot = _load_json(os.path.join(data_dir, "snapshot.json"))
    ranking = _load_json(os.path.join(data_dir, "ranking.json"))
    ledger_path = os.path.join(run_dir, "ledger.json")
    ledger = _load_json(ledger_path) if os.path.exists(ledger_path) else {"targets": {}, "probes": []}
    case_meta = _load_case_meta(run_dir) if include_evolution else None

    bs = ranking["baseline_summary"]
    val = snapshot["validation"]
    o_meta = snapshot.get("oracle_metadata", {})
    a_meta = snapshot.get("actual_metadata", {})

    header_suffix = ""
    if case_meta and case_meta.get("current_iter"):
        header_suffix = f" (`{case_meta['current_iter']}`, {len(case_meta.get('iterations', []))} iters)"

    lines: List[str] = [
        f"# DiffPerf Analysis Report — `{snapshot['run_id']}`{header_suffix}",
        "",
    ]

    # Section 0: Iteration Evolution (concise 1-row-per-iteration table)
    if case_meta and case_meta.get("iterations"):
        iters = case_meta["iterations"]
        base_e2e = max(1, iters[0].get("e2e_actual_cycles", 1))
        lines.extend(
            [
                "## 0. Iteration Evolution",
                "| Iter | Kind | E2E Act (M) | vs Prev | vs Base | Oracle (M) | Top-1 (Cat / Fam) | Note | Archive |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | :--- | :--- | :--- |",
            ]
        )
        prev_e2e = None
        for it in iters:
            act = it.get("e2e_actual_cycles", 0)
            ora = it.get("e2e_oracle_serial_cycles", 0)
            vs_prev = f"{prev_e2e / max(1, act):.2f}x" if prev_e2e else "—"
            vs_base = f"{base_e2e / max(1, act):.2f}x"
            prev_e2e = act
            top_str = f"`{it.get('top_category', '-')}` / `{it.get('top_family', '-')}`"
            arch_link = f"[iter_report](iterations/{it['iter_id']}/iter_report.md)"
            lines.append(
                f"| `{it['iter_id']}` | `{it.get('kind', 'base')}` | {act/1e6:.3f} | {vs_prev} | {vs_base} | "
                f"{ora/1e6:.3f} | {top_str} | {_short_text(it.get('note', ''), 48)} | {arch_link} |"
            )

        # Latest Optimization Impact subsection (Before vs. After)
        curr_iter = case_meta.get("current_iter")
        diff_path = os.path.join(run_dir, "iterations", curr_iter, "diff_from_prev.json") if curr_iter else ""
        if diff_path and os.path.exists(diff_path):
            dprev = _load_json(diff_path)
            lines.extend(
                [
                    "",
                    f"### 0.1 Optimization Impact (`{dprev['base_run_id']}` → `{dprev['curr_run_id']}`)",
                ]
            )
            applied = dprev.get("applied_changes") or []
            if applied:
                lines.append(f"- **Applied Recommendations**: {'; '.join(_short_text(a, 95) for a in applied)}")
            lines.extend(
                [
                    "| Metric / Target | Prev (M) | Curr (M) | Delta (M) | Change | Speedup |",
                    "| :--- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            b_e2e = dprev["e2e_actual_base_cycles"]
            c_e2e = dprev["e2e_actual_curr_cycles"]
            d_e2e = c_e2e - b_e2e
            lines.append(
                f"| **E2E Block Total** | {b_e2e/1e6:.3f} | {c_e2e/1e6:.3f} | {d_e2e/1e6:+.3f} | "
                f"{(d_e2e/max(1,b_e2e))*100:+.1f}% | **{dprev['e2e_actual_speedup']:.3f}x** |"
            )

            # Build lookup for categories & families
            cat_map = {c["category"]: c for c in dprev.get("category_diffs", [])}
            fam_map = {f["family"]: f for f in dprev.get("family_diffs", [])}
            focus = list(dprev.get("focus_targets") or [])
            if not focus:
                # Auto-pick top 3 non-trivial movers from categories (fallback to families)
                src_list = dprev.get("category_diffs") or dprev.get("family_diffs") or []
                key_name = "category" if dprev.get("category_diffs") else "family"
                focus = [
                    x[key_name]
                    for x in src_list[:3]
                    if abs(x.get("delta_actual_cycles", 0)) >= 200_000
                ]

            shown_cat_base = 0
            shown_cat_curr = 0
            all_shown_in_cats = bool(focus)
            for tid in focus:
                row = cat_map.get(tid) or fam_map.get(tid)
                if not row:
                    continue
                if tid in cat_map:
                    shown_cat_base += row["base_actual_cycles"]
                    shown_cat_curr += row["curr_actual_cycles"]
                else:
                    all_shown_in_cats = False
                ba = row["base_actual_cycles"]
                ca = row["curr_actual_cycles"]
                da = ca - ba
                spd = f"{ba / max(1, ca):.3f}x" if ca > 0 and ba > 0 else "—"
                pct = f"{(da / max(1, ba)) * 100:+.1f}%" if ba > 0 else "—"
                lines.append(
                    f"| `{tid}` | {ba/1e6:.3f} | {ca/1e6:.3f} | {da/1e6:+.3f} | {pct} | {spd} |"
                )

            if all_shown_in_cats and shown_cat_base > 0:
                ob = b_e2e - shown_cat_base
                oc = c_e2e - shown_cat_curr
                od = oc - ob
                lines.append(
                    f"| _All Other Ops_ | {ob/1e6:.3f} | {oc/1e6:.3f} | {od/1e6:+.3f} | "
                    f"{(od/max(1,ob))*100:+.1f}% | {ob/max(1,oc):.3f}x |"
                )
        lines.append("")

    # Section 1: Step 1 Snapshot & Config
    lines.extend(
        [
            "## 1. Step 1: Snapshot & Config",
            f"- **E2E**: Actual `{bs['e2e_actual_serial_cycles']/1e6:.3f} M` (2-stream `{bs['e2e_actual_2stream_makespan_cycles']/1e6:.3f} M`) vs "
            f"Oracle Serial `{bs['e2e_oracle_serial_cycles']/1e6:.3f} M` (`{bs['overall_actual_over_serial']:.2f}x`) / "
            f"Async `{bs['e2e_oracle_async_cycles']/1e6:.3f} M` (`{bs['overall_actual_over_async']:.2f}x`).",
            f"- **Validation**: DAG `{val['num_dag_nodes']}` nodes (acyclic=`{val['dag_acyclic']}`), "
            f"`{val['num_actual_categories']}` categories, conservation diff `{val['actual_conservation_diff_ratio']*100:.4f}%`.",
        ]
    )
    if o_meta:
        lines.append(
            f"- **Oracle Config**: `w={o_meta.get('weight_dtype','?')}`, `kv={o_meta.get('kv_dtype','?')}`, "
            f"`attn={o_meta.get('attn_compute_dtype','?')}`, `p={o_meta.get('prompt_len','?')}`, "
            f"`kv_len={o_meta.get('kv_len','?')}`, `L={o_meta.get('layers','?')}`, `residency={o_meta.get('residency','?')}`."
        )
    if a_meta.get("cmd"):
        lines.append(f"- **Actual Cmd**: `{_short_text(a_meta['cmd'], 130)}`")
    if a_meta.get("env_flags"):
        flags_str = " ".join(f"{k}={v}" for k, v in sorted(a_meta["env_flags"].items()))
        lines.append(f"- **Actual Flags**: `{flags_str}`")
    if a_meta.get("excluded_non_block_nodes"):
        ex_str = ", ".join(f"{k}={v/1e6:.3f}M" for k, v in a_meta["excluded_non_block_nodes"].items())
        lines.append(f"- **Excluded Non-Block**: {ex_str}")
    ame_cyc = (a_meta.get("ame_profile") or {}).get("cycles") or {}
    ame_calls = (a_meta.get("ame_profile") or {}).get("calls") or {}
    if ame_cyc.get("total"):
        lines.append(
            f"- **AME_PROFILE (Q8 Linear)**: total `{ame_cyc['total']/1e6:.3f}M` "
            f"(`tile_call={ame_cyc.get('ame_tile_call',0)/1e6:.3f}M`, `scale={ame_cyc.get('scale',0)/1e6:.3f}M`, "
            f"`prepare={ame_cyc.get('prepare_cache',0)/1e6:.3f}M`, `pack_b={ame_cyc.get('pack_b',0)/1e6:.3f}M`, "
            f"`whole_k={ame_calls.get('whole_k_kloop',0)}/{ame_calls.get('output_tiles',0)}`, "
            f"`pipeline={ame_calls.get('whole_k_pipeline',0)}`)."
        )
    fa_prof = a_meta.get("ame_flash_attn_profile") or {}
    if fa_prof.get("total"):
        lines.append(
            f"- **AME_FLASH_ATTN_PROFILE**: total `{fa_prof['total']/1e6:.3f}M` "
            f"(`qk_ame={fa_prof.get('qk_ame',0)/1e6:.3f}M`, `pv_ame={fa_prof.get('pv_ame',0)/1e6:.3f}M`, "
            f"`softmax={fa_prof.get('softmax',0)/1e6:.3f}M`, `pack_k={fa_prof.get('pack_k',0)/1e6:.3f}M`, "
            f"`pack_v+pv={(fa_prof.get('pack_v',0)+fa_prof.get('pack_pv',0))/1e6:.3f}M`, "
            f"`acc={fa_prof.get('accumulate',0)/1e6:.3f}M`)."
        )

    # Section 2: Step 2 Ranking (compact top_k)
    lines.extend(
        [
            "",
            "## 2. Step 2: E2E Impact Priority Ranking",
            f"- **Priority Targets**: Category #1 = `{ranking['recommended_top_category']}` | "
            f"Kernel Family #1 = `{ranking['recommended_top_family']}` | Single Node #1 = `{ranking['recommended_top_node']}`.",
            "",
            f"### 2.1 Top-{top_k} Kernel Families",
            "| Rk | Kernel Family | Strm | Act (M) | Share | Ora (M) | Act/O | Hdr (M) | SerGain (Spd) | AsyGain (Spd) |",
            "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for item in ranking["family_rankings"][:top_k]:
        lines.append(
            f"| {item['rank']} | `{item['target_id']}` | {item['exec_stream']} | "
            f"{item['actual_cycles']/1e6:.3f} | {item['actual_share_pct']:.1f}% | "
            f"{item['oracle_serial_cycles']/1e6:.3f} | {item['actual_over_serial']:.2f}x | "
            f"{item['headroom_serial_cycles']/1e6:.3f} | "
            f"{item['serial_e2e_gain_pct']:.1f}% ({item['serial_e2e_speedup']:.2f}x) | "
            f"{item['async_e2e_gain_pct']:.1f}% ({item['async_e2e_speedup']:.2f}x) |"
        )

    lines.extend(
        [
            "",
            f"### 2.2 Top-{top_k} GGML Categories",
            "| Rk | Category | Strm | Act (M) | Share | Ora (M) | Act/O | Hdr (M) | SerGain | AsyGain | CP |",
            "| ---: | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for item in ranking["category_rankings"][:top_k]:
        cp = "Y" if item["on_async_critical_path"] else "N"
        lines.append(
            f"| {item['rank']} | `{item['target_id']}` | {item['exec_stream']} | "
            f"{item['actual_cycles']/1e6:.3f} | {item['actual_share_pct']:.1f}% | "
            f"{item['oracle_serial_cycles']/1e6:.3f} | {item['actual_over_serial']:.2f}x | "
            f"{item['headroom_serial_cycles']/1e6:.3f} | {item['serial_e2e_gain_pct']:.1f}% | "
            f"{item['async_e2e_gain_pct']:.1f}% | {cp} |"
        )

    # Section 3: Step 3 SW <-> HW Co-Design Attribution
    lines.extend(["", "## 3. Step 3: SW ↔ HW Co-Design Attribution"])
    loop_state_path = os.path.join(run_dir, "loop_state.json")
    if os.path.exists(loop_state_path):
        ls = _load_json(loop_state_path)
        ph = f"{ls['phase']}/{ls.get('hw_subphase', 'analyze')}" if ls.get("phase") == "HW" else ls.get("phase", "SW")
        acc_cnt = sum(1 for t in ls.get("trials", []) if t.get("status") == "ACCEPTED")
        lines.append(
            f"- **Co-Design Loop**: active=`{ls.get('active_target')}` | phase=`{ph}` | "
            f"rounds=`{ls.get('completed_rounds', 0)}` (re-rank every `{ls.get('constraints', {}).get('rerank_every_rounds', 2)}`) | "
            f"trials=`{len(ls.get('trials', []))}` (`{acc_cnt}` accepted)."
        )
    targets = ledger.get("targets", {})
    if not targets:
        lines.append("_No SW/HW co-design audits recorded yet._")
    else:
        lines.extend(
            [
                "| Target | Status | Act (M) | CalOra (M) | Model (M) | SW (M) | uArch (M) | Resid (M) | Key Conclusion |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
            ]
        )
        for tid, entry in targets.items():
            wf = entry["waterfall"]
            conc = ""
            for st in ("HW", "SW", "MODEL"):
                sd = entry.get("stages", {}).get(st)
                if sd:
                    conc = sd.get("conclusion_summary") or sd.get("next_action") or ""
                    break
            lines.append(
                f"| `{tid}` | `{entry['status']}` | {entry['actual_cycles']/1e6:.3f} | "
                f"{entry['calibrated_oracle_cycles']/1e6:.3f} | {wf['delta_model_cycles']/1e6:.3f} | "
                f"{wf['delta_sw_cycles']/1e6:.3f} | {wf['delta_uarch_cycles']/1e6:.3f} | "
                f"{wf['residual_cycles']/1e6:.3f} | {_short_text(conc, 72)} |"
            )

        # Per-target compact findings table (scannable, 1 row per finding)
        for tid, entry in targets.items():
            rows = []
            last_next = ""
            for st in ("MODEL", "SW", "HW"):
                sd = entry.get("stages", {}).get(st)
                if not sd:
                    continue
                if sd.get("next_action"):
                    last_next = f"[{st}] {sd['next_action']}"
                for f in sd.get("findings", []):
                    label = f.get("item") or f.get("unit") or ""
                    est = f.get("estimated_cycles", 0)
                    fix = f.get("recommended_fix") or f.get("recommended_change") or ""
                    rows.append((st, _short_text(label, 68), f"{est/1e6:+.3f}" if est else "0.000", _short_text(fix, 72)))
            if rows or last_next:
                lines.extend(["", f"### 3.{list(targets.keys()).index(tid)+1} `{tid}` (`{entry['status']}`)"])
                if rows:
                    lines.extend(
                        [
                            "| Stage | Finding | ΔCyc (M) | Recommended Fix |",
                            "| :--- | :--- | ---: | :--- |",
                        ]
                    )
                    for st, lbl, est_s, fix_s in rows:
                        lines.append(f"| {st} | {lbl} | {est_s} | {fix_s} |")
                if last_next:
                    lines.append(f"- **Decision / Next**: {_short_text(last_next, 160)}")

            # Render HW/analyze dual-graph diagnosis & A5 bottleneck report if present for this iteration
            try:
                g_diff = current_graph_diff(data_dir, tid)
                g_bn = current_bottleneck_report(data_dir, tid)
                lines.extend(render_hw_diagnosis_md(tid, g_diff, g_bn))
            except (ValueError, OSError):
                pass

            review = entry.get("stages", {}).get("HW") or {}
            if review.get("review_iteration") == os.path.basename(data_dir):
                lines.extend(render_hw_review_md(tid, review))

    # Section 4: Active Probes (only OPEN probes so report stays concise)
    open_probes = [p for p in ledger.get("probes", []) if p.get("status", "OPEN") != "FULFILLED"]
    if open_probes:
        lines.extend(
            [
                "",
                "## 4. Open Probe Requests (Action Required)",
                "| Probe ID | Target | Stage | Provider | Reason |",
                "| :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for p in open_probes:
            lines.append(
                f"| `{p['probe_id']}` | `{p['target']}` | {p['stage']} | {p['provider']} | {_short_text(p.get('reason',''), 90)} |"
            )
            if p.get("suggested_commands"):
                cmd_line = " && ".join(p["suggested_commands"])
                lines.append(f"- **`{p['probe_id']}` cmd**: `{_short_text(cmd_line, 160)}`")

    report_path = out_path or os.path.join(run_dir, "report.md")
    os.makedirs(os.path.dirname(os.path.abspath(report_path)), exist_ok=True)
    with open(report_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return report_path


def diff_runs(base_run_dir: str, curr_run_dir: str) -> Dict[str, Any]:
    """Compare two DiffPerf runs (or iteration dirs) across E2E and per-family changes."""
    base_rank = _load_json(os.path.join(active_iter_dir(base_run_dir), "ranking.json"))
    curr_rank = _load_json(os.path.join(active_iter_dir(curr_run_dir), "ranking.json"))

    b_e2e = base_rank["baseline_summary"]["e2e_actual_serial_cycles"]
    c_e2e = curr_rank["baseline_summary"]["e2e_actual_serial_cycles"]
    b_ora = base_rank["baseline_summary"]["e2e_oracle_serial_cycles"]
    c_ora = curr_rank["baseline_summary"]["e2e_oracle_serial_cycles"]

    base_fams = {f["target_id"]: f for f in base_rank["family_rankings"]}
    curr_fams = {f["target_id"]: f for f in curr_rank["family_rankings"]}
    base_cats = {c["target_id"]: c for c in base_rank.get("category_rankings", [])}
    curr_cats = {c["target_id"]: c for c in curr_rank.get("category_rankings", [])}

    fam_diffs = []
    for fid in sorted(set(base_fams.keys()) | set(curr_fams.keys())):
        bf = base_fams.get(fid, {})
        cf = curr_fams.get(fid, {})
        b_act = bf.get("actual_cycles", 0)
        c_act = cf.get("actual_cycles", 0)
        b_os = bf.get("oracle_serial_cycles", 0)
        c_os = cf.get("oracle_serial_cycles", 0)
        fam_diffs.append(
            {
                "family": fid,
                "base_actual_cycles": b_act,
                "curr_actual_cycles": c_act,
                "delta_actual_cycles": c_act - b_act,
                "base_oracle_cycles": b_os,
                "curr_oracle_cycles": c_os,
                "delta_oracle_cycles": c_os - b_os,
            }
        )
    fam_diffs.sort(key=lambda x: x["delta_actual_cycles"])

    cat_diffs = []
    for cid in sorted(set(base_cats.keys()) | set(curr_cats.keys())):
        bc = base_cats.get(cid, {})
        cc = curr_cats.get(cid, {})
        b_act = bc.get("actual_cycles", 0)
        c_act = cc.get("actual_cycles", 0)
        b_os = bc.get("oracle_serial_cycles", 0)
        c_os = cc.get("oracle_serial_cycles", 0)
        cat_diffs.append(
            {
                "category": cid,
                "base_actual_cycles": b_act,
                "curr_actual_cycles": c_act,
                "delta_actual_cycles": c_act - b_act,
                "base_oracle_cycles": b_os,
                "curr_oracle_cycles": c_os,
                "delta_oracle_cycles": c_os - b_os,
            }
        )
    cat_diffs.sort(key=lambda x: x["delta_actual_cycles"])

    return {
        "base_run_id": base_rank["run_id"],
        "curr_run_id": curr_rank["run_id"],
        "e2e_actual_base_cycles": b_e2e,
        "e2e_actual_curr_cycles": c_e2e,
        "e2e_actual_saved_cycles": b_e2e - c_e2e,
        "e2e_actual_speedup": round(b_e2e / max(1, c_e2e), 4),
        "e2e_oracle_base_cycles": b_ora,
        "e2e_oracle_curr_cycles": c_ora,
        "e2e_oracle_delta_cycles": c_ora - b_ora,
        "family_diffs": fam_diffs,
        "category_diffs": cat_diffs,
    }


def _copy_if_exists(src: str, dst: str) -> None:
    if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(dst):
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        shutil.copy2(src, dst)


def _archive_root_to_iter(run_dir: str, iter_id: str) -> str:
    """Copy current root snapshot/ranking/ledger/stage files into iterations/<iter_id>/."""
    iter_dir = str(local(run_dir, "iterations", iter_id))
    os.makedirs(iter_dir, exist_ok=True)
    for fname in os.listdir(run_dir):
        fpath = os.path.join(run_dir, fname)
        if os.path.isfile(fpath) and (
            fname.endswith(".json")
            or fname.startswith("stage_")
            or fname.startswith("probe_spec")
        ):
            if fname != "case_meta.json":
                _copy_if_exists(fpath, os.path.join(iter_dir, fname))
    raw_src = os.path.join(run_dir, "raw")
    raw_dst = os.path.join(iter_dir, "raw")
    if os.path.isdir(raw_src) and not os.path.exists(raw_dst):
        shutil.copytree(raw_src, raw_dst)
    # Generate self-contained iter_report.md
    if os.path.exists(os.path.join(iter_dir, "snapshot.json")) and os.path.exists(
        os.path.join(iter_dir, "ranking.json")
    ):
        generate_report_md(
            iter_dir,
            top_k=6,
            out_path=os.path.join(iter_dir, "iter_report.md"),
            include_evolution=False,
        )
    return iter_dir


def _iter_summary_entry(
    iter_id: str, kind: str, note: str, ranking: Dict[str, Any]
) -> Dict[str, Any]:
    bs = ranking["baseline_summary"]
    return {
        "iter_id": iter_id,
        "kind": kind,
        "note": note,
        "timestamp": _now_iso(),
        "e2e_actual_cycles": bs["e2e_actual_serial_cycles"],
        "e2e_oracle_serial_cycles": bs["e2e_oracle_serial_cycles"],
        "e2e_oracle_async_cycles": bs["e2e_oracle_async_cycles"],
        "top_family": ranking["recommended_top_family"],
        "top_category": ranking["recommended_top_category"],
    }


def _ensure_iteration_layout(
    run_dir: str, base_tag: str = "baseline", base_note: str = "Initial baseline snapshot"
) -> Dict[str, Any]:
    """Promote a standalone run_dir to iterative layout in-place if not already promoted."""
    meta = _load_case_meta(run_dir)
    if meta is not None:
        return meta

    ranking = _load_json(os.path.join(run_dir, "ranking.json"))
    iter_id = f"iter_001_{base_tag}"
    _archive_root_to_iter(run_dir, iter_id)
    meta = {
        "case_id": ranking["run_id"],
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "current_iter": iter_id,
        "iterations": [_iter_summary_entry(iter_id, "baseline", base_note, ranking)],
    }
    _save_json(os.path.join(run_dir, "case_meta.json"), meta)
    return meta


def iterate_run(
    run_dir: str,
    oracle_path: Optional[str] = None,
    actual_path: Optional[str] = None,
    log_path: Optional[str] = None,
    kind: str = "sw_opt",
    tag: str = "",
    note: str = "",
    fulfill_probes: Optional[List[str]] = None,
    applied_changes: Optional[List[str]] = None,
    focus_targets: Optional[List[str]] = None,
    sort_by: str = "serial",
) -> Dict[str, Any]:
    """Advance an existing run to a new iteration inside iterations/ (zero root duplication)."""
    from diffperf.adapters import adapt_xsai_log
    from diffperf.ingest import align_snapshots
    from diffperf.ranker import rank_snapshot
    from diffperf.schema import ActualSnapshot, OracleSnapshot

    # Guard both CLI and programmatic callers before writing any ledger files.
    from diffperf import architecture
    state_path = os.path.join(run_dir, "loop_state.json")
    if (kind == "uarch_opt" or os.path.isfile(state_path)
            or os.path.exists(os.path.join(run_dir, "architecture.lock.json"))):
        if not os.path.isfile(state_path):
            raise architecture.ArchitectureError("Missing loop state. Verify and freeze the baseline first.")
        with open(state_path) as state_in:
            state = json.load(state_in)
        architecture.check(run_dir, state, hardware=kind == "uarch_opt")
        if kind == "uarch_opt" and architecture.inputs(state)["xsai"]:
            root = state.get("hw_source_repo") or state["source_repo"]
            architecture.check_rtl(run_dir, state, os.path.join(root, "build", "rtl"))

    if not oracle_path and not actual_path and not log_path:
        raise ValueError("Provide at least one of oracle_path, actual_path, or log_path.")

    meta = _load_case_meta(run_dir)
    if meta is None:
        raise ValueError(f"Missing case_meta.json in {run_dir}; run Step 1/2 first.")
    from diffperf.cleanup import close_iterations
    prev_iter_id = component(meta["current_iter"])
    component((tag or kind).replace(" ", "_"))
    check_layout(run_dir)
    closing = len(meta["iterations"])
    close_iterations(run_dir, closing, apply=False)
    prev_iter_dir = os.path.join(run_dir, "iterations", prev_iter_id)
    # Refresh prev iter's archived iter_report.md before advancing
    if os.path.exists(os.path.join(prev_iter_dir, "snapshot.json")):
        _copy_if_exists(
            os.path.join(run_dir, "ledger.json"),
            os.path.join(prev_iter_dir, "ledger.json"),
        )
        generate_report_md(
            prev_iter_dir,
            top_k=6,
            out_path=os.path.join(prev_iter_dir, "iter_report.md"),
            include_evolution=False,
        )

    next_idx = len(meta["iterations"]) + 1
    safe_tag = (tag or kind).replace(" ", "_")
    iter_id = f"iter_{next_idx:03d}_{safe_tag}"
    iter_dir = str(local(run_dir, "iterations", iter_id))
    os.makedirs(iter_dir, exist_ok=True)

    run_id = meta["case_id"]
    oracle_changed = bool(oracle_path)
    actual_changed = bool(actual_path or log_path)

    # 1. Resolve OracleSnapshot (stored ONLY in iter_dir)
    if oracle_path:
        oracle_data = _load_json(oracle_path)
        oracle_data["run_id"] = run_id
        oracle_snap = OracleSnapshot.from_dict(oracle_data)
    else:
        oracle_snap = OracleSnapshot.from_dict(
            _load_json(os.path.join(prev_iter_dir, "oracle_snapshot.json"))
        )
    _save_json(os.path.join(iter_dir, "oracle_snapshot.json"), oracle_snap.to_dict())

    # 2. Resolve ActualSnapshot (stored ONLY in iter_dir)
    if log_path:
        if transient(local(iter_dir, os.path.basename(log_path))):
            raise ValueError("Use a measurement log, not a scratch file")
        raw_dir = os.path.join(iter_dir, "raw")
        os.makedirs(raw_dir, exist_ok=True)
        _copy_if_exists(log_path, os.path.join(raw_dir, os.path.basename(log_path)))
        actual_snap = adapt_xsai_log(log_path, run_id=run_id)
    elif actual_path:
        actual_data = _load_json(actual_path)
        actual_data["run_id"] = run_id
        actual_snap = ActualSnapshot.from_dict(actual_data)
    else:
        actual_snap = ActualSnapshot.from_dict(
            _load_json(os.path.join(prev_iter_dir, "actual_snapshot.json"))
        )
    _save_json(os.path.join(iter_dir, "actual_snapshot.json"), actual_snap.to_dict())

    # 3. Step 1 align + Step 2 rank (stored ONLY in iter_dir)
    aligned = align_snapshots(oracle_snap, actual_snap, run_id=run_id)
    _save_json(os.path.join(iter_dir, "snapshot.json"), aligned.to_dict())

    ranking = rank_snapshot(aligned, sort_by=sort_by)
    _save_json(os.path.join(iter_dir, "ranking.json"), ranking)

    # 4. Compute diff_from_prev.json (including applied recommendations & focus targets)
    diff_prev = diff_runs(prev_iter_dir, iter_dir)
    diff_prev["base_run_id"] = prev_iter_id
    diff_prev["curr_run_id"] = iter_id
    diff_prev["applied_changes"] = list(applied_changes or ([] if not note else [note]))
    diff_prev["focus_targets"] = list(focus_targets or [])
    _save_json(os.path.join(iter_dir, "diff_from_prev.json"), diff_prev)

    # 5. Smart ledger carry-forward across iterations (ledger.json lives at run_dir root)
    ledger = load_or_init_ledger(run_dir, ranking)
    for tid, entry in list(ledger.get("targets", {}).items()):
        try:
            new_info = _find_target_in_ranking(ranking, tid)
        except ValueError:
            continue
        old_act = entry["actual_cycles"]
        new_act = new_info["actual_cycles"]
        new_ora_s = new_info["oracle_serial_cycles"]
        new_ora_p = new_info["oracle_pipelined_cycles"]
        act_shifted = abs(new_act - old_act) / max(1, old_act) > 0.01

        entry.setdefault("previous_iterations", []).append(
            {
                "iter_id": prev_iter_id,
                "actual_cycles": old_act,
                "oracle_serial_cycles": entry["oracle_serial_cycles"],
                "status": entry["status"],
                "waterfall": dict(entry["waterfall"]),
            }
        )
        entry["actual_cycles"] = new_act
        entry["oracle_serial_cycles"] = new_ora_s
        entry["oracle_pipelined_cycles"] = new_ora_p
        entry["initial_gap_cycles"] = max(0, new_act - new_ora_s)

        wf = entry["waterfall"]
        if oracle_changed and kind == "model_cal":
            entry["stages"]["MODEL"] = None
            wf["delta_model_cycles"] = 0
            entry["calibrated_oracle_cycles"] = new_ora_s
            entry["status"] = "MODEL_NEEDS_REAUDIT"
        else:
            entry["calibrated_oracle_cycles"] = new_ora_s + wf["delta_model_cycles"]

        # A new snapshot requires fresh paired evidence/diagnosis, even after calibration or a probe.
        if (entry["stages"].get("HW") or {}).get("dynamic_evidence"):
            entry["stages"]["HW"] = None
            wf["delta_uarch_cycles"] = 0
            if entry["status"] == "CLOSED":
                entry["status"] = "HW_NEEDS_REAUDIT"
        if actual_changed and kind != "probe" and act_shifted:
            entry["stages"]["SW"] = None
            entry["stages"]["HW"] = None
            wf["delta_sw_cycles"] = 0
            wf["delta_uarch_cycles"] = 0
            if entry["stages"].get("MODEL") and entry["stages"]["MODEL"].get("status") == "DONE":
                entry["status"] = "MODEL_DONE"
            else:
                entry["status"] = "PENDING"

        wf["residual_cycles"] = (
            entry["initial_gap_cycles"]
            - wf["delta_model_cycles"]
            - wf["delta_sw_cycles"]
            - wf["delta_uarch_cycles"]
        )
        entry["history"].append(
            {
                "timestamp": _now_iso(),
                "event": f"iterate:{iter_id}",
                "kind": kind,
                "status": entry["status"],
            }
        )

    ledger["updated_at"] = _now_iso()
    _save_json(os.path.join(run_dir, "ledger.json"), ledger)

    # 6. Auto-fulfill probes if requested
    if fulfill_probes:
        for pid in fulfill_probes:
            probe_payload = {
                "iter_id": iter_id,
                "ame_profile": actual_snap.metadata.get("ame_profile", {}),
                "ame_flash_attn_profile": actual_snap.metadata.get("ame_flash_attn_profile", {}),
            }
            probe = next(p for p in ledger["probes"] if p["probe_id"] == pid)
            tmp_res = str(local(iteration(run_dir, probe.get("owner")), "probes", f"res_{component(pid)}.json"))
            _save_json(tmp_res, probe_payload)
            attach_probe_result(run_dir, pid, tmp_res)

    # 7. Update case_meta & generate iter_report.md + unified report.md
    meta["current_iter"] = iter_id
    meta["updated_at"] = _now_iso()
    meta["iterations"].append(_iter_summary_entry(iter_id, kind, note, ranking))
    _save_json(os.path.join(run_dir, "case_meta.json"), meta)

    _copy_if_exists(os.path.join(run_dir, "ledger.json"), os.path.join(iter_dir, "ledger.json"))
    generate_report_md(
        iter_dir,
        top_k=6,
        out_path=os.path.join(iter_dir, "iter_report.md"),
        include_evolution=False,
    )
    generate_report_md(run_dir, top_k=6)

    # The previous iteration is archived. The new one may still need its probes.
    close_iterations(run_dir, closing, apply=True)
    return {
        "case_id": run_id,
        "iter_id": iter_id,
        "prev_iter_id": prev_iter_id,
        "diff_from_prev": diff_prev,
        "iter_dir": iter_dir,
    }


def merge_runs_as_iterations(
    base_run_dir: str,
    curr_run_dir: str,
    target_run_dir: str,
    case_id: str,
    base_tag: str = "baseline",
    curr_tag: str = "moreopt",
    base_note: str = "Baseline (-fa 0, fp16 KV, whole_k=0)",
    curr_note: str = "MoreOpt (-fa 1, q8_0 KV, whole_k=1)",
    curr_kind: str = "sw_opt",
) -> Dict[str, Any]:
    """Merge two existing run directories into one clean iterative directory (zero root duplication)."""
    check_layout(base_run_dir)
    check_layout(curr_run_dir)
    component(base_tag)
    component(curr_tag)
    os.makedirs(target_run_dir, exist_ok=True)
    base_src = active_iter_dir(base_run_dir)
    curr_src = active_iter_dir(curr_run_dir)

    # 1. Copy base into iterations/iter_001_<base_tag>
    iter1_id = f"iter_001_{base_tag}"
    iter1_dir = os.path.join(target_run_dir, "iterations", iter1_id)
    os.makedirs(iter1_dir, exist_ok=True)
    for fname in os.listdir(base_src):
        src = os.path.join(base_src, fname)
        if os.path.isfile(src) and fname not in ("case_meta.json", "report.md"):
            _copy_if_exists(src, os.path.join(iter1_dir, fname))
    _copy_if_exists(os.path.join(base_run_dir, "ledger.json"), os.path.join(iter1_dir, "ledger.json"))
    if os.path.isdir(os.path.join(base_src, "raw")):
        shutil.copytree(
            os.path.join(base_src, "raw"),
            os.path.join(iter1_dir, "raw"),
            dirs_exist_ok=True,
        )
    generate_report_md(
        iter1_dir,
        top_k=6,
        out_path=os.path.join(iter1_dir, "iter_report.md"),
        include_evolution=False,
    )

    # 2. Copy curr into iterations/iter_002_<curr_tag> ONLY (no root duplication)
    iter2_id = f"iter_002_{curr_tag}"
    iter2_dir = os.path.join(target_run_dir, "iterations", iter2_id)
    os.makedirs(iter2_dir, exist_ok=True)
    for fname in os.listdir(curr_src):
        src = os.path.join(curr_src, fname)
        if os.path.isfile(src) and fname not in ("case_meta.json", "report.md"):
            _copy_if_exists(src, os.path.join(iter2_dir, fname))
    if os.path.isdir(os.path.join(curr_src, "raw")):
        shutil.copytree(
            os.path.join(curr_src, "raw"),
            os.path.join(iter2_dir, "raw"),
            dirs_exist_ok=True,
        )

    # 3. Root gets ONLY shared cross-iteration state: ledger.json, case_meta.json, report.md
    curr_ledger = os.path.join(curr_run_dir, "ledger.json")
    if os.path.exists(curr_ledger):
        ld = _load_json(curr_ledger)
        ld["run_id"] = case_id
        for probe in ld.get("probes", []):
            pid = component(probe["probe_id"])
            probe["owner"] = iter2_id
            if probe.get("result_path"):
                src = local(curr_run_dir, probe["result_path"])
                dst = local(iter2_dir, "probes", f"res_{pid}.json")
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                probe["result_path"] = str(dst)
            _save_json(str(local(iter2_dir, "probes", f"req_{pid}.json")), probe)
        _save_json(os.path.join(target_run_dir, "ledger.json"), ld)
        _save_json(os.path.join(iter2_dir, "ledger.json"), ld)
    # Normalize run_id in iter2 snapshot/ranking
    for jf in ("snapshot.json", "ranking.json"):
        p = os.path.join(iter2_dir, jf)
        if os.path.exists(p):
            d = _load_json(p)
            d["run_id"] = case_id
            _save_json(p, d)

    diff_prev = diff_runs(iter1_dir, iter2_dir)
    diff_prev["base_run_id"] = iter1_id
    diff_prev["curr_run_id"] = iter2_id
    _save_json(os.path.join(iter2_dir, "diff_from_prev.json"), diff_prev)

    r1 = _load_json(os.path.join(iter1_dir, "ranking.json"))
    r2 = _load_json(os.path.join(iter2_dir, "ranking.json"))
    meta = {
        "case_id": case_id,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "current_iter": iter2_id,
        "iterations": [
            _iter_summary_entry(iter1_id, "baseline", base_note, r1),
            _iter_summary_entry(iter2_id, curr_kind, curr_note, r2),
        ],
    }
    _save_json(os.path.join(target_run_dir, "case_meta.json"), meta)

    generate_report_md(
        iter2_dir,
        top_k=6,
        out_path=os.path.join(iter2_dir, "iter_report.md"),
        include_evolution=False,
    )
    report_path = generate_report_md(target_run_dir, top_k=6)
    return {
        "case_id": case_id,
        "target_run_dir": target_run_dir,
        "iterations": [iter1_id, iter2_id],
        "diff_from_prev": diff_prev,
        "report_path": report_path,
    }
