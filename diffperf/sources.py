"""Temporary Git worktrees and offline restoration of archived commits."""
from pathlib import Path
import shutil
import subprocess
import tempfile

from diffperf import architecture
from diffperf.storage import component, digest, local, read, verify_accepted, write


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *map(str, args)], text=True).strip()


def checkout(run, name, repo, revision):
    """Only an existing local repository can supply a working tree."""
    root = local(run, "tmp", "source")
    dest = local(root, component(name))
    if dest.exists():
        raise FileExistsError(dest)
    root.mkdir(parents=True, exist_ok=True)
    head = git(repo, "rev-parse", "--verify", "--end-of-options", revision + "^{commit}")
    git(repo, "worktree", "add", "--detach", dest, head)
    write(local(root, "." + name + ".json"), dict(origin=str(Path(repo).resolve()), head=head))
    return str(dest)


def _clone(bundle, dest, head):
    # A bundle produced from a detached worktree may only advertise HEAD.
    git(dest.parent, "clone", "--quiet", "--no-checkout", bundle, dest)
    git(dest, "checkout", "--quiet", "--detach", head)
    if git(dest, "rev-parse", "HEAD") != head:
        raise ValueError("Bundle does not restore expected HEAD")
    git(dest, "fsck", "--full", "--no-dangling")


def restore(run):
    accepted = local(run, "accepted")
    verify_accepted(run)
    source = local(run, "tmp", "source")
    state = read(local(run, "loop_state.json"))
    registry = local(accepted, "sources.json")
    if registry.exists():
        specs = read(registry)
    else:
        # Historical isolated Git repositories have no object store in xsai-env.
        heads = read(local(accepted, "comparison.json"))["source"]
        specs = {component(k): dict(head=v, bundle=f"history/{k}.bundle") for k, v in heads.items()}
    if not specs or source.exists():
        raise ValueError("Restore requires archived repositories and an empty source location")
    source.mkdir(parents=True)
    for name, spec in specs.items():
        dest = local(source, component(name))
        bundle = local(accepted, spec["bundle"])
        if spec.get("sha256") and digest(bundle) != spec["sha256"]:
            raise ValueError(f"Damaged bundle: {name}")
        _clone(bundle, dest, spec["head"])
        extra = local(accepted, "history", "extra", name)
        if extra.exists():
            from diffperf.storage import tree_files
            for src in tree_files(extra):
                out = local(dest, src.relative_to(extra))
                out.parent.mkdir(parents=True, exist_ok=True)
                with src.open("rb") as inp, out.open("xb") as target:
                    shutil.copyfileobj(inp, target)
                shutil.copymode(src, out)
        write(local(source, "." + name + ".json"), dict(head=spec["head"], bundle=spec["bundle"]))
    architecture.check(run, state)
    return str(source)


def release(run):
    """Retire only registered clean repositories after verifying their recovery."""
    root = local(run, "tmp", "source")
    if not root.exists():
        return
    if not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError("Safe cleanup requires fd-based rmtree")
    verify_accepted(run)
    state = local(run, "loop_state.json")
    if state.exists():
        architecture.check(run, read(state))
    accepted = local(run, "accepted")
    registry = local(accepted, "sources.json")
    specs = {}
    jobs = {}
    for marker in root.glob(".*.json"):
        name = component(marker.name[1:-5])
        src = local(root, name)
        meta = read(local(root, marker.name))
        if git(src, "rev-parse", "--show-toplevel") != str(src) or git(src, "status", "--porcelain"):
            raise ValueError(f"Uncommitted or unregistered source: {src}")
        for f in git(src, "ls-files", "-o", "-i", "--exclude-standard", "--", ".", ":(exclude)build", ":(exclude)out").splitlines():
            archived = local(accepted, "history", "extra", name, f)
            original = local(src, f)
            if not archived.is_file() or not original.is_file() or digest(archived) != digest(original):
                raise ValueError(f"Unarchived ignored source input: {original}")
        head = git(src, "rev-parse", "HEAD")
        if "bundle" in meta and head == meta["head"]:
            bundle = local(accepted, meta["bundle"])
        else:
            bundle = local(accepted, "sources", name + ".bundle")
            bundle.parent.mkdir(exist_ok=True, parents=True)
            staged = local(root, "." + name + ".bundle")
            git(src, "bundle", "create", staged, "HEAD")
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                _clone(staged, Path(tmp) / name, head)
            staged.replace(bundle)
        if git(src, "bundle", "list-heads", bundle, "HEAD").split()[0] != head:
            raise ValueError("Unexpected archived HEAD")
        git(src, "bundle", "verify", bundle)
        specs[name] = dict(head=head, bundle=str(bundle.relative_to(accepted)), sha256=digest(bundle))
        jobs[name] = (src, marker, meta)
    if not jobs or set(root.iterdir()) != {p for src, marker, _ in jobs.values() for p in (src, marker)}:
        raise ValueError("Unregistered source directory or leftover files")
    if registry.exists() or any("bundle" not in meta or meta["head"] != specs[k]["head"]
                                for k, (_, _, meta) in jobs.items()):
        staged = local(root, ".registry")
        write(staged, specs)
        staged.replace(registry)
    for src, marker, meta in jobs.values():
        if "origin" in meta:
            git(meta["origin"], "worktree", "remove", src)
        elif (src / ".git").is_dir() and not (src / ".git").is_symlink():
            shutil.rmtree(src)
        else:
            raise ValueError(f"Unmanaged Git directory: {src}")
        marker.unlink()
    root.rmdir()
