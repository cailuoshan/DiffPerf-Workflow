---
name: diffperf
description: >-
  Structured performance gap attribution workflow comparing Oracle upper bounds
  (LLMCompass) against actual runs (XSAI / llama.cpp). Use when ingesting
  comparison data, ranking operators by E2E impact on the runtime DAG, running
  3-stage waterfall attribution (3A Model Alignment -> 3B SW & Mapping -> 3C
  Microarchitecture Bottleneck), or issuing on-demand instrumentation probes to
  LLMCompass or XSAI.
---

# DiffPerf Workflow Skill

`DiffPerf-Workflow` treats **`LLMCompass` (Oracle Provider)** and **`XSAI / xsai-env` (Actual Provider)** as two parallel external projects communicating via standardized JSON contracts.

## Core Principles

1. **Deterministic math in Python, semantic reasoning in Agents**: Always use `python -m diffperf` for ingestion, DAG What-If ranking, ledger updates, and cross-run diffs. Never compute cycle sums or critical-path makespans by hand.
2. **Strict Waterfall Order (`3A -> 3B -> 3C`)**:
   - **Stage 3A (Model Alignment)**: Calibrate LLMCompass first (`Calibrated_Oracle = Oracle + delta_model`).
   - **Stage 3B (SW & Mapping)**: Audit `llama.cpp` kernel & flags against `best_mapping`.
   - **Stage 3C (uArch Bottleneck)**: Only after Model & SW gaps are isolated, attribute remaining gap to XSAI microarchitecture units.
3. **On-Demand Instrumentation (`ProbeRequest` / `ProbeResult`)**: Never guess missing sub-stage profiles or hardware counters. Issue a `ProbeRequest` targeting `LLMCompass` or `XSAI`, pause (`BLOCKED_ON_DATA`), and resume once the external project runs and returns `probe_result.json`.

## Unified Iterative Layout (New Run vs. Add Iteration)

Every `runs/<run_id>/` uses the **exact same clean iterative directory layout** (zero root duplication):

```text
runs/<run_id>/
├── case_meta.json                      # current_iter + iteration timeline
├── ledger.json                         # cross-iteration waterfall ledger
├── report.md                           # concise unified report (~80 lines)
├── probes/                             # cross-iteration ProbeRequest / ProbeResult
└── iterations/
    ├── iter_001_baseline/              # raw/, oracle/actual/snapshot/ranking.json, stage_*.json, iter_report.md
    └── iter_002_<tag>/                 # + diff_from_prev.json
```

Choose by user prompt:
- **Start a New Run** (fresh `iter_001_baseline` under a new `--run-id <new_id>`):
  - `adapt-xsai-log` (or `adapt-csv`) -> `ingest` -> `rank` -> `3A -> 3B -> 3C` -> `report`.
- **Add an Iteration to an Existing Run** (in-place `iter_002_<tag>` inside `runs/<existing_id>/`):
  - `python3 -m diffperf iterate --run-id <existing_id> [--log <new.log> | --actual <json>] [--oracle <json>] --kind <probe|model_cal|sw_opt|uarch_opt> --tag <tag> --note "<summary>" [--applied "<prior recommendation implemented>"] [--focus-target <target_id>] [--fulfill <probe_id>]`.
  - Automatically computes `diff_from_prev.json` (with `applied_changes`, `focus_targets`, and `category_diffs` + `family_diffs`), carries forward valid Stage 3A findings (unless `model_cal`), invalidates only shifted targets' Stage 3B/3C, auto-fulfills probes if specified, and refreshes `report.md` (**reporting `0.1 Optimization Impact` before the new round's S1–S4 data and recommendations**).
- **Merge Two Existing Runs into One Iterative Run**:
  - `python3 -m diffperf merge-iter --base <run_v1> --curr <run_v2> --into <unified_id>`

## XSAI AME Software Optimization Guardrails (Mandatory)

When implementing or modifying any XSAI AME/matrix kernel (`xsai-env/software/llama.cpp/ggml/src/ggml-cpu/arch/riscv/ame/*.c[pp]`):

1. **Pre-Fault All Matrix Buffers Before `MLA`/`MLB`/`MSC` (CRITICAL)**:
   - XSAI RTL/Palladium hardware does **not** report a valid faulting virtual address on matrix page faults (e.g., `MSC` hitting an untouched Linux lazy page raises `cause=0x0f`, `badaddr=0x3` -> `SIGSEGV`).
   - Whenever adding, resizing, or shifting any workspace/output buffer read or written by `MLA`/`MLB`/`MSC` (especially `MSC` destination tiles such as `tile_c`, `ws.scores`, `ws.pv`), software **MUST** pre-fault all pages with a CPU write (e.g., `memset(buf, 0, bytes)`) followed by `asm volatile("fence rw, rw" ::: "memory")` before executing matrix instructions.
   - Never assume `params->wdata` pages were already dirtied by earlier operators—expanding workspace size shifts later sub-buffers into untouched anonymous pages.
2. **L1D ↔ L2 Coherence**: Always execute `fence rw, rw` after CPU/RVV writes to packed panels before `MLA`/`MLB` reads them from L2.
3. **MSC Anti-Deadlock & RVV Widening Limit**: Keep `i8 -> i16 -> f32` RVV widening below `LMUL=8` (`e8m1 -> i16m2 -> f32m4`), and do not issue overlapping vector memory ops while `MSC`/`mrelease` is pending without sync.

## Concise, Traceable Reporting Rule

- Every `Stage A/B/C` result JSON should include concise `findings` (`item`, `evidence`, `estimated_cycles`, `recommended_fix`), `next_action`, and optionally `conclusion_summary` / `gate_decision`.
- `report.md` is deterministically rendered by `diffperf report` and kept **concise and scannable** across multi-iteration runs:
  - Top-level `report.md` shows the 1-row-per-iteration Evolution Table, **Section `0.1 Optimization Impact`** (which prior recommendations were applied + Before/After table for E2E, target ops, and all other ops), current S1 config/profile summary, Top-6 S2 ranking, compact S3A–S3C conclusion & findings tables, and **only `OPEN` probes**.
  - Per-iteration full snapshots live in `iterations/<iter_id>/iter_report.md` and `stage_*.json`.

## Standard Commands

Run from `/nfs/home/cailuoshan/AIPerfAnalysis/DiffPerf-Workflow`:

```bash
# Step 1a: Cold-start from XSAI log or compare CSV -> dual-provider JSON contracts
python3 -m diffperf adapt-xsai-log --log <xsai.log> --run-id <run_id>
python3 -m diffperf adapt-csv --compare-csv <csv_file_path> --run-id <run_id>

# Step 1b: Validate & align Oracle + Actual contracts onto runtime DAG
python3 -m diffperf ingest --run-id <run_id>

# Step 2: Rank kernel families, categories, and nodes by Serial & 2-Stream Async E2E impact
python3 -m diffperf rank --run-id <run_id> --top 10

# Step 3: Export standardized audit context for Stage A, B, or C (auto-includes iteration diff)
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage A

# Step 3: Record structured JSON result and advance waterfall ledger
python3 -m diffperf record --run-id <run_id> --target <target_id> --stage A --result <result.json>

# Step 3 (if data missing): Request probe from LLMCompass or XSAI, then attach result
python3 -m diffperf request-probe --run-id <run_id> --target <target_id> --stage B --provider XSAI --spec <spec.json>
python3 -m diffperf attach-probe --run-id <run_id> --probe-id <probe_id> --result <res.json>

# Step 4: In-place iteration (same context), report, merge, or cross-run diff
python3 -m diffperf iterate --run-id <run_id> --log <new.log> --kind sw_opt --tag <tag> --note "<what changed>"
python3 -m diffperf merge-iter --base <run_v1> --curr <run_v2> --into <unified_id>
python3 -m diffperf report --run-id <run_id>
python3 -m diffperf diff --base <run_v1> --curr <run_v2>
```

## Automated S3B Software Optimization Loop (Executor-Decoupled)

DiffPerf separates the **generic S3B optimization loop** (`diffperf/opt_loop.py`) from **scenario-specific executors** (`executors/<name>.py` subclassing `BaseExecutor` with 3 methods: `preflight`, `build_and_verify`, `measure`).

### Loop Lifecycle (Works on Existing or New Runs)

1. **Initialize loop** on an existing campaign run (e.g., `qwen3_0.6b_pp128_261203_campaign`) or a new run:
   ```bash
   python3 -m diffperf loop init \
     --run-id <run_id> \
     --executor executors/xsai_pldm_z1.py:XsaiPldmZ1Executor \
     --config executors/xsai_pldm_z1.json \
     --source-repo /nfs/home/cailuoshan/AIPerfAnalysis/xsai-env/software/llama.cpp \
     --max-hours 24 --gap-pct 10
   ```
2. **Preflight** (read-only check of source repo, run state, and hardware connectivity—e.g. Z1 SSH + `test_server`—without launching a perf run):
   ```bash
   python3 -m diffperf loop preflight --run-id <run_id>
   ```
3. **Iterate until Stop Condition** (`STOP_TIME_LIMIT`, `STOP_CONVERGED_E2E` when E2E gap vs Oracle `< gap_pct`, `STOP_CONVERGED_S3B`, or `STOP_MAX_TRIALS`):
   - Check `python3 -m diffperf loop status --run-id <run_id>` to inspect stop status and the ranked remaining S3B backlog.
   - Implement **one** S3B software optimization in `--source-repo` (following the XSAI AME Guardrails above).
   - Run one atomic trial (build + correctness verify → perf measure → **accept & independent git commit** OR **automatic git rollback**):
     ```bash
     python3 -m diffperf loop step \
       --run-id <run_id> --target <target_id> \
       --summary "<concise change>" --applied "<prior 3B finding>"
     ```
   - If `ACCEPTED`, re-run Step 3A/3B on the new Top-1 target to refresh the S3B backlog, then repeat.

## Automated Multi-Agent Orchestration

To run Stage 3A -> 3B -> 3C automatically with schema-enforced Auditor Agents, invoke `run_workflow` on:
- `/nfs/home/cailuoshan/AIPerfAnalysis/DiffPerf-Workflow/workflows/diffperf_analyze.py`
with `Args={"run_id": "<run_id>", "target": "<target_id_or_auto>", "max_stage": "C"}`.
