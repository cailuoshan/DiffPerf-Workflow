# DiffPerf Workflow

**Agent-Assisted Differential Performance Analysis & SW ↔ HW Co-Design Workflow for XSAI**

A workflow that leverages agents to compare the oracle upper-bound model (`LLMCompass`) against XSAI RTL / hardware execution (`XSAI` / `xsai-env`), systematically attributing performance gaps and driving executor-decoupled **SW ↔ HW co-design** iterations.

---

## Overview

When evaluating workloads (e.g., `llama.cpp` running `Qwen3-0.6B` prefill/decode) on XSAI (RISC-V + RVV + CUTE/AME matrix extension), the cycle gap (`Gap = Actual - Oracle`) comes from three distinct sources:

| Attribution Category | Co-Design Phase | Meaning | Action |
| :--- | :---: | :--- | :--- |
| `SW_OPTIMIZATION_GAP` | **SW Phase** | Suboptimal kernel implementation, mapping, tiling, packing, or vectorization in software | Optimize `llama.cpp` / runtime kernels (`sw_opt`) to lower `Actual` |
| `MODEL_ALIGNMENT_GAP` | **SW & HW Phases** | Architectural/ISA/format or hardware-resource costs underestimated/omitted by the oracle | Calibrate `LLMCompass` iteratively (`model_sw_align` / `model_hw_align`) |
| `UARCH_BOTTLENECK_GAP` | **HW Phase** | Microarchitectural contention or stalls (ports, banks, FIFO, DRAM) limiting performance | Fast path: reconcile gaps, test alternatives, target counters, evaluate What-If; Slow path (approval-gated): XSAI RTL optimization (`hw_opt`), then return to SW Phase |

**Core principle:** *Alternate **SW ↔ HW Co-Design** per operator with evidence-driven model calibration, two-level exit conditions, and fixed-round global re-ranking.*

- **HW Guardrails & Dynamic Evidence** (see [`HW_EVIDENCE.md`](HW_EVIDENCE.md)):
  - **Fixed architecture**: Treat cache capacity, bank counts, PE geometry, bus widths, and peak bandwidth as fixed design inputs; match Oracle to build evidence first (`model_hw_align`) and exclude capacity probes, peak-BW microbenchmarks, or resource resizing.
  - **Paired dynamic gate**: Run `audit-context --stage HW` (`gap_review`), plan/import paired RTL + model window exports via `hw-evidence`, and require a snapshot-bound `REVIEWABLE` `evidence_id` before unlocking `hw_opt`.

### Hybrid Architecture: Deterministic Engine + Pluggable Executors + Agent Orchestration

- **Deterministic Python Engine (`diffperf/`)**: Contract ingestion, conservation checks, 2-stream (`matrix` + `vector`) DAG What-If critical-path ranking, SW ↔ HW co-design loop state machine (`opt_loop.py`), cross-iteration diffs, and concise Markdown reports.
- **Pluggable Target Executors (`executors/`)**: Completely decoupled from the generic loop via the 3-method `BaseExecutor` interface (`preflight`, `build_and_verify`, `measure`), e.g. `executors/xsai_pldm_z1.py` (llama.cpp build → full-system gcpt.bin upload → NEMU correctness → Palladium Z1 measurement).
- **Agent Orchestration (`SKILL.md` + `workflows/`)**: Delegates cross-repository auditing and code optimization to schema-enforced Agents (`SW Co-Design Auditor` & `HW Co-Design Auditor`).
- **On-Demand Probing (`ProbeRequest` / `ProbeResult`)**: When sub-stage profiles or PMU/RTL counters are missing, pauses (`BLOCKED_ON_DATA`), emits a structured probe request, and resumes once new evidence is attached.

---

## Repository Structure

```text
DiffPerf-Workflow/
├── README.md                  # Project overview and usage guide
├── DESIGN.md                  # Detailed methodology and architecture design
├── SKILL.md                   # Agent skill specification for interactive use
├── diffperf/                  # Deterministic core engine (Python stdlib only)
│   ├── schema.py              # JSON contracts (Oracle/Actual Snapshot, Probe, Ledger)
│   ├── adapters.py            # Adapters for XSAI logs and comparison CSVs
│   ├── ingest.py              # Step 1: Dual-provider contract alignment & DAG validation
│   ├── ranker.py              # Step 2: Serial & 2-stream async DAG What-If E2E ranking
│   ├── audit_guides.py        # Step 3: SW/HW co-design checklists & agent output schemas
│   ├── ledger.py              # Step 4: Attribution ledger, iterations, diffs, concise report
│   ├── opt_loop.py            # Step 5: Generic executor-decoupled SW <-> HW co-design loop
│   ├── render_graph_svg.py    # Runtime DAG visualization helper
│   └── cli.py                 # CLI entrypoint (`python3 -m diffperf`)
├── executors/                 # Pluggable hardware/simulator executors
│   ├── xsai_pldm_z1.py        # XSAI llama.cpp -> NEMU verify -> Palladium Z1 executor
│   └── xsai_pldm_z1.json      # Scenario configuration
├── workflows/                 # Multi-agent orchestration (`run_workflow`)
│   ├── diffperf_analyze.py    # Automated SW <-> HW co-design audit pipeline
│   └── workflow.json          # Workflow input argument schema
├── runs/                      # Persisted unified iterative runs (`iterations/iter_NNN_*`)
└── tests/                     # Unit tests (`test_diffperf.py`, `test_opt_loop.py`)
```

---

## Quick Start & Usage

Run all commands from `DiffPerf-Workflow/` (requires Python 3.9+, stdlib only for the core engine).

### 1. Analysis & Iterative Tracking

```bash
# Step 1: Adapt XSAI log (or CSV) and align Oracle + Actual contracts onto the runtime DAG
python3 -m diffperf adapt-xsai-log --log <path/to/xsai.log> --run-id <run_id>
python3 -m diffperf ingest --run-id <run_id>

# Step 2: Rank kernel families and categories by Serial & 2-Stream Async E2E impact
python3 -m diffperf rank --run-id <run_id> --top 10

# Step 3: Export SW/HW co-design audit context & record structured findings
python3 -m diffperf audit-context --run-id <run_id> --target <target_id> --stage SW
python3 -m diffperf record --run-id <run_id> --target <target_id> --stage B --result <result.json>

# Step 4: Advance an existing run in-place (auto-renders `0.1 Optimization Impact`)
python3 -m diffperf iterate \
  --run-id <run_id> --log <new_xsai.log> --kind sw_opt --tag <tag> \
  --note "<summary>" --applied "<prior recommendation>" --focus-target <target_id>

python3 -m diffperf report --run-id <run_id>
python3 -m diffperf diff --base <run_v1> --curr <run_v2>
```

### 2. Automated SW ↔ HW Co-Design Loop

```bash
# Initialize loop on an existing or new run with a pluggable executor
python3 -m diffperf loop init \
  --run-id <run_id> \
  --executor executors/xsai_pldm_z1.py:XsaiPldmZ1Executor \
  --config executors/xsai_pldm_z1.json \
  --source-repo /nfs/home/cailuoshan/AIPerfAnalysis/xsai-env/software/llama.cpp \
  --max-hours 24 --gap-pct 10 --phase-max-trials 3 --max-no-gain-streak 2 --rerank-every-rounds 2

# Read-only preflight (checks repo, run state, and Z1 connectivity without launching a job)
python3 -m diffperf loop preflight --run-id <run_id>

# Check status, two-level exit/phase recommendations, and active target backlog
python3 -m diffperf loop status --run-id <run_id>

# Run one atomic step (verify -> measure -> accept & commit OR rollback; or model calibration)
python3 -m diffperf loop step --run-id <run_id> --action-type sw_opt --summary "<change>"
python3 -m diffperf loop step --run-id <run_id> --action-type model_sw_align --oracle <new.json> --summary "<cal>"

# Advance phase (SW -> HW/fast -> [optional --approve-hw -> HW/slow] -> SW) or switch target
python3 -m diffperf loop next-phase --run-id <run_id> --note "<summary>"
python3 -m diffperf loop switch-target --run-id <run_id>
```

### 3. Running Unit Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## Documentation

- [`DESIGN.md`](DESIGN.md) — Full methodology, DAG What-If formulation, SW ↔ HW co-design loop, and decoupled executor architecture.
- [`SKILL.md`](SKILL.md) — Agent operational rules, unified iterative layout, co-design commands, and XSAI AME optimization guardrails.
- [`HW_EVIDENCE.md`](HW_EVIDENCE.md) — Step 3 HW fixed-architecture guardrails, paired RTL/model dynamic evidence contract, and RTL approval gating.

### Building a Z1 RTL Candidate

Load the `xsai-env` toolchain and run from the workflow root (use a new remote directory per candidate so the baseline Z1 build stays intact for controls):

```bash
python3 -m executors.xsai_pldm_rtl /nfs/home/USER/XSAI-TAG runs/CASE/trials/TAG/rtl
# Resume monitoring after a disconnect:
python3 -m executors.xsai_pldm_rtl /nfs/home/USER/XSAI-TAG runs/CASE/trials/TAG/rtl --resume
```

- **Build flow**: Runs local `sim-verilog`, archives the XSAI tree (including hidden files & symlinks), transfers via SFTP with SHA-256 verification, and starts remote `pldm-build` (full log stays on Z1; local dir keeps manifest + tail log). Use a clean local tree and regenerate `SimTop` after flag changes.
- **OptLoop integration**: Select `executors/xsai_pldm_rtl.py:XsaiRtlExecutor` with the Z1 config and XSAI hardware repo. Set `ggml_ame_log=0` to keep profile counters without verbose logging. Reuse the same NEMU-verified binary across baseline and candidate RTL directories for paired measurements.
