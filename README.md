# DiffPerf Workflow

**Causal Differential Performance Analysis & SW ↔ HW Co-Design Framework for AICPU (XSAI)**

DiffPerf is an end-to-end performance analysis and optimization workflow for tightly coupled AICPU architectures (CPU + vector/matrix accelerators + shared memory). It replaces heuristic "guess-and-test" tuning with a deterministic, evidence-gated causal loop: **Full-Graph Target Selection ($A$ vs $O$) + Local Dual-Graph Root-Cause Diagnosis ($G_A$ vs $G_E$) + Probe-Free Paired Acceptance**.

---

## Core Methodology

DiffPerf bridges two scales using three reference representations:

| Reference | Meaning & Source | Scale | Primary Purpose |
| :--- | :--- | :--- | :--- |
| **Oracle ($O$)** | `LLMCompass` lightweight architectural model (ideal mapping) | Full-graph operator DAG | Rank E2E headroom & select Top-1 target (`S1–S2`) |
| **Expected ($E$)** | Local Expected Execution Dependency Graph $G_E$ (fixed SW mapping, real data deps, fixed HW resources) | Targeted program fragment | Establish legal reference execution under fixed resources (`HW/analyze` A2) |
| **Actual ($A$)** | RTL measurement & same-definition transaction graph $G_A$ (transaction lifecycle `FID`/`RID` tracking + time-proportional attribution) | Full-graph / Local fragment | Expose real dependencies, resource contention, and completion timing (`HW/analyze` A3) |

Under the same timing boundary, the E2E cycle gap splits cleanly into:

$$T_{\text{Actual}} - T_{\text{Oracle}} = \underbrace{(T_{\text{Expected}} - T_{\text{Oracle}})}_{\text{Current SW mapping \& necessary constraints}} + \underbrace{(T_{\text{Actual}} - T_{\text{Expected}})}_{\text{Deviation from expected execution (HW/analyze focus)}}$$

All gaps are strictly conserved across four attribution buckets (`MODEL_ALIGNMENT_GAP`, `SW_OPTIMIZATION_GAP`, `UARCH_BOTTLENECK_GAP`, and `RESIDUAL`); anything without verified evidence stays in `RESIDUAL`.

### End-to-End Closed Loop (S1–S5)

- **S1 · Cold-Start Alignment (`ingest`)**: Aligns `LLMCompass` (`oracle_snapshot.json`) and `XSAI` (`actual_snapshot.json` / logs) onto a validated 1-to-1 runtime DAG with cycle conservation checks.
- **S2 · E2E Impact Ranking (`rank`)**: Computes both serial headroom and 2-stream (`matrix` + `vector`) asynchronous DAG What-If makespan reduction, aggregating shared kernel families to prevent double-counting.
- **S3-SW · Software Analysis & Optimization**: Verifies execution path/flags/tiling, collects sub-stage profiles on demand (`ProbeRequest`), runs atomic `sw_opt` iterations, and calibrates unavoidable ISA/format costs (`model_sw_align`).
- **S3-HW · Causal Hardware Analysis (`HW/analyze` A1–A5) & Optimization (`HW/optimization` O1–O5)**:
  - **Fixed-Architecture Rule**: Freeze cores, clocks, issue width, register counts, matrix and vector compute capacity, every cache size and geometry, bank counts, interface widths and peak bandwidth. Queue and buffer depths (including ROB and MSHRs) and port counts may increase or decrease within those limits. Verify aggregate peak bandwidth when changing ports. Manual and automatic approval follow [HW_FLOW §0.1](HW_FLOW.md). Architecture sweeps and standalone capacity/peak-BW microbenchmarks remain excluded.
  - **`HW/analyze` (A1–A5)**: Aligns $G_E$ and $G_A$ via `work_key` and transaction lifecycle/resource IDs (`FID`/`RID`) using `hw-graph-diff`, runs confluence latest-permission timing (preserving joint controlling predecessors and split/merge/replay work conservation), executes the A4 decision tree (predecessor switches vs. originating $\Delta\delta > 0$ vs. pass-through $\Delta\delta = 0$ vs. slack-absorbed $\Delta\delta < 0$), reconciles dependency-split time-proportional cycle attribution, checks closed-loop replay (`hw-replay`), and records an A5 diagnosis (`NEED_DATA` / `CONSTRAINT_BOUND` / `LOCALIZED` / `OPPORTUNITY_CONFIRMED`) via `hw-diagnose`.
  - **`HW/optimization` (O1–O5)**: Only unlocked after an `OPPORTUNITY_CONFIRMED` bottleneck report (`bottleneck_id`) AND `REVIEWABLE` paired candidate evidence (`hw-evidence`: 4-level nested joint cycles `demand >= blocked >= actionable >= exposed` + closed-loop `what_if` meeting `--hw-min-gain-pct`) plus human `--approve-hw`. Implementations run on a probe-free RTL baseline with clean-binary triple acceptance (functional pass + target cycles strictly decrease + E2E gain $\ge$ threshold). On failure (O5), intermediate metrics guide returning to O1 or revisiting A5 (`--back-to-analyze`).
- **S4 · Unified Iterative Ledger & Report (`iterate` / `report`)**: Zero-duplication `runs/<run_id>/iterations/iter_NNN_<tag>/` layout with cross-iteration diffs, `0.1 Optimization Impact`, dual-graph diagnosis summaries, and `OPEN` probe tracking.
- **S5 · Executor-Decoupled Co-Design Loop (`loop`)**: Orchestrates `SW` ↔ `HW/analyze` ↔ `HW/optimization` with two-level exit conditions, fixed-round global re-ranking, and pluggable `BaseExecutor` plugins (`preflight`, `build_and_verify`, `measure`).

---

## Repository Structure

```text
DiffPerf-Workflow/
├── README.md                  # Project overview and usage guide
├── DESIGN.md                  # Global methodology and S1–S5 architecture blueprint
├── HW_FLOW.md                 # Authoritative S3-HW causal graph, A1–A5, O1–O5 & CLI manual
├── SKILL.md                   # Agent operational specification
├── diffperf/                  # Deterministic core engine (Python 3.9+ stdlib only)
│   ├── schema.py              # Dual-provider snapshot & ProbeRequest contracts
│   ├── adapters.py            # XSAI log / comparison CSV adapters
│   ├── ingest.py              # S1 · Dual-provider DAG alignment & conservation validation
│   ├── ranker.py              # S2 · Serial & 2-stream async DAG What-If E2E ranking
│   ├── causal_graph.py        # S3-HW (A1–A5) · Dual-graph G_E/G_A diff, time attribution, replay & bottleneck archive
│   ├── hw_evidence.py         # S3-HW (O2) · Gap reconciliation, 4-level joint evidence & ROI gating
│   ├── audit_guides.py        # S3 · MODEL / SW / HW checklists, schemas & audit-context builder
│   ├── ledger.py              # S4 · Attribution ledger, iterations, diffs & Markdown reporting
│   ├── opt_loop.py            # S5 · Executor-decoupled SW <-> HW/analyze <-> HW/optimization loop
│   ├── render_graph_svg.py    # Runtime DAG SVG visualization helper
│   └── cli.py                 # Unified CLI (`python3 -m diffperf`)
├── executors/                 # Pluggable hardware/simulator executors (BaseExecutor plugins)
├── workflows/                 # Multi-agent orchestration (`run_workflow`)
│   ├── diffperf_analyze.py    # Automated S3 SW / HW co-design auditor pipeline
│   └── workflow.json          # Workflow argument schema
├── runs/                      # Persisted iterative runs (`iterations/iter_NNN_*`)
└── tests/                     # Automated unit & causal-graph verification suite
    ├── test_causal_graph.py   # All 8 HW_FLOW.md §4.2 verification scenarios + CLI tests
    ├── test_hw_evidence.py    # Gap reconciliation, 4-level joint evidence & bottleneck gating tests
    └── test_opt_loop.py       # SW <-> HW/analyze <-> HW/optimization loop & triple-acceptance tests
```

---

## Quick Start & CLI Reference

Run all commands from `DiffPerf-Workflow/` (Python 3.9+, zero third-party dependencies for `diffperf/`).

### 1. S1–S2: Cold-Start Alignment & E2E Ranking

```bash
python3 -m diffperf adapt-xsai-log --log <path/to/xsai.log> --run-id <run_id>
python3 -m diffperf ingest --run-id <run_id>
python3 -m diffperf rank   --run-id <run_id> --top 10
```

### 2. S3-SW: Audit Context, Probes & Attribution

```bash
# Export self-contained audit context (stage: MODEL | SW | HW)
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage SW

# Record structured attribution result into ledger.json
python3 -m diffperf record --run-id <run_id> --target <target_id> --stage SW --result <result.json>

# Issue & fulfill on-demand probes when sub-stage profiles or traces are missing
python3 -m diffperf request-probe --run-id <run_id> --target <target_id> --stage SW --provider XSAI --spec <spec.json>
python3 -m diffperf attach-probe  --run-id <run_id> --probe-id <probe_id> --result <res.json>
```

### 3. S3-HW: Dual-Graph Diagnosis (`HW/analyze`) & Candidate Gating (`HW/optimization`)

```bash
# A1–A3: Export context & generate paired G_E (LLMCompass) / G_A (XSAI) probe templates
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage HW > context.json
python3 -m diffperf hw-graph-diff --run-id <run_id> --target <target_id> --plan "<fragment_desc>" > graph_plan.json

# A4: Align & diff Expected (G_E) vs Actual (G_A) execution dependency graphs
python3 -m diffperf hw-graph-diff --run-id <run_id> --target <target_id> \
  --expected <ge.json|@probe_id> --actual <ga.json|@probe_id>

# A5: Run closed-loop DAG candidate replay (detects bottleneck shifts) & archive Bottleneck Report
python3 -m diffperf hw-replay   --run-id <run_id> --target <target_id> --changes <changes.json>
python3 -m diffperf hw-diagnose --run-id <run_id> --target <target_id> --report <bottleneck_report.json>

# O1–O2: Pair 4-level joint RTL & model candidate evidence bound to confirmed bottleneck_id
python3 -m diffperf hw-evidence --run-id <run_id> --target <target_id> --plan "<hypothesis>" > cand_plan.json
python3 -m diffperf hw-evidence --run-id <run_id> --target <target_id> \
  --rtl <rtl.json|@probe_id> --model <model.json|@probe_id> --bottleneck-id <bottleneck_id>

# Record HW review & refresh report
python3 -m diffperf record --run-id <run_id> --target <target_id> --stage HW --result <review.json>
python3 -m diffperf report --run-id <run_id>
```

### 4. S4–S5: In-Place Iteration & Automated SW ↔ HW Co-Design Loop

Follow the [required workspace and cleanup procedure](SKILL.md#trace-cleanup).
Each run owns its iteration evidence, accepted results and temporary work.
Request the current scratch path with `python3 -B -m diffperf workspace --run-id "$RUN"`.
Before loop initialization, prepare temporary worktrees from pinned local commits and bind
the executor configuration to the returned paths. Use the existing source path when both
phases share a repository. Populate required hardware submodules and verify the baseline RTL.
Restore an archived run using `workspace --run-id "$RUN" --restore`.

```bash
SW_REPO=$(python3 -B -m diffperf workspace --run-id "$RUN" --checkout blas "$BLAS_INPUT" "$SW_REV")
HW_REPO=$(python3 -B -m diffperf workspace --run-id "$RUN" --checkout XSAI "$RTL_INPUT" "$HW_REV")
```

At the end of the session, run `python3 -B -m diffperf cleanup --run-id "$RUN" --final --apply`
and require `python3 -B -m diffperf cleanup --run-id "$RUN" --check` to exit successfully.

```bash
# Advance an existing run in-place (auto-renders `0.1 Optimization Impact`)
python3 -m diffperf iterate \
  --run-id <run_id> --log <new_xsai.log> --kind sw_opt --tag <tag> \
  --note "<summary>" --applied "<prior recommendation>" --focus-target <target_id>

# Generate and verify baseline RTL first. loop init pins architecture.lock.json.
# Non-XSAI HW executors must declare architecture or architecture_files in config.
# Initialize & preflight automated co-design loop
python3 -m diffperf loop init \
  --run-id <run_id> \
  --executor "$SW_EXECUTOR" --config "$SW_CONFIG" --source-repo "$SW_REPO" \
  --hw-executor "$HW_EXECUTOR" --hw-config "$HW_CONFIG" --hw-source-repo "$HW_REPO" \
  --max-hours 24 --gap-pct 10 --hw-min-gain-pct 1.0 \
  --phase-max-trials 3 --max-no-gain-streak 2 --rerank-every-rounds 2

python3 -m diffperf loop preflight --run-id <run_id>
python3 -m diffperf loop status    --run-id <run_id>

# Execute one atomic step (sw_opt | model_sw_align | model_hw_align | hw_opt)
python3 -m diffperf loop step --run-id <run_id> --action-type sw_opt --summary "<change>"
python3 -m diffperf loop step --run-id <run_id> --action-type model_sw_align --oracle <new.json> --summary "<cal>"

# Phase transitions: SW -> HW/analyze -> HW/optimization [--approve-hw] -> SW
# O5 failure attribution: HW/optimization -> HW/analyze [--back-to-analyze]
python3 -m diffperf loop next-phase --run-id <run_id> --note "<summary>"
python3 -m diffperf loop next-phase --run-id <run_id> --approve-hw --note "<approved candidate>"
python3 -m diffperf loop next-phase --run-id <run_id> --back-to-analyze --note "O5: intermediate metrics improved, downstream unresponsive"
python3 -m diffperf loop switch-target --run-id <run_id>
```

### 5. Offline Verification Suite

Run the full offline test suite (including all 8 synthetic causal-graph verification benchmarks from [`HW_FLOW.md#4.2`](HW_FLOW.md#42-分析方法正确性验证基准待自动化测试套件)):

```bash
python3 -B -m unittest discover -s tests -v
```

---

## Documentation

- [`DESIGN.md`](DESIGN.md) — End-to-end causal differential methodology, S1–S5 closed loop, and tool architecture.
- [`HW_FLOW.md`](HW_FLOW.md) — Execution dependency graph spec (transaction lifecycle tracking & time-proportional attribution), `HW/analyze` (A1–A5), `HW/optimization` (O1–O5), verification benchmarks, and CLI approval rules.
- [`SKILL.md`](SKILL.md) — Agent operational rules, unified layout, and XSAI AME guardrails.
