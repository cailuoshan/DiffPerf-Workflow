"""CLI entrypoint for DiffPerf Workflow."""

import argparse
import json
import os
import sys
from typing import Any, Dict

from diffperf.adapters import adapt_compare_csv, adapt_xsai_log
from diffperf import causal_graph, hw_evidence, storage, sources
from diffperf.audit_guides import CAUSAL_GRAPH_PLAN, build_audit_context
from diffperf.ingest import align_snapshots
from diffperf.ledger import (
    active_iter_dir,
    attach_probe_result,
    create_probe_request,
    diff_runs,
    ensure_initial_iteration,
    ensure_target_entry,
    generate_report_md,
    get_attached_probes,
    iterate_run,
    load_iteration_context,
    load_or_init_ledger,
    merge_runs_as_iterations,
    record_stage_result,
)
from diffperf.opt_loop import (
    advance_phase,
    check_loop_status,
    init_loop,
    preflight_loop,
    run_trial_step,
    switch_target,
)
from diffperf.ranker import rank_snapshot
from diffperf.schema import (
    ActualSnapshot,
    AlignedSnapshot,
    OracleSnapshot,
    ProbeRequest,
)


DEFAULT_RUNS_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "runs")
)


def _run_dir(runs_root: str, run_id: str) -> str:
    return str(storage.local(runs_root, storage.component(run_id)))


def _save_json(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)


def _load_json(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def cmd_adapt_csv(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    oracle, actual = adapt_compare_csv(
        args.compare_csv,
        run_id=args.run_id,
        actual_col=args.actual_col,
        layers=args.layers,
    )
    oracle_path = os.path.join(idir, "oracle_snapshot.json")
    actual_path = os.path.join(idir, "actual_snapshot.json")
    _save_json(oracle_path, oracle.to_dict())
    _save_json(actual_path, actual.to_dict())
    print(f"[OK] Adapted CSV into dual-provider contracts:")
    print(f"  Oracle (LLMCompass): {oracle_path} ({len(oracle.nodes)} DAG nodes)")
    print(f"  Actual (XSAI)      : {actual_path} ({len(actual.records)} categories)")


def cmd_adapt_xsai_log(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    actual = adapt_xsai_log(args.log, run_id=args.run_id, source_label=args.source_label)
    actual_path = storage.temporary_output(args.out, rdir) if args.out else storage.local(idir, "actual_snapshot.json")
    _save_json(actual_path, actual.to_dict())
    print(
        f"[OK] Adapted XSAI log -> {actual_path} "
        f"({len(actual.records)} records, e2e_block={actual.e2e_actual_cycles/1e6:.3f} M)"
    )


def cmd_ingest(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    oracle_path = args.oracle or os.path.join(idir, "oracle_snapshot.json")
    actual_path = args.actual or os.path.join(idir, "actual_snapshot.json")

    oracle = OracleSnapshot.from_dict(_load_json(oracle_path))
    actual = ActualSnapshot.from_dict(_load_json(actual_path))
    aligned = align_snapshots(oracle, actual, run_id=args.run_id)

    snap_path = os.path.join(idir, "snapshot.json")
    _save_json(snap_path, aligned.to_dict())
    v = aligned.validation
    print(f"[OK] Step 1 Ingest complete -> {snap_path}")
    print(
        f"  DAG nodes={v['num_dag_nodes']} (acyclic={v['dag_acyclic']}) | "
        f"E2E Actual={aligned.e2e_actual_cycles/1e6:.3f} M | "
        f"E2E Oracle(Serial)={aligned.e2e_oracle_serial_cycles/1e6:.3f} M | "
        f"Conservation diff={v['actual_conservation_diff_ratio']*100:.4f}%"
    )


def cmd_rank(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    snap_path = os.path.join(idir, "snapshot.json")
    snapshot = AlignedSnapshot.from_dict(_load_json(snap_path))
    ranking = rank_snapshot(snapshot, sort_by=args.sort_by)

    rank_path = os.path.join(idir, "ranking.json")
    _save_json(rank_path, ranking)
    ensure_initial_iteration(rdir, args.run_id, ranking)
    load_or_init_ledger(rdir, ranking)
    generate_report_md(
        idir,
        top_k=min(args.top, 6),
        out_path=os.path.join(idir, "iter_report.md"),
        include_evolution=False,
    )
    report_path = generate_report_md(rdir, top_k=min(args.top, 6))

    bs = ranking["baseline_summary"]
    print(f"\n=== Step 2 E2E Impact Ranking [{args.run_id}] (sort_by={args.sort_by}) ===")
    print(
        f"Baseline Actual={bs['e2e_actual_serial_cycles']/1e6:.3f} M (2-stream={bs['e2e_actual_2stream_makespan_cycles']/1e6:.3f} M) | "
        f"Oracle Serial={bs['e2e_oracle_serial_cycles']/1e6:.3f} M ({bs['overall_actual_over_serial']:.2f}x) | "
        f"Oracle Async={bs['e2e_oracle_async_cycles']/1e6:.3f} M ({bs['overall_actual_over_async']:.2f}x)"
    )

    print("\n--- Top Kernel Families (Shared Implementation) ---")
    print(
        f"{'Rk':>2} {'Kernel Family':<24} {'Strm':<6} {'N':>2} "
        f"{'Act(M)':>8} {'Share':>6} {'Ora(M)':>7} {'Act/O':>6} "
        f"{'Hdr(M)':>8} {'SerGain':>8} {'SerSpd':>7} {'AsyGain':>8} {'AsySpd':>7}"
    )
    print("-" * 108)
    for item in ranking["family_rankings"][: args.top]:
        print(
            f"{item['rank']:>2} {item['target_id']:<24} {item['exec_stream']:<6} {item['num_nodes']:>2} "
            f"{item['actual_cycles']/1e6:>8.3f} {item['actual_share_pct']:>5.1f}% "
            f"{item['oracle_serial_cycles']/1e6:>7.3f} {item['actual_over_serial']:>5.1f}x "
            f"{item['headroom_serial_cycles']/1e6:>8.3f} {item['serial_e2e_gain_pct']:>7.2f}% "
            f"{item['serial_e2e_speedup']:>6.2f}x {item['async_e2e_gain_pct']:>7.2f}% "
            f"{item['async_e2e_speedup']:>6.2f}x"
        )

    print("\n--- Top GGML Categories ---")
    print(
        f"{'Rk':>2} {'Category':<24} {'Strm':<6} "
        f"{'Act(M)':>8} {'Share':>6} {'Ora(M)':>7} {'Act/O':>6} "
        f"{'Hdr(M)':>8} {'SerGain':>8} {'AsyGain':>8} {'CP':>3}"
    )
    print("-" * 96)
    for item in ranking["category_rankings"][: args.top]:
        cp = "Y" if item["on_async_critical_path"] else "N"
        print(
            f"{item['rank']:>2} {item['target_id']:<24} {item['exec_stream']:<6} "
            f"{item['actual_cycles']/1e6:>8.3f} {item['actual_share_pct']:>5.1f}% "
            f"{item['oracle_serial_cycles']/1e6:>7.3f} {item['actual_over_serial']:>5.1f}x "
            f"{item['headroom_serial_cycles']/1e6:>8.3f} {item['serial_e2e_gain_pct']:>7.2f}% "
            f"{item['async_e2e_gain_pct']:>7.2f}% {cp:>3}"
        )

    print(f"\n[OK] Saved ranking -> {rank_path}")
    print(f"[OK] Saved report  -> {report_path}")


def _resolve_probe_or_json(rdir: str, target: str, src: str, provider: str) -> Dict[str, Any]:
    if src.startswith("@"):
        pid = src[1:]
        matches = [
            p for p in get_attached_probes(rdir, target)
            if p["probe_id"] == pid and p["provider"] == provider
            and p["stage"].upper() == "HW" and p["status"] == "FULFILLED"
            and "result_payload" in p
        ]
        if len(matches) != 1:
            raise ValueError(f"Expected a unique attached HW probe '{pid}' from {provider} for target '{target}'")
        return matches[0]["result_payload"]
    return _load_json(src)


def cmd_hw_graph_diff(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    if args.plan:
        if args.expected or args.actual:
            raise ValueError("Plan separately from graph diff import")
        print(json.dumps(causal_graph.graph_probe_specs(idir, args.target, args.plan), indent=2, ensure_ascii=False))
        return
    if not args.expected or not args.actual:
        raise ValueError("Supply both --expected (G_E) and --actual (G_A), or --plan")
    g_e = _resolve_probe_or_json(rdir, args.target, args.expected, "LLMCompass")
    g_a = _resolve_probe_or_json(rdir, args.target, args.actual, "XSAI")
    res = causal_graph.archive_graph_diff(idir, args.target, g_e, g_a, tolerance=args.tolerance)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_hw_replay(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    g_a = causal_graph.load_current_actual_graph(idir, args.target)
    mods = _load_json(args.changes)
    res = causal_graph.replay_candidate(g_a, mods, scope=causal_graph.graph_identity(idir, args.target))
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_hw_diagnose(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    rep = _load_json(args.report)
    res = causal_graph.record_bottleneck_report(idir, args.target, rep)
    generate_report_md(rdir)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_hw_evidence(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    if args.plan:
        if args.rtl or args.model:
            raise ValueError("Plan separately from import")
        print(json.dumps(hw_evidence.probe_specs(idir, args.target, args.plan), indent=2, ensure_ascii=False))
        return

    packet: Dict[str, Any] = {}
    for side, provider in (("rtl", "XSAI"), ("model", "LLMCompass")):
        src = getattr(args, side)
        if not src:
            continue
        packet[side] = _resolve_probe_or_json(rdir, args.target, src, provider)
    if not packet:
        raise ValueError("Supply --rtl and/or --model")
    print(
        json.dumps(
            hw_evidence.archive(idir, args.target, packet, bottleneck_id=args.bottleneck_id),
            indent=2,
            ensure_ascii=False,
        )
    )


def cmd_audit_context(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    idir = active_iter_dir(rdir)
    snapshot = _load_json(os.path.join(idir, "snapshot.json"))
    ranking = _load_json(os.path.join(idir, "ranking.json"))
    ledger = load_or_init_ledger(rdir, ranking)
    entry = ensure_target_entry(ledger, ranking, args.target)
    probes = get_attached_probes(rdir, args.target)
    iter_ctx = load_iteration_context(rdir)

    is_hw = args.stage.upper() == "HW"
    sources: Dict[str, Any] = {}
    if is_hw:
        for arg, fname, field in (
            ("actual_records", "actual_snapshot.json", "records"),
            ("oracle_nodes", "oracle_snapshot.json", "nodes"),
        ):
            path = os.path.join(idir, fname)
            if os.path.isfile(path):
                sources[arg] = _load_json(path).get(field, [])

    ctx = build_audit_context(
        snapshot, ranking, entry, args.target, args.stage, probes, iteration_context=iter_ctx, **sources
    )
    if is_hw:
        ident = hw_evidence.identity(idir, args.target)
        ctx["causal_graph_plan"] = {**CAUSAL_GRAPH_PLAN, "identity": ident}
        ctx["current_graph_diff"] = causal_graph.current_graph_diff(idir, args.target)
        ctx["current_bottleneck_report"] = causal_graph.current_bottleneck_report(idir, args.target)
        ctx["dynamic_plan"] = {**hw_evidence.PLAN, "identity": ident}
        ctx["dynamic_evidence"] = hw_evidence.current(idir, args.target)
    if args.out:
        _save_json(storage.temporary_output(args.out, rdir), ctx)
        print(f"[OK] Wrote audit context -> {args.out}")
    else:
        print(json.dumps(ctx, indent=2, ensure_ascii=False))


def cmd_record(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    result = _load_json(args.result)
    entry = record_stage_result(
        rdir, args.target, args.stage, result, force=args.force
    )
    generate_report_md(rdir)
    print(f"[OK] Recorded Stage {args.stage.upper()} for '{args.target}' -> status={entry['status']}")
    print(f"  Waterfall: {json.dumps(entry['waterfall'])}")


def cmd_request_probe(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    spec = _load_json(args.spec)
    probe = ProbeRequest(
        probe_id=spec["probe_id"],
        run_id=args.run_id,
        target=args.target,
        stage=args.stage.upper(),
        provider=args.provider,
        reason=spec["reason"],
        requested_fields=spec.get("requested_fields", []),
        suggested_commands=spec.get("suggested_commands", []),
    )
    req_path = create_probe_request(rdir, probe)
    print(f"[OK] Created ProbeRequest '{probe.probe_id}' ({probe.provider}) -> {req_path}")


def cmd_attach_probe(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    matched = attach_probe_result(rdir, args.probe_id, args.result)
    print(
        f"[OK] Fulfilled ProbeRequest '{args.probe_id}' for target '{matched['target']}' "
        f"(stage {matched['stage']} ready to resume)"
    )


def cmd_report(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    report_path = generate_report_md(rdir, top_k=args.top)
    print(f"[OK] Generated report -> {report_path}")


def cmd_diff(args: argparse.Namespace) -> None:
    base_dir = _run_dir(args.runs_root, args.base)
    curr_dir = _run_dir(args.runs_root, args.curr)
    res = diff_runs(base_dir, curr_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_workspace(args):
    root = _run_dir(args.runs_root, args.run_id)
    if args.restore:
        print(sources.restore(root))
    elif args.checkout:
        print(sources.checkout(root, *args.checkout))
    else:
        print(storage.workspace(root))


def cmd_cleanup(args: argparse.Namespace) -> None:
    from diffperf.cleanup import archive_iteration, cleanup, close_run

    root = _run_dir(args.runs_root, args.run_id)
    if args.evidence or args.decision or args.retain_through is not None or args.reason:
        if not (args.evidence and args.decision and args.apply) or any(
                (args.check, args.final, args.iteration, args.trial)):
            raise ValueError("Archive the current iteration with --apply --decision and --evidence")
        archive_iteration(root, args.evidence, args.decision, args.retain_through, args.reason)
    if args.check:
        if args.apply:
            raise ValueError("--check is read-only")
        result = storage.check_layout(root, final=True)
    elif args.final:
        result = close_run(root) if args.apply else storage.check_layout(root)
    else:
        result = cleanup(root, "trials" if args.trial else "iterations",
                         args.trial or args.iteration, apply=args.apply)
    print(json.dumps(result, indent=2))


def cmd_iterate(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    res = iterate_run(
        rdir,
        oracle_path=args.oracle,
        actual_path=args.actual,
        log_path=args.log,
        kind=args.kind,
        tag=args.tag,
        note=args.note,
        fulfill_probes=args.fulfill or [],
        applied_changes=args.applied or [],
        focus_targets=args.focus_target or [],
        sort_by=args.sort_by,
    )
    d = res["diff_from_prev"]
    print(
        f"[OK] Advanced '{res['case_id']}': {res['prev_iter_id']} -> {res['iter_id']} "
        f"(E2E {d['e2e_actual_base_cycles']/1e6:.3f}M -> {d['e2e_actual_curr_cycles']/1e6:.3f}M, "
        f"{d['e2e_actual_speedup']:.2f}x)"
    )
    print(f"  Iter Archive: {res['iter_dir']}")
    print(f"  Report      : {os.path.join(rdir, 'report.md')}")


def cmd_merge_iter(args: argparse.Namespace) -> None:
    base_dir = _run_dir(args.runs_root, args.base)
    curr_dir = _run_dir(args.runs_root, args.curr)
    target_dir = _run_dir(args.runs_root, args.into)
    res = merge_runs_as_iterations(
        base_dir,
        curr_dir,
        target_dir,
        case_id=args.into,
        base_tag=args.base_tag,
        curr_tag=args.curr_tag,
        base_note=args.base_note,
        curr_note=args.curr_note,
        curr_kind=args.curr_kind,
    )
    d = res["diff_from_prev"]
    print(
        f"[OK] Merged '{args.base}' + '{args.curr}' -> '{args.into}' "
        f"({', '.join(res['iterations'])}, E2E speedup={d['e2e_actual_speedup']:.2f}x)"
    )
    print(f"  Unified Report: {res['report_path']}")


def cmd_loop_init(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    for repo in (args.source_repo, args.hw_source_repo):
        if repo:
            storage.managed_source(rdir, repo)
    state = init_loop(
        rdir,
        executor_spec=args.executor,
        config_path=args.config,
        source_repo=args.source_repo,
        target=args.target,
        hw_executor_spec=args.hw_executor,
        hw_config_path=args.hw_config,
        hw_source_repo=args.hw_source_repo,
        max_hours=args.max_hours,
        gap_pct=args.gap_pct,
        min_gain_pct=args.min_gain_pct,
        hw_min_gain_pct=args.hw_min_gain_pct,
        max_trials=args.max_trials,
        phase_max_trials=args.phase_max_trials,
        phase_max_hours=args.phase_max_hours,
        max_no_gain_streak=args.max_no_gain_streak,
        rerank_every_rounds=args.rerank_every_rounds,
        require_hw_approval=not args.no_hw_approval,
    )
    print(f"[OK] Initialized SW<->HW co-design loop for '{state['run_id']}'")
    print(
        f"  Target={state['active_target']} | Phase={state['phase']} | "
        f"Budget={args.max_hours}h | StopGap<{args.gap_pct}% | "
        f"PhaseBudget={args.phase_max_trials} trials/{args.phase_max_hours}h | "
        f"ReRankEvery={args.rerank_every_rounds} rounds"
    )


def cmd_loop_status(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    res = check_loop_status(rdir)
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_loop_preflight(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    res = preflight_loop(rdir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    if not res["ok"]:
        sys.exit(1)


def cmd_loop_step(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    res = run_trial_step(
        rdir,
        target=args.target,
        summary=args.summary,
        action_type=args.action_type,
        applied=args.applied or [],
        tag=args.tag,
        oracle_path=args.oracle,
        skip_measure=args.skip_measure,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_loop_next_phase(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    res = advance_phase(
        rdir,
        note=args.note,
        approve_hw=args.approve_hw,
        back_to_analyze=args.back_to_analyze,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def cmd_loop_switch_target(args: argparse.Namespace) -> None:
    rdir = _run_dir(args.runs_root, args.run_id)
    res = switch_target(
        rdir,
        new_target=args.target,
        mark_current_done=not args.keep_current,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diffperf",
        description="DiffPerf: Oracle (LLMCompass) vs Actual (XSAI) Performance Gap Attribution Tool.",
    )
    parser.add_argument(
        "--runs-root",
        default=DEFAULT_RUNS_ROOT,
        help="Root directory for persisted runs (default: DiffPerf-Workflow/runs).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_adapt = sub.add_parser("adapt-csv", help="Convert compare CSV into standard dual-provider JSON contracts.")
    p_adapt.add_argument("--compare-csv", required=True)
    p_adapt.add_argument("--run-id", required=True)
    p_adapt.add_argument("--actual-col", default="baseline_actual_m_cycles")
    p_adapt.add_argument("--layers", type=int, default=3)
    p_adapt.set_defaults(func=cmd_adapt_csv)

    p_alog = sub.add_parser("adapt-xsai-log", help="Parse XSAI llama-bench log (-fa 0 or -fa 1) into actual_snapshot.json.")
    p_alog.add_argument("--log", required=True)
    p_alog.add_argument("--run-id", required=True)
    p_alog.add_argument("--source-label", default=None)
    p_alog.add_argument("--out", default=None)
    p_alog.set_defaults(func=cmd_adapt_xsai_log)

    p_ing = sub.add_parser("ingest", help="Step 1: Align and validate Oracle + Actual JSON contracts onto DAG.")
    p_ing.add_argument("--run-id", required=True)
    p_ing.add_argument("--oracle", default=None)
    p_ing.add_argument("--actual", default=None)
    p_ing.set_defaults(func=cmd_ingest)

    p_rank = sub.add_parser("rank", help="Step 2: Rank targets by Serial & 2-Stream DAG E2E sensitivity.")
    p_rank.add_argument("--run-id", required=True)
    p_rank.add_argument("--sort-by", choices=["serial", "async"], default="serial")
    p_rank.add_argument("--top", type=int, default=10)
    p_rank.set_defaults(func=cmd_rank)

    p_ctx = sub.add_parser("audit-context", help="S3: Export standardized context packet for MODEL / SW / HW co-design.")
    p_ctx.add_argument("--run-id", required=True)
    p_ctx.add_argument("--target", required=True)
    p_ctx.add_argument("--stage", choices=["MODEL", "SW", "HW", "model", "sw", "hw"], required=True)
    p_ctx.add_argument("--out", default=None)
    p_ctx.set_defaults(func=cmd_audit_context)

    p_rec = sub.add_parser("record", help="S3: Record MODEL / SW / HW attribution result JSON into ledger.")
    p_rec.add_argument("--run-id", required=True)
    p_rec.add_argument("--target", required=True)
    p_rec.add_argument("--stage", choices=["MODEL", "SW", "HW", "model", "sw", "hw"], required=True)
    p_rec.add_argument("--result", required=True)
    p_rec.add_argument("--force", action="store_true")
    p_rec.set_defaults(func=cmd_record)

    p_gd = sub.add_parser("hw-graph-diff", help="S3-HW (A4): Align & diff Expected (G_E) vs Actual (G_A) execution dependency graphs.")
    p_gd.add_argument("--run-id", required=True)
    p_gd.add_argument("--target", required=True)
    p_gd.add_argument("--plan", help="Emit paired G_E / G_A probe request templates for this fragment")
    p_gd.add_argument("--expected", help="Expected execution graph G_E JSON (or @<probe_id>)")
    p_gd.add_argument("--actual", help="Actual execution graph G_A JSON (or @<probe_id>)")
    p_gd.add_argument("--tolerance", type=int, default=0, help="Endpoint cycle tolerance (default: 0)")
    p_gd.set_defaults(func=cmd_hw_graph_diff)

    p_rep_hw = sub.add_parser("hw-replay", help="S3-HW (A5/O2): Closed-loop DAG candidate replay & bottleneck-shift check on archived G_A.")
    p_rep_hw.add_argument("--run-id", required=True)
    p_rep_hw.add_argument("--target", required=True)
    p_rep_hw.add_argument("--changes", required=True, help="JSON file specifying remove_edges / override_edge_latency / override_explicit_wait")
    p_rep_hw.set_defaults(func=cmd_hw_replay)

    p_diag = sub.add_parser("hw-diagnose", help="S3-HW (A5): Record diagnosis conclusion (NEED_DATA/CONSTRAINT_BOUND/LOCALIZED/OPPORTUNITY_CONFIRMED) & Bottleneck Report.")
    p_diag.add_argument("--run-id", required=True)
    p_diag.add_argument("--target", required=True)
    p_diag.add_argument("--report", required=True, help="A5 Bottleneck Report JSON path")
    p_diag.set_defaults(func=cmd_hw_diagnose)

    p_hw = sub.add_parser("hw-evidence", help="S3-HW (O2): Pair RTL & model candidate window exports with 4-level joint cycles & ROI gating.")
    p_hw.add_argument("--run-id", required=True)
    p_hw.add_argument("--target", required=True)
    p_hw.add_argument("--plan", help="Emit paired probe request specs for this hypothesis")
    p_hw.add_argument("--rtl", help="RTL counter or cycle trace JSON (or @<probe_id>)")
    p_hw.add_argument("--model", help="Model runtime window JSON (or @<probe_id>)")
    p_hw.add_argument("--bottleneck-id", default=None, help="Bind candidate evidence to an A5 bottleneck_id")
    p_hw.set_defaults(func=cmd_hw_evidence)

    p_preq = sub.add_parser("request-probe", help="S3: Create ProbeRequest for LLMCompass or XSAI.")
    p_preq.add_argument("--run-id", required=True)
    p_preq.add_argument("--target", required=True)
    p_preq.add_argument("--stage", choices=["MODEL", "SW", "HW", "model", "sw", "hw"], required=True)
    p_preq.add_argument("--provider", choices=["LLMCompass", "XSAI"], required=True)
    p_preq.add_argument("--spec", required=True)
    p_preq.set_defaults(func=cmd_request_probe)

    p_patt = sub.add_parser("attach-probe", help="Step 3: Attach probe result JSON and resume target.")
    p_patt.add_argument("--run-id", required=True)
    p_patt.add_argument("--probe-id", required=True)
    p_patt.add_argument("--result", required=True)
    p_patt.set_defaults(func=cmd_attach_probe)

    p_rep = sub.add_parser("report", help="Step 4: Generate concise traceable Markdown attribution report.")
    p_rep.add_argument("--run-id", required=True)
    p_rep.add_argument("--top", type=int, default=6)
    p_rep.set_defaults(func=cmd_report)

    p_diff = sub.add_parser("diff", help="Step 4: Compare two runs across E2E and kernel families.")
    p_diff.add_argument("--base", required=True)
    p_diff.add_argument("--curr", required=True)
    p_diff.set_defaults(func=cmd_diff)

    work = sub.add_parser("workspace", help="Prepare the current scratch directory or temporary Git sources.")
    work.add_argument("--run-id", required=True)
    source = work.add_mutually_exclusive_group()
    source.add_argument("--restore", action="store_true")
    source.add_argument("--checkout", nargs=3, metavar=("NAME", "REPOSITORY", "REVISION"))
    work.set_defaults(func=cmd_workspace)

    clean = sub.add_parser("cleanup", help="Verify the archive and retire temporary products.")
    clean.add_argument("--run-id", required=True)
    scope = clean.add_mutually_exclusive_group()
    scope.add_argument("--iteration", help="Iteration ID (defaults to current)")
    scope.add_argument("--trial", help="Recorded trial ID")
    scope.add_argument("--check", action="store_true", help="Fail on residual or misplaced artifacts")
    scope.add_argument("--final", action="store_true", help="Check the entire run and release clean sources")
    clean.add_argument("--evidence", nargs="+", help="Files relative to the current temporary directory")
    clean.add_argument("--retain-through", type=int, help="Last iteration using this sealed read-only workspace")
    clean.add_argument("--reason", help="Why a later iteration needs this workspace")
    clean.add_argument("--decision", help="Decision supported by archived evidence")
    clean.add_argument("--apply", action="store_true", help="Remove only archived temporary workspaces")
    clean.set_defaults(func=cmd_cleanup)

    p_iter = sub.add_parser("iterate", help="Step 4: Advance an existing run in-place to a new iteration (probe/model_cal/sw_opt/uarch_opt).")
    p_iter.add_argument("--run-id", required=True)
    p_iter.add_argument("--log", default=None, help="New XSAI llama-bench log file.")
    p_iter.add_argument("--actual", default=None, help="New actual_snapshot.json path.")
    p_iter.add_argument("--oracle", default=None, help="New oracle_snapshot.json path.")
    p_iter.add_argument("--kind", choices=["probe", "model_cal", "sw_opt", "uarch_opt"], default="sw_opt")
    p_iter.add_argument("--tag", default="")
    p_iter.add_argument("--note", default="")
    p_iter.add_argument("--fulfill", action="append", default=[], help="Probe ID(s) to auto-fulfill from new log.")
    p_iter.add_argument("--applied", action="append", default=[], help="Prior recommendation(s) implemented in this iteration.")
    p_iter.add_argument("--focus-target", action="append", default=[], help="Target category/family ID(s) to highlight in Optimization Impact table.")
    p_iter.add_argument("--sort-by", choices=["serial", "async"], default="serial")
    p_iter.set_defaults(func=cmd_iterate)

    p_mrg = sub.add_parser("merge-iter", help="Merge two standalone runs into one unified iterative run directory.")
    p_mrg.add_argument("--base", required=True)
    p_mrg.add_argument("--curr", required=True)
    p_mrg.add_argument("--into", required=True)
    p_mrg.add_argument("--base-tag", default="baseline")
    p_mrg.add_argument("--curr-tag", default="moreopt")
    p_mrg.add_argument("--base-note", default="Baseline snapshot")
    p_mrg.add_argument("--curr-note", default="Optimized iteration")
    p_mrg.add_argument("--curr-kind", choices=["probe", "model_cal", "sw_opt", "uarch_opt"], default="sw_opt")
    p_mrg.set_defaults(func=cmd_merge_iter)

    p_loop = sub.add_parser("loop", help="Automated SW <-> HW co-design optimization loop (executor-decoupled).")
    loop_sub = p_loop.add_subparsers(dest="loop_cmd", required=True)

    p_li = loop_sub.add_parser("init", help="Initialize SW <-> HW co-design loop on an existing or new run.")
    p_li.add_argument("--run-id", required=True)
    p_li.add_argument("--executor", required=True, help="SW executor spec '<path.py>:<ClassName>'.")
    p_li.add_argument("--config", default=None, help="Optional JSON config path for SW executor.")
    p_li.add_argument("--source-repo", required=True, help="Git repo for SW optimizations.")
    p_li.add_argument("--target", default=None, help="Initial target operator/family (default: global Top-1).")
    p_li.add_argument("--hw-executor", default=None, help="Optional HW/implement executor spec.")
    p_li.add_argument("--hw-config", default=None, help="Optional HW executor JSON config.")
    p_li.add_argument("--hw-source-repo", default=None, help="Optional RTL git repo for HW/implement.")
    p_li.add_argument("--max-hours", type=float, default=24.0, help="Global wall-clock budget in hours (default: 24).")
    p_li.add_argument("--gap-pct", type=float, default=10.0, help="Convergence threshold vs Oracle %% (default: 10).")
    p_li.add_argument("--min-gain-pct", type=float, default=0.0, help="Min E2E reduction %% to accept SW opt (default: 0).")
    p_li.add_argument("--hw-min-gain-pct", type=float, default=0.5, help="Min E2E ceiling & predicted/measured gain %% for HW opt (default: 0.5).")
    p_li.add_argument("--max-trials", type=int, default=50)
    p_li.add_argument("--phase-max-trials", type=int, default=3, help="Max trials per SW/HW phase before switching.")
    p_li.add_argument("--phase-max-hours", type=float, default=6.0, help="Max wall-clock hours per SW/HW phase.")
    p_li.add_argument("--max-no-gain-streak", type=int, default=2, help="Consecutive non-improving trials before phase switch.")
    p_li.add_argument("--rerank-every-rounds", type=int, default=2, help="Check global ranking every N full SW+HW rounds.")
    p_li.add_argument("--no-hw-approval", action="store_true", help="Disable human approval gate for HW slow-path RTL edits.")
    p_li.set_defaults(func=cmd_loop_init)

    p_ls = loop_sub.add_parser("status", help="Check two-level exit/phase-switch status and active target backlog.")
    p_ls.add_argument("--run-id", required=True)
    p_ls.set_defaults(func=cmd_loop_status)

    p_lp = loop_sub.add_parser("preflight", help="Read-only check of run state, source repo, and executor/hardware connectivity.")
    p_lp.add_argument("--run-id", required=True)
    p_lp.set_defaults(func=cmd_loop_preflight)

    p_lt = loop_sub.add_parser("step", help="Execute one atomic co-design step (sw_opt / model_sw_align / model_hw_align / hw_opt).")
    p_lt.add_argument("--run-id", required=True)
    p_lt.add_argument("--target", default=None, help="Target operator/family (default: active_target).")
    p_lt.add_argument("--summary", required=True, help="Concise description of this step.")
    p_lt.add_argument(
        "--action-type",
        choices=["sw_opt", "model_sw_align", "model_hw_align", "hw_opt"],
        default="sw_opt",
    )
    p_lt.add_argument("--oracle", default=None, help="New oracle_snapshot.json (required for model_sw_align / model_hw_align).")
    p_lt.add_argument("--applied", action="append", default=[], help="Prior recommendation(s) applied.")
    p_lt.add_argument("--tag", default="")
    p_lt.add_argument("--skip-measure", action="store_true", help="Stop after correctness verification.")
    p_lt.set_defaults(func=cmd_loop_step)

    p_np = loop_sub.add_parser("next-phase", help="Advance SW -> HW/analyze, HW/analyze -> HW/optimization [--approve-hw], HW/optimization -> HW/analyze [--back-to-analyze], or HW -> SW.")
    p_np.add_argument("--run-id", required=True)
    p_np.add_argument("--note", default="", help="Phase transition summary / HW/analyze conclusion.")
    p_np.add_argument("--approve-hw", action="store_true", help="Approve HW/optimization RTL modification (requires OPPORTUNITY_CONFIRMED + REVIEWABLE).")
    p_np.add_argument("--back-to-analyze", action="store_true", help="O5 failure attribution: return from HW/optimization to HW/analyze (A5).")
    p_np.set_defaults(func=cmd_loop_next_phase)

    p_st = loop_sub.add_parser("switch-target", help="Switch active_target (auto global Top-1 or explicit --target) and reset to SW Phase.")
    p_st.add_argument("--run-id", required=True)
    p_st.add_argument("--target", default=None, help="Explicit target ID (omit to auto-pick next global Top-1).")
    p_st.add_argument("--keep-current", action="store_true", help="Do not mark old target as completed.")
    p_st.set_defaults(func=cmd_loop_switch_target)

    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "run_id", None):
        root = _run_dir(args.runs_root, args.run_id)
        if os.path.exists(root) and args.func not in (cmd_cleanup, cmd_loop_status):
            storage.check_layout(root)
    args.func(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
