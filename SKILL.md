---
name: diffperf
description: >-
  Causal differential performance analysis and SW <-> HW co-design workflow
  comparing Oracle (LLMCompass), Expected (G_E), and Actual (G_A / XSAI)
  execution graphs. Use when ingesting snapshots, ranking operators by E2E
  impact, running dual-graph HW diagnosis (A1-A5) and optimization (O1-O5),
  or orchestrating alternating SW <-> HW co-design loops.
---

# DiffPerf Workflow Skill

`DiffPerf-Workflow` implements **Full-Graph Target Selection (Oracle vs Actual) + Local Dual-Graph Causal Diagnosis ($G_E$ vs $G_A$) + Evidence-Gated Verification** (see [`DESIGN.md`](DESIGN.md) and [`HW_FLOW.md`](HW_FLOW.md)).

Use the standard commands and configuration in `executors/` for all runs. Extend the executor if a capability is missing.

## Core Principles

1. **Deterministic math in Python, semantic reasoning in Agents**: Always use `python3 -m diffperf` for ingestion, DAG What-If ranking, dual-graph causal diff (`hw-graph-diff`), closed-loop replay (`hw-replay`), bottleneck archival (`hw-diagnose`), paired candidate gating (`hw-evidence`), ledger updates, and reporting.
2. **S3 Alternating SW ↔ HW Co-Design Loop**:
   - **SW Phase**: verify execution path, collect sub-stage profiles if missing, run atomic `sw_opt` and `model_sw_align`.
   - **HW Phase (`HW/analyze` A1–A5 → `HW/optimization` O1–O5)**:
     - **Mandatory architecture freeze**. Follow HW_FLOW §0.1 before every SW or HW experiment, including automatic approval, probes and custom controllers. Freeze cache capacities and geometry at every level, all bank counts, interface widths, peak bandwidth, matrix and vector compute capacity, clocks, cores, issue width and register counts. Hardware candidates may increase or decrease queue and buffer depths (including ROB, MSHRs and write buffers) and port counts. Verify that these changes preserve every frozen limit, including aggregate peak bandwidth. Register the verified build with `loop init`. Compare source and generated hardware against `architecture.lock.json` before testing. Stop on drift or missing evidence. Never refresh the lock to make a candidate pass. Correct Oracle assumptions via `model_hw_align` with zero measured speedup.
     - **`HW/analyze` (A1–A5)**: First compare stage gaps across the entire target and justify which gap affects completion. Use L0 whole-target timing, then L1 component events (RVV: `python3 -m diffperf.vector_trace`). For unresolved A5 alternatives, add short-window L2 probes on an isolated build and attach results as described in HW_FLOW.md. Build paired Expected Graph $G_E$ and Actual Graph $G_A$ with transaction lifecycle/resource IDs (`FID`/`RID`) and time-proportional cycle attribution, run `hw-graph-diff` and `hw-replay`, and record an A5 diagnosis (`NEED_DATA` / `CONSTRAINT_BOUND` / `LOCALIZED` / `OPPORTUNITY_CONFIRMED`) via `hw-diagnose`.
     - **`HW/optimization` (O1–O5)**: Only enter after an `OPPORTUNITY_CONFIRMED` bottleneck report (`bottleneck_id`) AND `REVIEWABLE` paired candidate evidence (`evidence_id`, meeting `hw_min_gain_pct`) plus human `--approve-hw` unless initialized with `--no-hw-approval` (same evidence checks, default threshold 0.5%). Implement on a probe-free RTL baseline, pass Verilator unit + full-unit smoke tests, and pass clean-binary triple acceptance. On failure (O5), either refine the candidate (O1) or return to A5 (`loop next-phase --back-to-analyze`).
   - **Two-Level Exit Conditions**:
     - *Phase switch*: phase trial/time budget exhausted or `phase_no_gain_streak >= --max-no-gain-streak` (or `CONSTRAINT_BOUND` in `HW/analyze`).
     - *Target exit*: target converged (`< --gap-pct`), dual-phase zero progress in a full `SW+HW` round, or fixed-round global re-rank (`--rerank-every-rounds`).
     - *Global stop*: `STOP_TIME_LIMIT`, `STOP_CONVERGED_E2E`, or `STOP_MAX_TRIALS`.
3. **On-Demand Probing (`ProbeRequest` / `ProbeResult`)**: Never guess missing sub-stage profiles or transaction traces. Issue a `ProbeRequest` (`MODEL`/`SW`/`HW`) targeting `LLMCompass` or `XSAI`, pause (`BLOCKED_ON_DATA`), and resume once results are attached.

## Unified Iterative Layout

Every controller, manual experiment, executor and automatic approval uses one run root.
Use `python3 -B -m diffperf workspace --run-id "$RUN"` to allocate this iteration's working directory.
Apply [the cleanup gate](#trace-cleanup) before starting another round and before reporting completion.

```text
runs/<run_id>/
├── case_meta.json, ledger.json, loop_state.json, architecture.lock.json
├── report.md, cleanup.jsonl              # summaries and removal records
├── iterations/iter_NNN_<tag>/            # reports, decisions, snapshots, samples
│   ├── probes/                           # request and result under original owner
│   ├── hw_diagnosis/, hw_evidence/
│   └── trial_NNN_<tag>/                  # patch, verified measurements and decision
├── accepted/                             # final image, commit history and checksums
└── tmp/                                  # temporary, empty or absent at completion
    ├── source/                           # registered Git worktrees for this session
    ├── iter_NNN_<tag>/                   # manual scratch and trace analysis
    └── trial_NNN_<tag>/                  # executor builds and isolated staging
```

Never create sibling workspaces, hidden campaign directories or run-specific automation under `control/`.
Put reusable logic in diffperf or executors. Keep all local generated artifacts inside the run.
Existing input repositories, tool installations and the remote board service have separate lifetimes.
Use temporary worktrees before editing, pin each revision, and set the executor's source paths
to those returned by `workspace --checkout NAME LOCAL_REPOSITORY REVISION`.
Use `workspace --restore` for an archived run. Verify the locked inputs and regenerate the RTL
before measuring. Never replace the frozen architecture with a candidate.

## XSAI AME Software Optimization Guardrails (Mandatory)

When modifying any XSAI AME/matrix kernel (`llama.cpp/ggml/src/ggml-cpu/arch/riscv/ame/*.c[pp]`):
1. **Pre-Fault All Matrix Buffers Before `MLA`/`MLB`/`MSC`**: XSAI hardware does not report a valid faulting VA on matrix page faults. Pre-fault any new/resized buffer with CPU writes (`memset`) + `asm volatile("fence rw, rw" ::: "memory")`.
2. **L1D ↔ L2 Coherence**: Always execute `fence rw, rw` after CPU/RVV writes to packed panels before `MLA`/`MLB` reads from L2.
3. **MSC Anti-Deadlock & RVV Widening Limit**: Keep `i8 -> i16 -> f32` RVV widening below `LMUL=8`, and avoid overlapping vector memory ops while `MSC`/`mrelease` is pending without sync.

## Standard Commands

```bash
# S1–S2: Cold-start & E2E Ranking
python3 -m diffperf adapt-xsai-log --log <xsai.log> --run-id <run_id>
python3 -m diffperf ingest --run-id <run_id>
python3 -m diffperf rank   --run-id <run_id> --top 10

# S3: Audit Context, Probes & Attribution (stage: MODEL | SW | HW)
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage SW
python3 -m diffperf record        --run-id <run_id> --target <target_id> --stage SW --result <result.json>
python3 -m diffperf request-probe --run-id <run_id> --target <target_id> --stage HW --provider XSAI --spec <spec.json>
python3 -m diffperf attach-probe  --run-id <run_id> --probe-id <probe_id> --result <res.json>

# S3-HW (HW/analyze A1–A5): Dual-Graph Causal Diff, Closed-Loop Replay & Bottleneck Report
python3 -m diffperf hw-graph-diff --run-id <run_id> --target <target_id> --plan "<fragment>"
python3 -m diffperf hw-graph-diff --run-id <run_id> --target <target_id> --expected <ge.json|@probe> --actual <ga.json|@probe>
python3 -m diffperf hw-replay     --run-id <run_id> --target <target_id> --changes <changes.json>
python3 -m diffperf hw-diagnose   --run-id <run_id> --target <target_id> --report <bottleneck_report.json>

# S3-HW (HW/optimization O1–O2): Candidate Evidence & ROI Gating
python3 -m diffperf hw-evidence   --run-id <run_id> --target <target_id> --plan "<hypothesis>"
python3 -m diffperf hw-evidence   --run-id <run_id> --target <target_id> --rtl <rtl.json|@probe> --model <model.json|@probe> --bottleneck-id <bid>
python3 -m diffperf record        --run-id <run_id> --target <target_id> --stage HW --result <review.json>

# S4–S5: Iteration, Reporting & Automated Co-Design Loop
python3 -m diffperf iterate       --run-id <run_id> --log <new.log> --kind sw_opt --tag <tag> --note "<summary>"
python3 -m diffperf report        --run-id <run_id>
python3 -m diffperf loop init       --run-id <run_id> --executor <plugin.py:Class> --config <cfg.json> --source-repo <repo>
python3 -m diffperf loop preflight  --run-id <run_id>
python3 -m diffperf loop status     --run-id <run_id>
python3 -m diffperf loop step       --run-id <run_id> --action-type sw_opt --summary "<change>"
python3 -m diffperf loop next-phase --run-id <run_id> [--approve-hw | --back-to-analyze] --note "<summary>"
python3 -m diffperf loop switch-target --run-id <run_id>
```

## Trace cleanup

1. Send all temporary local outputs to the assigned workspace. This includes raw captures,
   decode databases, generated RTL, replay buffers, objects, CMake files, caches, temporary firmware
   and simulation copies. Use the executor work_dir for every plugin. The XSAI generator may
   build inside its registered temporary source tree. The loop collects its build and out directories
   after verification. Never write through a link or share output directories across runs.
2. Keep decisions, patches, input versions, configuration, logs, pairing, no-drop checks,
   representative samples and replay evidence under the owning iteration. Link them from the report.
   The loop archives completed trials, including verification failures, before cleanup. An interrupted
   job with no decision remains pending. Inspect it before continuing. Never delete unverified work.
3. For manual analysis, close the workspace with the evidence paths **relative to that workspace**.
   Include the sample, pairing and verification records used for each capture. The command hashes raw
   captures and verifies archived evidence before it removes the entire temporary directory.
   A full decode after removal requires a new capture. To share a sealed read-only capture, add
   `--retain-through N --reason "last dependent analysis"`. Advancing past N retires the workspace.
   A .keep-trace marker or an open request in the same workspace prevents deletion. Resolve the
   dependency first. Unrelated ledger entries do not veto cleanup.
4. At every exit, including time and budget stops, run the finalizer and require the read-only check
   to succeed. The loop invokes finalization on terminal steps. Manual and scheduled drivers must
   also finalize when stopping between steps. Save the cleanup record. Any failed check blocks
   completion. Preserve dirty sources and incomplete evidence for recovery.

```bash
W=$(python3 -B -m diffperf workspace --run-id "$RUN")
# Write the temporary data and selected proof files into "$W", then render the report.
python3 -B -m diffperf report --run-id "$RUN"
python3 -B -m diffperf cleanup --run-id "$RUN" --apply \
  --decision "LOCALIZED" --evidence samples.npz pair.json check.log diagnosis.json
python3 -B -m diffperf cleanup --run-id "$RUN" --final --apply
python3 -B -m diffperf cleanup --run-id "$RUN" --check
```

Only registered paths under `tmp/` can be removed. The check rejects misplaced output,
unrecognized top-level directories, links, invalid accepted checksums and remaining workspaces.
The finalizer verifies recoverable Git history before releasing clean worktrees. Never delete
an entire run or change an architecture lock to pass cleanup.

## Automated Multi-Agent Orchestration

Invoke `run_workflow` on `workflows/diffperf_analyze.py` with `Args={"run_id": "<run_id>", "target": "<target_id_or_auto>", "phase": "SW"}`.
