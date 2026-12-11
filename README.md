# DiffPerf_Workflow

**Agent-Assisted Differential Performance Analysis Workflow for XSAI Optimization**

A workflow that leverages agents to compare the oracle upper-bound model (`LLMCompass`) against XSAI RTL / hardware execution (`XSAI` / `xsai-env`), systematically attributing performance gaps and guiding XSAI optimization.

---

## Overview

When evaluating workloads (e.g., `llama.cpp` running `Qwen3-0.6B` prefill/decode) on XSAI (RISC-V + RVV + CUTE/AME matrix extension), the cycle gap (`Gap = Actual - Oracle`) between the architectural upper-bound model and actual XSAI runs comes from three distinct sources:

| Attribution Category | Stage | Meaning | Action |
| :--- | :---: | :--- | :--- |
| `MODEL_ALIGNMENT_GAP` | **3A** | Architectural/ISA/format costs underestimated or omitted by the oracle model | Calibrate `LLMCompass` to produce a `Calibrated Oracle` |
| `SW_OPTIMIZATION_GAP` | **3B** | Suboptimal kernel implementation, mapping, tiling, packing, or vectorization in software | Optimize `llama.cpp` / runtime kernels to lower `Actual` |
| `UARCH_BOTTLENECK_GAP` | **3C** | Microarchitectural contention or stalls remaining after model alignment and SW optimization | Isolate hardware bottlenecks via PMU/RTL counters and guide XSAI RTL optimization |

**Core principle:** *Calibrate the model first (`3A`), optimize software second (`3B`), and isolate microarchitecture bottlenecks last (`3C`).*

### Hybrid Architecture: Deterministic Engine + Agent Orchestration

- **Deterministic Python Engine (`diffperf/`)**: Handles contract ingestion, conservation checks, 2-stream (`matrix` + `vector`) DAG What-If critical-path ranking, waterfall ledger state transitions, cross-iteration diffs, and Markdown report generation.
- **Agent Orchestration (`SKILL.md` + `workflows/`)**: Delegates cross-repository code auditing and reasoning to schema-enforced Auditor Agents (`3A` Model Alignment, `3B` SW & Mapping, `3C` uArch Bottleneck).
- **On-Demand Probing (`ProbeRequest` / `ProbeResult`)**: When sub-stage profiles or hardware counters are missing, the workflow pauses (`BLOCKED_ON_DATA`), emits a structured probe request for `LLMCompass` or `XSAI`, and resumes once new evidence is attached.

---

## Repository Structure

```text
DiffPerf_Workflow/
├── README.md                  # Project overview and usage guide
├── DESIGN.md                  # Detailed methodology and architecture design
├── SKILL.md                   # Agent skill specification for interactive use
├── diffperf/                  # Deterministic core engine (Python stdlib only)
│   ├── schema.py              # JSON contracts (Oracle/Actual Snapshot, Probe, Ledger)
│   ├── adapters.py            # Cold-start adapters for XSAI logs and comparison CSVs
│   ├── ingest.py              # Step 1: Dual-provider contract alignment & DAG validation
│   ├── ranker.py              # Step 2: Serial & 2-stream async DAG What-If E2E ranking
│   ├── audit_guides.py        # Step 3: Stage 3A/3B/3C checklists & agent output schemas
│   ├── ledger.py              # Step 4: Waterfall ledger, iterations, diffs, report generation
│   ├── render_graph_svg.py    # Runtime DAG visualization helper
│   └── cli.py                 # CLI entrypoint (`python3 -m diffperf`)
├── workflows/                 # Multi-agent orchestration (`run_workflow`)
│   ├── diffperf_analyze.py    # Automated Stage 3A -> 3B -> 3C agent pipeline
│   └── workflow.json          # Workflow input argument schema
├── runs/                      # Persisted iterative analysis runs (`iterations/iter_NNN_*`)
└── tests/                     # Unit tests
```

---

## Quick Start & Usage

Run all commands from the `DiffPerf_Workflow/` root directory (requires Python 3.9+, no third-party packages needed for the core engine).

### 1. CLI Workflow (Step-by-Step)

```bash
# Step 1a: Cold-start from an XSAI llama-bench log or a comparison CSV
python3 -m diffperf adapt-xsai-log --log <path/to/xsai.log> --run-id <run_id>
# or:
python3 -m diffperf adapt-csv --compare-csv <path/to/compare.csv> --run-id <run_id>

# Step 1b: Validate & align Oracle (LLMCompass) + Actual (XSAI) snapshots onto the runtime DAG
python3 -m diffperf ingest --run-id <run_id>

# Step 2: Rank kernel families and operators by Serial & 2-Stream Async E2E impact
python3 -m diffperf rank --run-id <run_id> --top 10

# Step 3: Export audit context for Stage A/B/C and record structured audit results
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage A
python3 -m diffperf record --run-id <run_id> --target <target_id> --stage A --result <result.json>

# Step 3 (when profiling/counter data is missing): Issue & fulfill an on-demand probe
python3 -m diffperf request-probe --run-id <run_id> --target <target_id> --stage B --provider XSAI --spec <spec.json>
python3 -m diffperf attach-probe --run-id <run_id> --probe-id <probe_id> --result <res.json>

# Step 4: Advance an existing run with a new optimization/probe/calibration iteration
python3 -m diffperf iterate \
  --run-id <run_id> \
  --log <path/to/new_xsai.log> \
  --kind sw_opt \
  --tag <iter_tag> \
  --note "<summary of change>"

# Generate report or compare two runs
python3 -m diffperf report --run-id <run_id>
python3 -m diffperf diff --base <run_v1> --curr <run_v2>
python3 -m diffperf merge-iter --base <run_v1> --curr <run_v2> --into <unified_run_id>
```

### 2. Agent-Assisted Usage

- **Interactive Skill Mode**: Register or reference [`SKILL.md`](SKILL.md) (e.g., symlink into `~/.agents/skills/diffperf`) and instruct an agent to analyze a run or target operator. The agent drives `python3 -m diffperf` and executes Stage `3A -> 3B -> 3C` audits interactively.
- **Automated Multi-Agent Pipeline**: After completing Step 1 (`ingest`) and Step 2 (`rank`), invoke `run_workflow` on [`workflows/diffperf_analyze.py`](workflows/diffperf_analyze.py):

  ```json
  {
    "run_id": "<run_id>",
    "target": "auto",
    "max_stage": "C",
    "stop_ratio": 1.2
  }
  ```

  The pipeline automatically selects the top-ranked target (when `target` is `"auto"`), dispatches schema-enforced Auditor Agents through Stages `3A -> 3B -> 3C`, stops early on convergence or `BLOCKED_ON_DATA`, updates `ledger.json`, and renders `report.md`.

### 3. Running Unit Tests

```bash
python3 -m unittest discover -s tests
```

---

## Documentation

- [`DESIGN.md`](DESIGN.md) — Full methodology, DAG What-If formulation, waterfall attribution checklists, and architecture details.
- [`SKILL.md`](SKILL.md) — Agent operational rules, unified iterative layout, and XSAI AME optimization guardrails.
