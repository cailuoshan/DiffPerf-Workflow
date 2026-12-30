"""Provider-neutral HW gap reconciliation, paired dynamic evidence, and gating."""

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from diffperf.causal_graph import current_bottleneck_report

EVIDENCE = (
    "oracle_expectation", "actual_observation", "observed_gap",
    "alternative_explanations", "hardware_mechanism", "hypothesis",
    "verification_probe", "falsification_criteria",
)
IDENTITY = ("run_id", "iteration", "target", "snapshot_sha256")
PAIR = ("workload", "architecture", "mapping", "cycle_domain", "hypothesis")
WINDOW = ("boundary", "work_unit", "work", "calls")
EVENTS = ("demand", "blocked", "actionable", "exposed")
PLAN = {
    "match": list(PAIR + WINDOW),
    "rtl": ["source", "revision", "definitions", "windows[].cycles",
            "windows[].details", "windows[].events or windows[].trace"],
    "model": ["source", "revision", "definitions", "windows[].cycles",
              "windows[].details", "windows[].assumptions", "windows[].overlap"],
    "events": list(EVENTS),
    "next": "Collect missing sides with request-probe; import via hw-evidence. "
            "Only use disjoint windows. Never infer a joint event from marginal totals.",
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require(cond: Any, reason: str) -> None:
    if not cond:
        raise ValueError(reason)


def _req_strings(obj: Any, fields: Sequence[str]) -> None:
    _require(isinstance(obj, dict), "Expected object")
    for key in fields:
        _require(isinstance(obj.get(key), str) and obj[key].strip(), f"Missing {key}")


def _req_int(obj: Dict[str, Any], key: str, minimum: int = 0) -> int:
    val = obj.get(key)
    _require(type(val) is int and val >= minimum, f"Invalid {key}")
    return val


def identity(iter_dir: Any, target: str) -> Dict[str, str]:
    path = Path(iter_dir)
    raw = (path / "snapshot.json").read_bytes()
    return {
        "run_id": json.loads(raw)["run_id"],
        "iteration": path.name,
        "target": target,
        "snapshot_sha256": digest(raw),
    }


# ---------------------------------------------------------------------------
# Serial boundary reconciliation (non-overlapping AME_PROFILE bucket check)
# ---------------------------------------------------------------------------

def reconcile(
    nodes: Sequence[Dict[str, Any]],
    profile: Optional[Dict[str, Any]] = None,
    records: Sequence[Dict[str, Any]] = (),
    oracle: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    """Reconcile Actual - Serial Oracle; only expand AME_PROFILE when scope matches exactly."""
    actual = sum(n["actual_cycles"] for n in nodes)
    serial = sum(n["oracle_serial_cycles"] for n in nodes)
    result: Dict[str, Any] = {
        "actual": actual,
        "oracle_serial": serial,
        "gap": actual - serial,
        "node_gaps": {n["name"]: n["actual_cycles"] - n["oracle_serial_cycles"] for n in nodes},
        "scope": "node_only",
    }
    if not profile or not nodes or not all(n.get("family") == "q8_linear_family" for n in nodes):
        return result

    names = set(result["node_gaps"])
    ref = {n["name"]: n for n in oracle if n.get("family") == "q8_linear_family"}
    measured = {r["name"]: r for r in records if r["name"] in names}
    if names != ref.keys() or names != measured.keys():
        return result

    try:
        calls, c = profile["calls"], profile["cycles"]
        inputs = outputs = macs = total_calls = 0
        for n in nodes:
            r, o = measured[n["name"]], ref[n["name"]]
            e = r["extra"]
            m, width, k = o["extra"]["shape"]
            reps = o["repeat"]
            if (
                [e["M"], e["N"], e["K"], e["calls"]] != [m, width, k, reps]
                or r["actual_cycles"] != n["actual_cycles"]
                or r["timing_boundary"] != "GGML node"
                or n["oracle_serial_cycles"]
                != n["pre_convert_cycles"] + n["matrix_ideal_cycles"] + n["post_convert_cycles"]
            ):
                return result
            total_calls += reps
            inputs += width * k * reps
            outputs += m * width * reps
            macs += m * width * k * reps

        if (
            calls["baseline"]
            or calls["packed"] != total_calls
            or calls["logical_macs"] != macs
            or calls["whole_k_pipeline"]
            or calls["whole_k_kloop"] != calls["output_tiles"]
            or c["packed_total"] != c["total"]
            or c["total"] > actual
            or c["prepare_cache"] != c["quant_scan"] + c["quant_convert"] + c["prepare_other"]
        ):
            return result

        buckets = [
            ("Prepare", c["prepare_cache"], "pre_convert_cycles"),
            ("Pack A/B", c["pack_a"] + c["pack_b"], None),
            ("Tile call", c["ame_tile_call"], "matrix_ideal_cycles"),
            ("Scale + store", c["scale"] + c["store"], "post_convert_cycles"),
        ]
        rows: List[Dict[str, Any]] = []
        for label, val, field in buckets:
            exp = sum(n[field] for n in nodes) if field else 0
            rows.append({"label": label, "actual": val, "oracle": exp if field else None, "difference": val - exp})
        ame_other = c["total"] - sum(r["actual"] for r in rows)
        rows.append({"label": "Other inside AME", "actual": ame_other, "oracle": None, "difference": ame_other})
        outside = actual - c["total"]
        rows.append({"label": "GGML outside AME", "actual": outside, "oracle": None, "difference": outside})

        if any(r["actual"] < 0 for r in rows) or sum(r["difference"] for r in rows) != actual - serial:
            return result
    except (KeyError, TypeError, ValueError):
        return result

    result.update(
        scope="whole_k_family",
        rows=rows,
        logical_input_elements=inputs,
        output_elements=outputs,
        logical_macs=macs,
        calls=total_calls,
    )
    return result


# ---------------------------------------------------------------------------
# Paired RTL + Model dynamic window analysis & content-hashed archive
# ---------------------------------------------------------------------------

def _joint_cycles(window: Dict[str, Any]) -> Dict[str, Optional[int]]:
    """Count 4-level nested predicates once per cycle: demand >= blocked >= actionable >= exposed."""
    cycles = window["cycles"]
    _require(("trace" in window) != ("events" in window), "Provide trace or joint counters")
    if "trace" in window:
        trace = window["trace"]
        _require(isinstance(trace, list) and len(trace) == cycles, "Incomplete cycle trace")
        values: Dict[str, Optional[int]] = dict.fromkeys(EVENTS, 0)
        for sample in trace:
            _require(
                isinstance(sample, dict) and all(type(sample.get(k)) is bool for k in EVENTS),
                "Each sampled cycle needs four boolean predicates",
            )
            for key in EVENTS:
                if not sample[key]:
                    break
                values[key] += 1  # type: ignore[operator]
    else:
        obj = window["events"]
        _require(isinstance(obj, dict), "Invalid events")
        values = {k: (None if obj.get(k) is None else _req_int(obj, k)) for k in EVENTS}

    prev = cycles
    for n in values.values():
        if n is not None:
            _require(n <= prev, "Joint counts must be nested within window")
            prev = n
    return values


def _index_windows(side: str, data: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    _req_strings(data, PAIR + ("revision", "source"))
    _require(data.get("disjoint") is True, "Deduplicate overlapping windows first")
    defs = data.get("definitions")
    _require(isinstance(defs, dict) and defs, "Missing event definitions")
    if side == "rtl":
        _req_strings(defs, EVENTS)
    windows = data.get("windows")
    _require(isinstance(windows, list) and windows, "Missing windows")

    indexed: Dict[str, Dict[str, Any]] = {}
    for w in windows:
        _req_strings(w, ("id", "boundary", "work_unit"))
        _require(w["id"] not in indexed, "Duplicate window")
        for k in ("work", "calls", "cycles"):
            _req_int(w, k, 1)
        details = w.get("details")
        _require(isinstance(details, dict) and details, "Missing runtime details")
        _req_strings(defs, list(details))
        for k in details:
            _req_int(details, k)
        if side == "model":
            _req_strings(w, ("assumptions", "overlap"))
        else:
            _joint_cycles(w)
        indexed[w["id"]] = w
    return indexed


def analyze(iter_dir: Any, target: str, packet: Dict[str, Any]) -> Dict[str, Any]:
    path = Path(iter_dir)
    scope = identity(path, target)
    snap = json.loads((path / "snapshot.json").read_text())
    ranking = json.loads((path / "ranking.json").read_text())
    metric = next(
        (r for g in ("family_rankings", "category_rankings", "node_rankings")
         for r in ranking.get(g, []) if r["target_id"] == target),
        None,
    )
    _require(metric is not None, "Unknown target")

    report: Dict[str, Any] = {**scope, "state": "BLOCKED_ON_DATA", "windows": [], "missing": [], "providers": {}}
    sides: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for side in ("rtl", "model"):
        data = packet.get(side)
        if data is None:
            report["missing"].append(side)
            continue
        _require(
            isinstance(data, dict) and all(data.get(k) == v for k, v in scope.items()),
            f"Stale or mismatched {side} identity",
        )
        sides[side] = _index_windows(side, data)
        report["providers"][side] = {k: v for k, v in data.items() if k != "windows"}
    if report["missing"]:
        return report

    rtl, model = packet["rtl"], packet["model"]
    for key in PAIR:
        _require(rtl[key] == model[key], f"Provider mismatch: {key}")
    _require(sides["rtl"].keys() == sides["model"].keys(), "Unpaired windows")

    total = ceiling = 0
    for wid, r in sides["rtl"].items():
        m = sides["model"][wid]
        for field in WINDOW:
            _require(r[field] == m[field], f"{wid}: mismatched {field}")
        joint = _joint_cycles(r)
        total += r["cycles"]
        report["missing"].extend(f"{wid}.{k}" for k, v in joint.items() if v is None)
        ceiling += joint["exposed"] or 0
        report["windows"].append({
            "id": wid,
            **{k: r[k] for k in WINDOW},
            "rtl_cycles": r["cycles"],
            "model_cycles": m["cycles"],
            "signed_gap": r["cycles"] - m["cycles"],
            "rtl_per_work": r["cycles"] / r["work"],
            "model_per_work": m["cycles"] / m["work"],
            "joint": joint,
            "rtl_details": r["details"],
            "model_details": m["details"],
            "assumptions": m["assumptions"],
            "overlap": m["overlap"],
        })

    _require(
        total <= min(snap["e2e_actual_cycles"], metric["actual_cycles"]),
        "Window sum exceeds target; check overlap or replay",
    )
    if report["missing"]:
        return report

    report.update(
        hypothesis=rtl["hypothesis"],
        opportunity_ceiling=ceiling,
        uncovered_cycles=metric["actual_cycles"] - total,
        e2e_ceiling_pct=100 * ceiling / snap["e2e_actual_cycles"],
    )
    if not ceiling:
        report["state"] = "NO_EXPOSED_OPPORTUNITY"
        return report

    report["state"] = "OBSERVED"
    scenario = model.get("what_if")
    if scenario is not None:
        _req_strings(scenario, ("change", "method", "control", "uncertainty"))
        _require(scenario.get("fixed_resources") is True, "Frozen architecture limits must remain unchanged")
        base = _req_int(scenario, "baseline_e2e", 1)
        cand = _req_int(scenario, "candidate_e2e", 1)
        gain = base - cand
        _require(base == snap["e2e_actual_cycles"], "Anchor What-If to measured E2E")
        _require(gain <= ceiling, "Prediction exceeds exposed opportunity")
        report.update(
            predicted_saving=gain,
            predicted_pct=100 * gain / base,
            state="REVIEWABLE" if gain > 0 else "NO_GAIN",
        )
    return report


def _evidence_dir(iter_dir: Any, target: str) -> Path:
    return Path(iter_dir) / "hw_evidence" / digest(target.encode())


def archive(
    iter_dir: Any,
    target: str,
    packet: Dict[str, Any],
    bottleneck_id: Optional[str] = None,
) -> Dict[str, Any]:
    report = analyze(iter_dir, target, packet)
    stored = dict(packet)
    if bottleneck_id is not None:
        bn = current_bottleneck_report(iter_dir, target)
        _require(
            bn is not None and bn["bottleneck_id"] == bottleneck_id,
            "Invalid or stale bottleneck_id; run `hw-diagnose` first",
        )
        stored["bottleneck_id"] = bottleneck_id
    raw = json.dumps(stored, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
    folder = _evidence_dir(iter_dir, target)
    folder.mkdir(parents=True, exist_ok=True)
    key = digest(raw)
    (folder / f"{key}.json").write_bytes(raw)
    (folder / "current").write_text(key)
    out = {**report, "evidence_id": key}
    if stored.get("bottleneck_id"):
        out["bottleneck_id"] = stored["bottleneck_id"]
    return out


def current(iter_dir: Any, target: str) -> Optional[Dict[str, Any]]:
    folder = _evidence_dir(iter_dir, target)
    pointer = folder / "current"
    if not pointer.exists():
        return None
    key = pointer.read_text().strip()
    _require(len(key) == 64 and all(c in "0123456789abcdef" for c in key), "Invalid evidence ID")
    raw = (folder / f"{key}.json").read_bytes()
    _require(digest(raw) == key, "Evidence changed; re-import and review")
    stored = json.loads(raw)
    out = {**analyze(iter_dir, target, stored), "evidence_id": key}
    if stored.get("bottleneck_id"):
        out["bottleneck_id"] = stored["bottleneck_id"]
    return out


# ---------------------------------------------------------------------------
# HW review validation, approval gating, probe specs & markdown rendering
# ---------------------------------------------------------------------------

def validate_hw(result: Dict[str, Any]) -> None:
    """Validate structural Stage C review fields (works with or without dynamic evidence)."""
    _req_strings(result, ("boundary_alignment", "model_sw_review", "unexplained"))
    hypotheses = result.get("hypotheses")
    _require(isinstance(hypotheses, list), "Provide hypotheses or [] for observation-only analysis")
    for h in hypotheses:
        _req_strings(h, EVIDENCE)
    delta = _req_int(result, "delta_uarch_cycles")
    if delta or result.get("findings"):
        _require(
            hypotheses and isinstance(result.get("verification_evidence"), str) and result["verification_evidence"].strip(),
            "HW attribution requires hypothesis and verification evidence",
        )
        if delta:
            _require(bool(result.get("findings")), "Missing verified HW finding")


def checked_review(iter_dir: Any, target: str, result: Dict[str, Any], approve: bool = False) -> Dict[str, Any]:
    """Verify HW attribution against current paired dynamic evidence (and A5 bottleneck + What-If if approve=True)."""
    evidence = current(iter_dir, target)
    _require(
        evidence and result.get("evidence_id") == evidence["evidence_id"],
        "HW requires current paired hw-evidence and matching evidence_id",
    )
    _require(
        result.get("status") == "DONE" and evidence["state"] in ("OBSERVED", "REVIEWABLE"),
        "No verified exposed opportunity",
    )
    _require(
        any(h.get("hypothesis") == evidence["hypothesis"] for h in result["hypotheses"]),
        "Review must reference the measured hypothesis",
    )
    _req_strings(result, ("verification_evidence", "alternative_review"))
    findings = result.get("findings", [])
    _require(isinstance(findings, list) and len(findings) == 1 and isinstance(findings[0], dict), "Review one mechanism at a time")
    finding = findings[0]
    _req_strings(finding, ("unit", "evidence", "recommended_change"))
    _require(
        result["delta_uarch_cycles"] <= _req_int(finding, "estimated_cycles") <= evidence["opportunity_ceiling"],
        "Attribution exceeds measured support",
    )
    if approve:
        bn = current_bottleneck_report(iter_dir, target)
        _require(
            bn is not None and bn.get("diagnosis") == "OPPORTUNITY_CONFIRMED",
            "Approval requires an OPPORTUNITY_CONFIRMED A5 bottleneck report (run `hw-graph-diff` + `hw-diagnose`)",
        )
        _require(
            result.get("bottleneck_id") == bn["bottleneck_id"],
            "Approval requires matching bottleneck_id in HW review",
        )
        _require(
            evidence["state"] == "REVIEWABLE"
            and finding["recommended_change"] == evidence["providers"]["model"]["what_if"]["change"],
            "Approval requires positive matching What-If",
        )
    return evidence


def validate_hw_review(iter_dir: str, target: str, result: Dict[str, Any], remaining_gap: int) -> Dict[str, Any]:
    """Full HW review validation & evidence/bottleneck binding for ledger.record_stage_result."""
    validate_hw(result)
    cleaned = dict(result)
    cleaned.pop("dynamic_evidence", None)
    if cleaned.get("bottleneck_id"):
        bn = current_bottleneck_report(iter_dir, target)
        _require(
            bn is not None and bn["bottleneck_id"] == cleaned["bottleneck_id"],
            "Invalid or stale bottleneck_id",
        )
    if cleaned.get("findings") or cleaned.get("delta_uarch_cycles"):
        cleaned["dynamic_evidence"] = checked_review(iter_dir, target, cleaned)
        _require(cleaned["delta_uarch_cycles"] <= max(0, remaining_gap), "HW attribution exceeds residual gap")
    elif cleaned.get("evidence_id"):
        observed = current(iter_dir, target)
        _require(observed and observed["evidence_id"] == cleaned["evidence_id"], "Invalid evidence_id")
        _require(not observed["missing"] or cleaned.get("status") == "BLOCKED_ON_DATA", "Incomplete HW evidence requires BLOCKED_ON_DATA")
        cleaned["dynamic_evidence"] = observed
    cleaned["review_iteration"] = os.path.basename(iter_dir)
    return cleaned


def probe_specs(iter_dir: Any, target: str, hypothesis: str) -> Dict[str, Dict[str, Any]]:
    """Emit paired probe request templates without executing provider code or changing run state."""
    scope = identity(iter_dir, target)
    specs: Dict[str, Dict[str, Any]] = {}
    for side, provider in (("rtl", "XSAI"), ("model", "LLMCompass")):
        tag = digest(json.dumps([scope, hypothesis, side], sort_keys=True).encode())[:16]
        specs[side] = {
            "probe_id": f"hw_{tag}",
            "provider": provider,
            "reason": f"{hypothesis} | {json.dumps(scope, ensure_ascii=False)}",
            "requested_fields": list(scope) + list(PLAN["match"]) + ["disjoint", "windows[].id"] + PLAN[side],
            "suggested_commands": [],
        }
    return specs


def render_hw_review_md(target_id: str, review: Dict[str, Any]) -> List[str]:
    """Render concise HW dynamic-evidence & gap-review block for report.md."""
    lines = ["", f"#### HW Evidence & Gap Review · `{target_id}`", ""]
    for key in ("boundary_alignment", "model_sw_review", "unexplained", "verification_evidence"):
        if review.get(key):
            lines.append(f"- **{key}**: {review[key]}")

    ev = review.get("dynamic_evidence")
    if ev and ev.get("missing"):
        lines.append(f"- **Missing dynamic evidence**: {', '.join(ev['missing'])}")
    elif ev:
        bn_str = f", bottleneck=`{review['bottleneck_id'][:12]}`" if review.get("bottleneck_id") else ""
        lines.append(
            f"- **Evidence `{ev['evidence_id']}`** (`{ev['state']}`{bn_str}): "
            f"ceiling={ev['opportunity_ceiling']} cyc, uncovered={ev['uncovered_cycles']} cyc, "
            f"predicted E2E saving={ev.get('predicted_saving', 'unknown')} cyc"
        )
        if review.get("alternative_review"):
            lines.append(f"- **alternative_review**: {review['alternative_review']}")
        lines.extend([
            "",
            "| Window | RTL | Model | Gap | Demand | Blocked | Actionable | Exposed |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for w in ev["windows"]:
            j = w["joint"]
            lines.append(
                f"| `{w['id']}` | {w['rtl_cycles']} | {w['model_cycles']} | {w['signed_gap']:+} | "
                f"{j['demand']} | {j['blocked']} | {j['actionable']} | {j['exposed']} |"
            )
        for w in ev["windows"]:
            rtl_d = ", ".join(f"{k}={v}" for k, v in w["rtl_details"].items())
            mod_d = ", ".join(f"{k}={v}" for k, v in w["model_details"].items())
            lines.append(
                f"- `{w['id']}` ({w['boundary']}, {w['calls']} calls, {w['work']} {w['work_unit']}): "
                f"RTL[{rtl_d}] vs Model[{mod_d}]; assumptions={w['assumptions']}, overlap={w['overlap']}"
            )
        for side, meta in ev["providers"].items():
            lines.append(f"- **{side}**: `{meta['revision']}` ({meta['source']})")
        scenario = ev["providers"]["model"].get("what_if")
        if scenario and "predicted_saving" in ev:
            cadence = scenario.get("cadence_check")
            cadence_str = f"; cadence: {cadence}" if cadence else ""
            lines.append(
                f"- **What-If**: {scenario['change']} ({scenario['method']}; "
                f"control: {scenario['control']}; uncertainty: {scenario['uncertainty']}{cadence_str})"
            )
        ref = ev["providers"]["model"].get("scoped_refinement")
        if ref:
            lines.append(f"- **Scoped Model Refinement**: {ref}")

    for h in review.get("hypotheses", []):
        lines.append(f"- **Hypothesis**: {h['hypothesis']} (probe: {h['verification_probe']}; reject if: {h['falsification_criteria']})")
    if review.get("next_action"):
        lines.append(f"- **Next**: {review['next_action']}")
    return lines
