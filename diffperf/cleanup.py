"""Dispose of local trace intermediates after a completed analysis."""
import json
import os
import warnings
from datetime import datetime, timezone
from pathlib import Path

TRACE_DATA = {"trace.bin", "trace.db", "linked.jsonl", "uops.jsonl"}
TRACE_FILES = TRACE_DATA | {"paths.csv", "prediction.csv", "mask.csv", "disasm.txt"}
PROTECTED = {"accepted", "hw_evidence", "hw_diagnosis", "source", ".git"}


def cleanup(run_dir, group="iterations", name=None, *, apply=False):
    """Limit traversal to one recorded iteration or trial. Never follow symlinks."""
    root = Path(run_dir)
    if group not in ("iterations", "trials") or root.is_symlink() or (root / group).is_symlink():
        raise ValueError("Expected a local iterations or trials directory")
    if group == "iterations":
        meta = json.loads((root / "case_meta.json").read_text())
        name = name or meta["current_iter"]
        known = {i["iter_id"] for i in meta["iterations"]}
    else:
        state = json.loads((root / "loop_state.json").read_text())
        known = {t["trial_id"] for t in state["trials"]
                 if t.get("status") in {"ACCEPTED", "REJECTED_NO_GAIN", "REJECTED_NO_TARGET_GAIN",
                                        "ACCEPTED_MODEL_ALIGN"}}
    if not name or name not in known or Path(name).name != name or name in (".", ".."):
        raise ValueError("Unknown or invalid cleanup scope")
    scope = root / group / name
    if scope.is_symlink() or not scope.is_dir():
        raise ValueError(f"Missing or linked scope: {scope}")
    ledger = root / "ledger.json"
    if ledger.exists():
        targets = json.loads(ledger.read_text()).get("targets", {})
        if any(t.get("status", "").endswith(("BLOCKED_ON_DATA", "READY_TO_RESUME"))
               for t in targets.values()):
            return dict(scope=f"{group}/{name}", files={}, bytes=0, pinned=[],
                        applied=False, skipped="BLOCKED_ON_DATA")
    files = {}
    pinned = []

    def fail(exc):
        raise exc

    for base, dirs, names in os.walk(scope, onerror=fail):
        folder = Path(base)
        if ".keep-trace" in names or ".keep-trace" in dirs:
            pinned.append(str(folder.relative_to(scope)))
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if d not in PROTECTED and not (folder / d).is_symlink()]
        # Generic CSV and disassembly names outside trace workspaces may be inputs.
        workspace = set(folder.relative_to(scope).parts) & {"trace", "traces", "raw", "vector_l1"}
        candidates = TRACE_FILES if workspace or TRACE_DATA.intersection(names) else TRACE_DATA
        for leaf in candidates.intersection(names):
            path = folder / leaf
            if path.is_symlink() or not path.is_file():
                continue
            files[str(path.relative_to(scope))] = path.stat().st_size
    result = dict(scope=f"{group}/{name}", files=files, bytes=sum(files.values()),
                  pinned=pinned, applied=apply)
    if apply and files:
        manifest = scope / "trace-cleanup.jsonl"
        if manifest.is_symlink() or (manifest.exists() and manifest.stat().st_nlink != 1):
            raise ValueError("Refusing linked cleanup manifest")
        with manifest.open("a") as log:
            for rel, size in sorted(files.items()):
                (scope / rel).unlink()
                log.write(json.dumps(dict(path=rel, bytes=size,
                                          removed_at=datetime.now(timezone.utc).isoformat())) + "\n")
    return result


def finish(run_dir, group, name):
    """Cleanup failures must not turn a committed trial into a retry."""
    try:
        return cleanup(run_dir, group, name, apply=True)
    except (OSError, ValueError, KeyError) as exc:
        warnings.warn(f"Trace cleanup incomplete for {name}: {exc}")
