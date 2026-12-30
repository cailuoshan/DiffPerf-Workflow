"""Run-local destinations and integrity checks shared by the CLI and executors."""
import hashlib
import json
import os
from pathlib import Path
import re


def component(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]*", value):
        raise ValueError(f"Invalid run, iteration or artifact name: {value!r}")
    return value


def local(root, *parts):
    """Validate even non-existent paths, including links back into the run."""
    base = Path(root).absolute()
    dest = base.joinpath(*parts)
    if '..' in dest.parts or not dest.is_relative_to(base) or base.resolve() != base:
        raise ValueError(f"Output outside physical root {base}: {dest}")
    current = base
    for name in dest.relative_to(base).parts:
        current /= name
        if current.is_symlink():
            raise ValueError(f"Linked output path: {current}")
    return dest


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=2)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def iteration(run, name=None):
    meta = read(local(run, "case_meta.json"))
    name = component(name or meta["current_iter"])
    if name not in {i["iter_id"] for i in meta["iterations"]}:
        raise ValueError(f"Unregistered iteration: {name}")
    return local(run, "iterations", name)


def scratch(run, name):
    if name == "source":
        raise ValueError("Reserved workspace name")
    return local(run, "tmp", component(name))


def workspace(run):
    path = scratch(run, iteration(run).name)
    path.mkdir(parents=True, exist_ok=True)
    return path


def tree_files(root):
    def fail(exc):
        raise exc

    for folder, dirs, files in os.walk(root, onerror=fail):
        for name in dirs + files:
            p = Path(folder, name)
            if p.is_symlink() or p.is_mount():
                raise ValueError(f"Unexpected link or mount: {p}")
        for name in files:
            p = Path(folder, name)
            if not p.is_file():
                raise ValueError(f"Unexpected file type: {p}")
            yield p


def temporary_output(path, run=None):
    """Also guard standalone tools that take a path instead of a run id."""
    path = Path(path).absolute()
    standalone = run is None
    if standalone:
        runs = Path(__file__).resolve().parents[1] / "runs"
        rel = path.relative_to(runs)
        run = local(runs, component(rel.parts[0]))
    root = local(run, "tmp")
    dest = local(root, path)
    rel = dest.relative_to(root)
    if not rel.parts or rel.parts[0] == "source":
        raise ValueError("Use a per-iteration or trial workspace")
    name = component(rel.parts[0])
    if name.startswith("trial_"):
        if standalone or not local(root, name).is_dir():
            raise ValueError("Only the loop can allocate a trial workspace")
    elif iteration(run).name != name:
        raise ValueError("Write only to the current iteration")
    if dest.is_dir():
        # Standalone utilities append fixed filenames below the supplied path.
        # Reject existing linked descendants before invoking external tools.
        for _ in tree_files(dest):
            pass
    return dest


def check_layout(run, *, final=False):
    """Fail on unowned directories, escaped scratch products or unfinished work."""
    root = local(run)
    errors = []
    if not root.is_dir():
        raise ValueError(f"No run: {root}")
    for p in root.iterdir():
        if p.is_symlink() or (p.is_dir() and p.name not in {"tmp", "iterations", "accepted"}):
            errors.append(p.name)
        elif p.is_file() and p.suffix not in {".json", ".jsonl", ".log", ".tsv", ".csv", ".md", ".txt"}:
            errors.append(p.name)
    tmp = local(root, "tmp")
    pending = sorted(p.name for p in tmp.iterdir()) if tmp.exists() else []
    if pending:
        meta = local(root, "case_meta.json")
        owners = {i["iter_id"] for i in read(meta)["iterations"]} if meta.exists() else set()
        for name in pending:
            if not local(tmp, component(name)).is_dir() or (
                    name not in owners and name != "source" and not name.startswith("trial_")):
                errors.append("tmp/" + name)
    if final:
        verify_accepted(root)
        errors.extend("tmp/" + name for name in pending)
    for group in ("iterations", "accepted"):
        if not local(root, group).exists():
            continue
        for f in tree_files(local(root, group)):
            if final and f.name == "archive.json" and (
                    f.parent.name == "evidence" or f.parent.name.startswith("trial_")):
                receipt = read(f)
                for rel, expected in receipt["evidence"].items():
                    if digest(local(f.parent, rel)) != expected:
                        raise ValueError(f"Damaged evidence in {f.parent}: {rel}")
            if transient(f):
                errors.append(str(f.relative_to(root)))
    if errors:
        raise ValueError("Run contains misplaced or unfinished artifacts: " + ", ".join(errors[:20]))
    return dict(run=root.name, pending=pending, clean=not pending)


def transient(path):
    return (path.name in {"trace.bin", "trace.db", "linked.jsonl", "uops.jsonl", ".keep-trace", "CMakeCache.txt"}
            or path.suffix in {".o", ".elf", ".fir", ".pyc", ".dat", ".a", ".so"}
            or any(p in {"verilator-compile", "ccache", "__pycache__", ".git", "CMakeFiles"} for p in path.parts))


def managed_source(run, repo):
    root = local(run, "tmp", "source")
    path = local(root, Path(repo).absolute())
    if path.parent != root or not local(root, "." + component(path.name) + ".json").is_file():
        raise ValueError("Use diffperf workspace --checkout or --restore before editing a source repository")
    return path


def verify_accepted(root):
    accepted = local(root, "accepted")
    manifest = local(accepted, "SHA256SUMS")
    if manifest.is_file():
        for line in manifest.read_text().splitlines():
            expected, name = line.split("  ", 1)
            if digest(local(accepted, name)) != expected:
                raise ValueError(f"Invalid accepted artifact: {name}")
    registry = local(accepted, "sources.json")
    if registry.is_file():
        for spec in read(registry).values():
            if digest(local(accepted, spec["bundle"])) != spec["sha256"]:
                raise ValueError("Invalid source bundle")
    latest = local(accepted, "latest.json")
    if latest.is_file():
        record = read(latest)
        if record.get("image_sha256") and digest(local(accepted, "firmware.bin")) != record["image_sha256"]:
            raise ValueError("Invalid accepted firmware")
