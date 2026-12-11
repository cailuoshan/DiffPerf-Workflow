"""Dynamic run_workflow orchestrator for DiffPerf Step 3 (3A -> 3B -> 3C) attribution.

Run via `run_workflow(ScriptPath=".../DiffPerf_Workflow/workflows/diffperf_analyze.py", Args={...})`.
Expects Step 1 (`ingest`) and Step 2 (`rank`) to have already produced snapshot.json & ranking.json.
"""

import json
import os
import subprocess
import sys

DIFFPERF_ROOT = "/nfs/home/cailuoshan/AIPerfAnalysis/DiffPerf_Workflow"
LLMCOMPASS_ROOT = "/nfs/home/cailuoshan/AIPerfAnalysis/LLMCompass"
XSAI_ROOT = "/nfs/home/cailuoshan/AIPerfAnalysis/xsai-env"

run_id = args["run_id"]
target = args.get("target", "auto")
max_stage = args.get("max_stage", "C").upper()
stop_ratio = float(args.get("stop_ratio", 1.2))
run_dir = os.path.join(DIFFPERF_ROOT, "runs", run_id)


def run_cli(*cli_args):
    cmd = [sys.executable, "-m", "diffperf", *cli_args]
    res = subprocess.run(cmd, cwd=DIFFPERF_ROOT, capture_output=True, text=True, check=True)
    return res.stdout


phase("Load Step 2 Ranking & Select Target")
meta_path = os.path.join(run_dir, "case_meta.json")
if os.path.exists(meta_path):
    with open(meta_path, "r", encoding="utf-8") as f:
        active_dir = os.path.join(run_dir, "iterations", json.load(f)["current_iter"])
else:
    active_dir = os.path.join(run_dir, "iterations", "iter_001_baseline")
ranking_path = os.path.join(active_dir, "ranking.json")
with open(ranking_path, "r", encoding="utf-8") as f:
    ranking = json.load(f)

if target == "auto":
    target = ranking["recommended_top_family"]
log(f"Selected target='{target}' for run_id='{run_id}' (max_stage={max_stage})")

STAGE_ORDER = ["A", "B", "C"]
STAGE_ROLES = {
    "A": "Model Alignment Auditor (LLMCompass)",
    "B": "SW & Mapping Auditor (llama.cpp)",
    "C": "uArch Bottleneck Auditor (XSAI)",
}

summary = {"run_id": run_id, "target": target, "stages": {}}

for stage in STAGE_ORDER:
    if STAGE_ORDER.index(stage) > STAGE_ORDER.index(max_stage):
        break

    phase(f"Stage 3{stage}: {STAGE_ROLES[stage]}")
    ctx_json = run_cli("audit-context", "--run-id", run_id, "--target", target, "--stage", stage)
    ctx = json.loads(ctx_json)
    schema = ctx["expected_output_schema"]

    prompt = (
        f"You are the {STAGE_ROLES[stage]} in DiffPerf_Workflow.\n"
        f"Target: `{target}` in run `{run_id}` (Stage 3{stage}).\n"
        f"Repositories available for read-only inspection:\n"
        f"- LLMCompass (Oracle Provider): {LLMCOMPASS_ROOT}\n"
        f"- XSAI / llama.cpp (Actual Provider): {XSAI_ROOT}\n\n"
        f"Audit context packet (metrics, checklist, prior ledger, attached probes):\n"
        f"```json\n{json.dumps(ctx, indent=2, ensure_ascii=False)}\n```\n\n"
        f"Instructions:\n"
        f"1. Follow every item in `guide.checklist` using real source files and evidence.\n"
        f"2. If required sub-stage profiles or hardware counters are missing, set status='BLOCKED_ON_DATA' "
        f"and populate `probe_request` with exact provider ('LLMCompass' or 'XSAI'), requested_fields, and suggested_commands.\n"
        f"3. Otherwise set status='DONE', quantify the gap attributable to this stage in cycles, and list concrete findings.\n"
        f"4. Return your result strictly matching the required JSON schema."
    )

    result = await agent(
        prompt=prompt,
        schema=schema,
        role=f"{STAGE_ROLES[stage]} [{target}]",
        type_name="research",
    )
    summary["stages"][stage] = result

    res_path = os.path.join(active_dir, f"stage_{stage}_{target}_result.json")
    with open(res_path, "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)

    out = run_cli(
        "record", "--run-id", run_id, "--target", target, "--stage", stage, "--result", res_path
    )
    log(out.strip())

    if result.get("status") == "BLOCKED_ON_DATA":
        log(f"Stage 3{stage} blocked on missing data for '{target}'. Stopping waterfall.")
        break

    # Check if residual gap has converged
    with open(os.path.join(run_dir, "ledger.json"), "r", encoding="utf-8") as f:
        ledger = json.load(f)
    entry = ledger["targets"][target]
    cal_oracle = max(1, entry["calibrated_oracle_cycles"])
    remaining = max(0, entry["waterfall"]["residual_cycles"])
    if (cal_oracle + remaining) / cal_oracle <= stop_ratio:
        log(f"Residual gap converged (<= {stop_ratio}x) after Stage 3{stage}. Stopping waterfall.")
        break

phase("Generate Final Report")
rep_out = run_cli("report", "--run-id", run_id)
log(rep_out.strip())
print(json.dumps(summary, indent=2, ensure_ascii=False))
