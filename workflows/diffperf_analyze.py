"""Dynamic run_workflow orchestrator for DiffPerf Step 3 (SW <-> HW Co-Design) auditing.

Run via `run_workflow(ScriptPath=".../DiffPerf-Workflow/workflows/diffperf_analyze.py", Args={...})`.
Expects Step 1 (`ingest`) and Step 2 (`rank`) to have already produced snapshot.json & ranking.json.
"""

import json
import os
import subprocess
import sys

DIFFPERF_ROOT = "/nfs/home/cailuoshan/AIPerfAnalysis/DiffPerf-Workflow"
LLMCOMPASS_ROOT = "/nfs/home/cailuoshan/AIPerfAnalysis/LLMCompass"
XSAI_ROOT = "/nfs/home/cailuoshan/AIPerfAnalysis/xsai-env"

run_id = args["run_id"]
target = args.get("target", "auto")
requested_phase = args.get("phase", "auto").upper()
run_dir = os.path.join(DIFFPERF_ROOT, "runs", run_id)


def run_cli(*cli_args):
    cmd = [sys.executable, "-m", "diffperf", *cli_args]
    res = subprocess.run(cmd, cwd=DIFFPERF_ROOT, capture_output=True, text=True, check=True)
    return res.stdout


phase("Resolve Active Target & Co-Design Phase")
meta_path = os.path.join(run_dir, "case_meta.json")
if os.path.exists(meta_path):
    with open(meta_path, "r", encoding="utf-8") as f:
        active_dir = os.path.join(run_dir, "iterations", json.load(f)["current_iter"])
else:
    active_dir = os.path.join(run_dir, "iterations", "iter_001_baseline")

with open(os.path.join(active_dir, "ranking.json"), "r", encoding="utf-8") as f:
    ranking = json.load(f)

loop_state_path = os.path.join(run_dir, "loop_state.json")
loop_state = json.load(open(loop_state_path, "r", encoding="utf-8")) if os.path.exists(loop_state_path) else {}

if target == "auto":
    target = loop_state.get("active_target") or ranking["recommended_top_category"]
active_phase = (
    loop_state.get("phase", "SW")
    if requested_phase == "AUTO"
    else requested_phase
)
log(f"Selected target='{target}', phase='{active_phase}' for run_id='{run_id}'")

PHASE_ROLES = {
    "SW": "SW Co-Design Auditor (llama.cpp + Model-SW Alignment)",
    "HW": "HW Co-Design Auditor (XSAI uArch + Model-HW Alignment)",
}

phase(f"Step 3 ({active_phase} Phase): {PHASE_ROLES[active_phase]}")
ctx_json = run_cli("audit-context", "--run-id", run_id, "--target", target, "--stage", active_phase)
ctx = json.loads(ctx_json)
schema = ctx["expected_output_schema"]

prompt = (
    f"You are the {PHASE_ROLES[active_phase]} in DiffPerf-Workflow.\n"
    f"Target: `{target}` in run `{run_id}` (Phase: `{active_phase}`).\n"
    f"Repositories available for read-only inspection:\n"
    f"- LLMCompass (Oracle Provider): {LLMCOMPASS_ROOT}\n"
    f"- XSAI / llama.cpp (Actual Provider): {XSAI_ROOT}\n\n"
    f"Audit context packet (metrics, checklist, ledger, attached probes, iteration diff):\n"
    f"```json\n{json.dumps(ctx, indent=2, ensure_ascii=False)}\n```\n\n"
    f"Instructions:\n"
    f"1. Follow `guide.checklist` using real source files and evidence. For HW, start with `gap_review` and `dynamic_plan` "
    f"(see `HW_EVIDENCE.md`): reconcile signed differences/boundaries first, use `hypotheses=[]` if only boundary probes "
    f"are justified, keep `findings=[]` and `delta_uarch_cycles=0` until paired `dynamic_evidence` verifies an exposed "
    f"opportunity (binding exact `evidence_id`, `hypothesis`, `verification_evidence`, and `alternative_review`).\n"
    f"2. If required sub-stage profiles (SW) or PMU/RTL counters (HW) are missing, set status='BLOCKED_ON_DATA' "
    f"and populate `probe_request` with exact provider ('LLMCompass' or 'XSAI'), requested_fields, and suggested_commands.\n"
    f"3. Otherwise set status='DONE', quantify the gap in cycles, and list concrete findings (including any model alignment fixes).\n"
    f"4. Return your result strictly matching the required JSON schema."
)

result = await agent(
    prompt=prompt,
    schema=schema,
    role=f"{PHASE_ROLES[active_phase]} [{target}]",
    type_name="research",
)

res_path = os.path.join(active_dir, f"phase_{active_phase}_{target}_result.json")
with open(res_path, "w", encoding="utf-8") as f:
    json.dump(result, f, indent=2, ensure_ascii=False)

out = run_cli(
    "record", "--run-id", run_id, "--target", target, "--stage", active_phase, "--result", res_path
)
log(out.strip())

phase("Generate Concise Report")
rep_out = run_cli("report", "--run-id", run_id)
log(rep_out.strip())
print(json.dumps({"run_id": run_id, "target": target, "phase": active_phase, "result": result}, indent=2, ensure_ascii=False))
