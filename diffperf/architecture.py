"""Freeze architecture inputs across all trials in an experiment."""
import hashlib
import json
import re
import subprocess
from collections import Counter
from functools import lru_cache
from pathlib import Path

# XSAI build inputs, including the generators for matrix and vector geometry.
# Read working tree files, including dirty edits and nested checkouts.
XSAI_FILES = (
    "src/main/scala/top/Configs.scala",
    "src/main/scala/xiangshan/Parameters.scala",
    "CUTE/src/main/scala/CUTEParameters.scala",
    "XSAICache/src/main/scala/coupledL2/L2Param.scala",
    "XSAICache/src/main/scala/openLLC/LLCParam.scala",
    "src/main/scala/xiangshan/backend/BackendParams.scala",
    "src/main/scala/xiangshan/backend/exu/ExeUnitParams.scala",
    "src/main/scala/xiangshan/backend/fu/FuConfig.scala",
    "src/main/scala/xiangshan/backend/regfile/PregParams.scala",
    "Makefile", "build.sc",
)
BINDINGS = ("architecture", "architecture_files", "rtl_config", "rtl_dir", "xsai_env_dir",
            "z1_rows", "nemu_rows", "z1_pldm_dir", "num_cores", "llc", "build_flags",
            "interface_width", "interface_width_bits", "bus_width", "beat_bytes",
            "peak_bandwidth", "peak_bw", "dram_bpc", "interfaces", "cache", "caches")


class ArchitectureError(ValueError):
    """A frozen input changed or the build cannot be verified."""


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


# Only counts and depths are tunable. Never discard whole subtrees such as
# "ports" (which can contain interface widths and peak rates), or generic
# numEntries (also used for physical registers) and numBanks assignments.
_COUNTS = re.compile(
    r"(?:(?:l[123]|llc|icache|dcache|cache)?(?:"
    r"(?:virtual)?(?:load|store|issue|replay|miss|request|response|writeback|dispatch|"
    r"fetch|prefetch|mls|vls|fill|accLoader0Fill|responseBridge)?queues?(?:rar|raw|replay|compentry)?|"
    r"(?:store|write|read|load|uncache|loaduncache|vlmerge|vsmerge|vsegment|vtype|inst|"
    r"reorder|merge|fill|request|response|prefetch)?buffers?|"
    r"rob|ftq|ibuf|sbuf|lsq|lq|sq|fifo|(?:num|n)?mshrs?|"
    r"trloadresponsefifo|(?:trloader[01]|accloader0)readfrommemoryfifo"
    r")(?:size|depth|entries|count|num|numentries)?|"
    r"(?:l[123]|llc|icache|dcache|cache)?(?:num|n)?(?:read|write|rw|load|store|"
    r"itlb|ipmp|wb|rd|wr|internal|input|output)?ports?(?:count|num|number)?|"
    r"(?:dcache|icache|n)(?:miss|probe|release)entries|nmaxprefetchentry|missentries|"
    r"storebufferthreshold|taskctrlissuewindowdepth|inflightentries|numread|numwrite)",
    re.I,
)


def _key(name):
    return name.replace("_", "").lower()


def _fixed(value, parent=""):
    """Keep field names, types, list lengths and all non-tunable values."""
    if isinstance(value, list):
        return [_fixed(item, parent) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for name, item in value.items():
        key = _key(name)
        # A breakdown of a frozen quantity remains frozen, including per-port values.
        if any(term in key for term in ("bandwidth", "peak", "width", "banks", "capacity", "bytespercycle")):
            result[name] = item
            continue
        count = (_COUNTS.fullmatch(key)
                 or (_COUNTS.fullmatch(parent) and key in ("depth", "size", "count", "entries", "numentries"))
                 or (parent == "ports" and key in ("read", "write", "rw", "input", "output"))
                 or (parent in ("queues", "buffers") and key in ("load", "store", "replay", "write", "read")))
        if count and type(item) is int and item >= 0:
            result[name] = 0  # nonnegative integer, distinct from null, bool and expressions
        else:
            result[name] = _fixed(item, key)
    return result


# Accept literal assignments only. Preserve identifiers, expressions, comments,
# delimiters, register sizes, widths, bandwidths and every other source byte.
_ASSIGN = re.compile(
    r"\b(?P<name>[A-Za-z_]\w*)(?:[ \t]*:[ \t]*Int)?[ \t]*=[ \t]*"
    r"(?P<value>[0-9]+)(?=[ \t]*(?:[,)]|//|$))", re.M)


def _file_digest(name, data):
    if name.endswith(".json"):
        return digest(_fixed(json.loads(data)))
    if name.endswith(".scala"):
        def replace(match):
            key = _key(match["name"])
            if _COUNTS.fullmatch(key):
                return match[0][:-len(match["value"])] + "#"
            return match[0]

        source = _ASSIGN.sub(replace, data.decode())
        source = re.sub(r"(\bnum(?:Read|Write)\s*=\s*)(?:None|Some\(\s*\d+\s*\))(?=\s*[,)]|$)",
                        r"\g<1>#", source, flags=re.M)
        source = re.sub(r"(\bAsyncQueueParams\(\s*depth\s*=\s*)\d+(?=\s*[,)])",
                        r"\g<1>#", source)
        source = re.sub(r"(\bmshrs(?:\s*:\s*ResourceConfig)?\s*=\s*ResourceConfig\()"
                        r"\s*\d+\s*,\s*\d+\s*,\s*\d+\s*,\s*\d+\s*\)", r"\g<1>#,#,#,#)", source)
        data = source.encode()
    return hashlib.sha256(data).hexdigest()


def _legacy_digest(run, root, name, expected):
    """A v1 lock only has raw hashes. Trust old bytes solely on a SHA-256 match."""
    extra = Path(run) / "accepted/history/extra" / root.name / name
    if extra.is_file():
        data = extra.read_bytes()
        if hashlib.sha256(data).hexdigest() == expected:
            return _file_digest(name, data)
    # Candidate may already have been committed when resuming the loop.
    git = ["git", "-C", str(root)]
    try:
        revisions = subprocess.check_output(git + ["log", "--format=%H", "--", name],
                                             stderr=subprocess.DEVNULL).splitlines()
        for rev in revisions:
            obj = subprocess.run(git + ["show", rev.decode() + ":" + name],
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if obj.returncode == 0 and hashlib.sha256(obj.stdout).hexdigest() == expected:
                return _file_digest(name, obj.stdout)
    except (OSError, subprocess.CalledProcessError):
        pass
    raise ArchitectureError(f"Cannot verify v1 baseline for {name}")


def _fixed_binding(config):
    if config is None:
        return None
    return {k: _fixed(v) if k in ("architecture", "interfaces", "cache", "caches") else v
            for k, v in config.items()}


def inputs(state):
    root = Path(state.get("hw_source_repo") or state["source_repo"]).resolve()
    values = {}
    files = set()
    for side in ("executor_config", "hw_executor_config"):
        if not state.get(side):
            continue
        cfg = json.loads(Path(state[side]).read_text())
        values[side] = {key: cfg[key] for key in BINDINGS if key in cfg}
        declared = cfg.get("architecture_files", [])
        if not isinstance(declared, list) or not all(isinstance(f, str) for f in declared):
            raise ArchitectureError("architecture_files must list files relative to the RTL repository")
        files.update(declared)
        if "rtl_dir" in cfg and Path(cfg["rtl_dir"]).resolve() != root:
            raise ArchitectureError("Executor RTL directory differs from the frozen source repo")
    xsai = (root / XSAI_FILES[0]).is_file() or any(
        "xsai_pldm_rtl" in (state.get(key) or "") for key in ("executor_spec", "hw_executor_spec"))
    if xsai:
        files.update(XSAI_FILES)
    hashes = {}
    fixed_files = {}
    for name in sorted(files):
        path = (root / name).resolve()
        if root not in path.parents or not path.is_file():
            raise ArchitectureError(f"Missing or external architecture input: {name}")
        data = path.read_bytes()
        hashes[name] = hashlib.sha256(data).hexdigest()
        fixed_files[name] = _file_digest(name, data)
    return dict(version=2, source=str(root), bindings=values, files=hashes,
                fixed_files=fixed_files, xsai=xsai)


def freeze(run_dir, state):
    """Use exclusive creation so restarting a loop cannot silently bless drift."""
    path = Path(run_dir) / "architecture.lock.json"
    current = inputs(state)
    saved = json.loads(path.read_text()) if path.exists() else None
    if current["xsai"]:
        current["generated"] = rtl_resources(Path(current["source"]) / "build/rtl",
                                             legacy=bool(saved and saved.get("version") == 1))
    if saved is None:
        with path.open("x") as out:
            json.dump(current, out, indent=2, sort_keys=True)
    else:
        # init requires the original baseline, even for tunable parameters.
        if saved.get("version") == 1:
            current.pop("fixed_files")
            current["version"] = 1
        if digest(current) != digest(saved):
            raise ArchitectureError("Baseline already locked with different inputs")
    state["architecture_sha256"] = digest(current)
    check(run_dir, state)


def check(run_dir, state, *, hardware=False):
    path = Path(run_dir) / "architecture.lock.json"
    if not path.is_file() or not state.get("architecture_sha256"):
        raise ArchitectureError("Architecture lock missing. Establish a verified baseline before optimization.")
    saved = json.loads(path.read_text())
    if digest(saved) != state["architecture_sha256"]:
        raise ArchitectureError("Architecture lock differs from loop initialization")
    if saved.get("version") not in (1, 2):
        raise ArchitectureError("Unknown architecture lock version")
    current = inputs(state)
    if current["xsai"] and not saved.get("generated"):
        raise ArchitectureError("Generated resource lock missing")
    changed = [k for k in ("source", "xsai") if current[k] != saved.get(k)]
    for side in set(current["bindings"]) | set(saved["bindings"]):
        before = _fixed_binding(saved["bindings"].get(side))
        after = _fixed_binding(current["bindings"].get(side))
        if digest(before) != digest(after):
            changed.append(side)
    for name in set(current["files"]) | set(saved["files"]):
        if name not in current["files"] or name not in saved["files"]:
            changed.append(name)
            continue
        if saved["version"] == 1:
            if current["files"][name] == saved["files"][name]:
                continue
            expected = _legacy_digest(run_dir, Path(current["source"]), name, saved["files"][name])
        else:
            expected = saved["fixed_files"][name]
        if current["fixed_files"][name] != expected:
            changed.append(name)
    if changed:
        raise ArchitectureError("Frozen architecture changed: " + ", ".join(sorted(changed)))
    if hardware and not saved["files"] and not any(
            b.get("architecture") for b in saved["bindings"].values()):
        raise ArchitectureError("Hardware optimization requires architecture or architecture_files in executor config")
    return state["architecture_sha256"]


# Match specific storage owners, never a substring such as "buffer" in a
# cache tag/data array. Unknown SRAMs keep their complete dimensions.
_QUEUE_MEMORY = re.compile(
    r"(?:loadqueue(?:raw|rar|replay)?|virtualloadqueue|storequeue|issuequeue|missqueue|"
    r"replayqueue|queue|fifo|mshr[s]?|rob|ftq|ibuffer|sbuffer|storebuffer|writebuffer|"
    r"buffer)(?:_\d+)*(?:_?(?:mem|ram|array|entries))?(?:_\d+)*(?:_ext)?", re.I)
_DATA_PORT = re.compile(
    rb"^\s*(input|output)\s+(?:(?:wire|logic)\s+)?\[(\d+):0\]\s+(\w*data)\b", re.I | re.M)


def _fixed_resources(resources):
    fixed = Counter()
    for name, count in resources.items():
        if name.startswith("sram "):
            # A different port mix can split or merge otherwise identical shapes.
            name = re.sub(r" ports [a-z]+(?:,[a-z]+)*(?= |$)", "", name)
            if name.startswith("sram queue "):
                name = re.sub(r" depth \d+ ", " depth * ", name)
        fixed[name] += count
    return fixed


def rtl_resources(directory, *, probe=False, legacy=False):
    """Walk split FIRTool SV from SimTop. Count instances, not module definitions."""

    root = Path(directory)
    memories = {}
    for row in (root / "SimTop.sv.conf").read_text().splitlines():
        if not row.strip():
            continue
        tag, name, shape = row.split(maxsplit=2)
        if tag != "name":
            raise ArchitectureError(f"Unknown SRAM declaration {row}")
        if probe and re.fullmatch(r"pldmTrace_responses_mem(?:_\d+)?_ext", name):
            continue
        memories[name] = shape
    units = {"XSTile", "XSCore", "CUTEV2Top", "MatrixTE", "FReducePE", "FReduceCore",
             "AccMatrixReg", "TrXorArray", "VFMA", "VFAlu", "VIAlu", "VFDivSqrt",
             "VFExp2", "VectorFloatFMA", "VectorFloatDivider", "ExeUnit", "LoadUnit",
             "StoreUnit", "OpenLLC", "CoupledL2", "Slice", "L2Cache"}
    modules = {p.stem for p in root.glob("*.sv")}
    instance = re.compile(rb"^  (\w+) +\w+ *\(", re.M)

    @lru_cache(None)
    def counts(name):
        if name in memories:
            role = "queue " if not legacy and _QUEUE_MEMORY.fullmatch(name) else ""
            return Counter({"sram " + role + memories[name]: 1})
        key = re.sub(r"_\d+$", "", name)
        result = Counter([key]) if key in units else Counter()
        body = (root / (name + ".sv")).read_bytes()
        if not legacy and key in ("SimTop", "XSTile", "CoupledL2", "OpenLLC", "CUTEV2Top"):
            for direction, bits, signal in _DATA_PORT.findall(body):
                # Repeated ports may change in number. Keep the data width of each family.
                family = re.sub(r"_\d+_", "_N_", signal.decode())
                result[f"interface {key} {direction.decode()} {family} bits {int(bits)+1}"] = 1
        for child in instance.findall(body):
            child = child.decode()
            if child in memories and not legacy and _QUEUE_MEMORY.fullmatch(name):
                result["sram queue " + memories[child]] += 1
            elif child in modules or child in memories:
                result.update(counts(child))
        return result

    resources = dict(counts("SimTop"))
    if not all(resources.get(k) for k in ("XSCore", "VFMA")) or not any(
            k.startswith("sram ") for k in resources):
        raise ArchitectureError("Incomplete XSAI RTL resource inventory")
    return resources


def check_rtl(run_dir, state, directory, *, probe=False):
    check(run_dir, state, hardware=True)
    saved = json.loads((Path(run_dir) / "architecture.lock.json").read_text())
    expected = saved.get("generated")
    if not expected:
        raise ArchitectureError("Missing generated resource baseline")
    actual = rtl_resources(directory, probe=probe, legacy=saved["version"] == 1)
    before, after = _fixed_resources(expected), _fixed_resources(actual)
    diff = {k: [before[k], after[k]] for k in sorted(set(before) | set(after))
            if before[k] != after[k]}
    if diff:
        raise ArchitectureError(f"Generated RTL resources changed: {diff}")
    return actual
