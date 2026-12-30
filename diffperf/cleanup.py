"""Archive evidence and retire only verified run-local temporary directories."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil

from diffperf.storage import (component, digest, iteration, local, read, scratch,
                              transient, tree_files, write)


def _inventory(folder):
    files = {}
    if not folder.is_dir():
        raise ValueError(f"Expected a directory: {folder}")
    for f in tree_files(folder):
        if f.name in {".keep-trace", ".keep", ".git"}:
            raise ValueError(f"Workspace still in use: {f}")
        stat = f.stat()
        files[str(f.relative_to(folder))] = [stat.st_size, stat.st_mtime_ns]
    return files


def _fingerprint(inventory):
    """Keep a compact change detector instead of retaining every build filename."""
    encoded = json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
    return dict(count=len(inventory), bytes=sum(row[0] for row in inventory.values()),
                sha256=hashlib.sha256(encoded).hexdigest())


def _archive(folder, dest, selected, decision, hold=None):
    """Seal a completed workspace. Never overwrite previously archived evidence."""
    inventory = _inventory(folder)
    if not decision.strip() or not selected:
        raise ValueError("Record a decision and retain evidence before cleanup")
    if "archive.json" in selected or "decision.json" in selected:
        raise ValueError("Reserved evidence name")
    hashes = {}
    for rel in sorted(set(selected)):
        src = local(folder, rel)
        if rel not in inventory or transient(Path(rel)) or Path(rel).suffix == ".bin":
            raise ValueError(f"Not a permanent evidence file: {rel}")
        out = local(dest, rel)
        out.parent.mkdir(parents=True, exist_ok=True)
        if not out.exists():
            with src.open("rb") as inp, out.open("xb") as result:
                shutil.copyfileobj(inp, result)
        hashes[rel] = digest(src)
        if hashes[rel] != digest(out):
            raise ValueError(f"Evidence copy mismatch: {out}")
    raw = {p: digest(folder / p) for p in inventory if Path(p).name in {"trace.bin", "trace.db"}}
    if raw and not any("sample" in p.lower() and inventory[p][0] for p in hashes):
        raise ValueError("Retain representative samples for raw captures")
    receipt = dict(owner=folder.name, decision=decision, evidence=hashes, raw_sha256=raw,
                   inventory=_fingerprint(inventory), hold=hold)
    marker = local(dest, "archive.json")
    if not marker.exists():
        write(marker, receipt)
    elif read(marker) != receipt:
        raise ValueError("Archive already sealed with different contents")


def archive_iteration(run, selected, decision, through=None, reason=None):
    owner = iteration(run)
    folder = scratch(run, owner.name)
    dest = local(owner, "evidence")
    hold = None
    if through is not None or reason is not None:
        current = len(read(local(run, "case_meta.json"))["iterations"])
        if not reason or not reason.strip() or not isinstance(through, int) or through <= current:
            raise ValueError("A retention needs a reason and a future last reader iteration")
        hold = dict(through=through, reason=reason)
    _archive(folder, dest, selected, decision, hold)
    return str(dest)


def validate_outputs(folder, result):
    for key in ("log_path", "actual_json"):
        if result.get(key):
            path = local(folder, Path(result[key]).absolute())
            if not path.exists() or (key == "actual_json" and not path.is_file()):
                raise ValueError(f"Missing executor output: {path}")


def archive_trial(run, record):
    """Promote logs, patch and measurements before disposing of build products."""
    name = component(record["trial_id"])
    folder = scratch(run, name)
    owner = iteration(run, record.get("iter_id"))
    dest = local(owner, name)
    selected = {"candidate.patch"}
    for part in ("verify", "measure"):
        result = record.get(part, {})
        validate_outputs(folder, result)
        for key in ("log_path", "actual_json"):
            if result.get(key):
                path = Path(result[key]).absolute()
                rel = path.relative_to(folder)
                if path.is_file():
                    selected.add(str(rel))
                result[key] = str(dest / rel)
    for f in tree_files(folder):
        rel = f.relative_to(folder)
        if len(rel.parts) > 1 and rel.parts[0] not in {"rtl", "firmware"}:
            continue
        if len(rel.parts) > 2 or transient(rel):
            continue
        if (f.name.endswith((".log", ".log.before", ".log.after", ".patch"))
                or f.name in {"manifest.json", "measurement.json", "resources.json", "rtl.json"}):
            selected.add(str(rel))
    image = local(folder, "firmware", "llama-bench-am.bin")
    if image.is_file():
        record["image_sha256"] = digest(image)
    record["evidence_dir"] = str(dest.relative_to(Path(run).absolute()))
    _archive(folder, dest, selected, record["status"])
    write(local(dest, "decision.json"), record)
    if record["status"] == "ACCEPTED":
        accepted = local(run, "accepted")
        accepted.mkdir(exist_ok=True)
        if image.is_file():
            binary = local(accepted, "firmware.bin")
            # The archived inventory still has to match at cleanup.
            staged = local(run, "tmp", name + ".image")
            with image.open("rb") as src, staged.open("xb") as out:
                shutil.copyfileobj(src, out)
            if digest(staged) != record["image_sha256"]:
                raise ValueError("Firmware copy mismatch")
            staged.replace(binary)
        latest = local(run, "tmp", name + ".json")
        write(latest, record)
        latest.replace(local(accepted, "latest.json"))


def cleanup(run_dir, group="iterations", name=None, *, apply=False, closing=None):
    """No permanent directory is ever a deletion target."""
    root = local(run_dir)
    if group == "iterations":
        owner = iteration(root, name)
        name = owner.name
        dest = local(owner, "evidence")
    elif group == "trials":
        name = component(name)
        state = read(local(root, "loop_state.json"))
        matches = [t for t in state["trials"] if t["trial_id"] == name]
        if len(matches) != 1 or not matches[0].get("evidence_dir"):
            raise ValueError("No archived decision for this trial")
        dest = local(root, matches[0]["evidence_dir"])
        if dest.name != name or dest.parent != iteration(root, dest.parent.name):
            raise ValueError("Wrong trial evidence location")
    else:
        raise ValueError("Invalid cleanup scope")
    folder = scratch(root, name)
    result = dict(scope="tmp/" + name, files={}, bytes=0, applied=False)
    if not folder.exists():
        return result
    inventory = _inventory(folder)
    if group == "iterations":
        ledger = local(root, "ledger.json")
        if ledger.exists() and any(p.get("owner") == name and p.get("status") != "FULFILLED"
                                   for p in read(ledger).get("probes", [])):
            raise ValueError("Unfinished probe for " + name)
        if inventory and not local(owner, "iter_report.md").is_file():
            raise ValueError("Missing iteration report")
    if inventory or group == "trials":
        marker = local(dest, "archive.json")
        if not marker.is_file():
            raise ValueError(f"Unarchived workspace {name}. Supply --decision and --evidence first.")
        receipt = read(marker)
        if (receipt["owner"] != name or not receipt["decision"] or not receipt["evidence"]
                or receipt["inventory"] != _fingerprint(inventory)):
            raise ValueError("Unarchived changes in " + name)
        hold = receipt.get("hold")
        if group == "iterations" and hold:
            current = closing or len(read(local(root, "case_meta.json"))["iterations"])
            if current < hold["through"]:
                return dict(result, retained=hold)
        if group == "trials":
            decision = read(local(dest, "decision.json"))
            if decision != matches[0] or decision["status"] != receipt["decision"]:
                raise ValueError("Inconsistent trial decision")
        for rel, sha in receipt["raw_sha256"].items():
            if digest(local(folder, rel)) != sha:
                raise ValueError(f"Raw capture changed after archive: {rel}")
        for rel, sha in receipt["evidence"].items():
            if digest(local(folder, rel)) != sha or digest(local(dest, rel)) != sha:
                raise ValueError("Damaged evidence " + rel)
    result.update(files={p: info[0] for p, info in inventory.items()},
                  bytes=sum(info[0] for info in inventory.values()))
    if apply:
        if not shutil.rmtree.avoids_symlink_attacks:
            raise RuntimeError("Safe cleanup requires fd-based rmtree")
        log = local(root, "cleanup.jsonl")
        with log.open("a", encoding="utf-8") as out:
            shutil.rmtree(folder)
            if folder.exists() or folder.is_symlink():
                raise RuntimeError(f"Residual workspace: {folder}")
            result["applied"] = True
            out.write(json.dumps(dict(scope=result["scope"], bytes=result["bytes"],
                                      count=len(inventory), at=datetime.now(timezone.utc).isoformat())) + "\n")
    return result


def finish(run_dir, group, name):
    return cleanup(run_dir, group, name, apply=True)


def close_run(run):
    from diffperf.sources import release
    from diffperf.storage import check_layout

    root = local(run)
    pending = set(check_layout(root)["pending"])
    meta = read(local(root, "case_meta.json"))
    names = {component(item["iter_id"]) for item in meta["iterations"]}
    state = local(root, "loop_state.json")
    trials = {component(t["trial_id"]) for t in read(state)["trials"]} if state.exists() else set()
    unknown = pending - names - trials - {"source"}
    if unknown:
        raise ValueError(f"Unregistered workspaces: {sorted(unknown)}")
    jobs = [("iterations" if n in names else "trials", n) for n in pending - {"source"}]
    for group, name in jobs:
        if cleanup(root, group, name).get("retained"):
            raise ValueError(f"Still needed by a later iteration: {name}")
    for group, name in jobs:
        finish(root, group, name)
    release(root)
    tmp = local(root, "tmp")
    if tmp.exists():
        tmp.rmdir()
    return check_layout(root, final=True)

def close_iterations(run, number, *, apply):
    """Check before advancing, then close the same scopes once reports are durable."""
    root = local(run)
    tmp = local(root, "tmp")
    if tmp.is_dir():
        meta = read(local(root, "case_meta.json"))
        for item in meta["iterations"][:number]:
            name = item["iter_id"]
            if local(tmp, component(name)).exists():
                cleanup(root, name=name, apply=apply, closing=number)
