"""Summarize a short, contiguous VecExecTrace SQLite window for an HW probe."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
import sqlite3


def retired(db):
    """Expand compressed ROB commits in fetch order, skipping partial boundary blocks."""
    fetch = {t << 8 | rank: pc for t, rank, pc in
             db.execute("SELECT stamp,rank,address FROM PldmFetch ORDER BY stamp,rank")}
    order = list(fetch)
    index = {sn: i for i, sn in enumerate(order)}
    last = 0
    for sn, n, t in db.execute("SELECT snfirst,instcount,stamp FROM PldmCommit ORDER BY stamp,snfirst"):
        if order and sn < order[0]:
            continue
        start = index.get(sn)
        if start is None or n < 1 or start+n > len(order) or sn <= last:
            raise ValueError("Incomplete or out-of-order commit block; use one contiguous capture")
        for tag in order[start:start+n]:
            if tag >> 8 > t:
                raise ValueError("Commit precedes fetch")
            yield tag, (fetch[tag], t)
            last = tag


def analyze(db, emit=None, top=12):
    """Keep individual attempts. Only unambiguous, completed paths contribute latency."""
    commits = dict(retired(db))
    if not commits:
        raise ValueError("No complete commit blocks")
    events = defaultdict(list)
    counts = Counter()
    for table in ("VecDispatch", "VecReady", "VecPipe"):
        cursor = db.execute(f"SELECT * FROM {table} ORDER BY stamp,id")
        cols = [c[0].lower() for c in cursor.description]
        src = [k for k in cols if k.startswith("src_")]
        for values in cursor:
            e = dict(zip(cols, values))
            sn = e["sn"]
            if sn not in commits:
                counts["outside_or_squashed_events"] += 1
                continue
            key = sn, e["uop"], e["robtag"], e["pdest"]
            tags = [e[k] for k in sorted(src)]
            events[key].append((e["stamp"], e["site"], e["info"], tags))

    by_pc = defaultdict(Counter)
    rows = list(completed(events, commits, counts))
    events.clear()
    link_wakeups(rows)
    for row in rows:
        stats = by_pc[row["pc"]]
        stats["uops"] += 1
        stats["execute_blocked"] += row["execute_blocked"]
        stats["result_blocked"] += row["result_blocked"]
        stats["linked_operands"] += len(row["producers"])
        stats["queue_cycles"] += row["issue"] - row["enqueue"]
        stats["execute_cycles"] += row["result"] - row["execute"]
        stats["result_to_wb"] += row["wb"] - row["result"]
        stats["issue_rejected"] += sum(not (f & 1) for _, f in row["attempts"])
        stats["read_conflicts"] += sum(bool(f & 2) for _, f in row["attempts"])
        stats["wb_matches"] += sum(bool(wb) for _, _, wb, _ in row["changes"])
        stats["iq_matches"] += sum(bool(iq) for _, _, _, iq in row["changes"])
        if emit:
            emit(row)
    return dict(level="L1", probe="VecExecTrace", coverage=dict(counts),
                note="Overlapping uop cycles are screening metrics. Verify propagation to the target endpoint.",
                service_hotspots=sorted(by_pc.items(), key=lambda p: -p[1]["execute_cycles"])[:top],
                hotspots=sorted(by_pc.items(), key=lambda p: -p[1]["queue_cycles"])[:top])


def link_wakeups(rows):
    """Conservative VF links for same-cycle result and WB wakeup on XSAI."""
    writers = {}
    for u in rows:
        if u["writes"] in (4, 8):
            key = u["result"], u["writes"], u["dest"]
            writers[key] = u if key not in writers else None
    for u in rows:
        u["producers"] = []
        if u["memory"]:
            continue
        before = u["ready"]
        for t, after, wb, iq in u["changes"]:
            if before & ~after:  # a cancelled wakeup cannot justify a later issue
                u["producers"] = [p for p in u["producers"] if after & (1 << p["src"])]
            rising = after & ~before & wb & ~iq
            before = after
            if not u["enqueue"] <= t < u["issue"]:
                continue
            for i, (kind, tag) in enumerate(u["sources"][:4]):  # slot 4 is VL
                p = writers.get((t, kind, tag))
                if rising & (1 << i) and p and (p["sn"], p["uop"]) < (u["sn"], u["uop"]):
                    u["producers"].append(dict(src=i, stamp=t, sn=p["sn"], uop=p["uop"],
                                               rob=p["rob"], dest=tag))


def completed(events, commits, counts):
    """Reconstruct paths for one batch of retired instructions."""
    for key, trace in events.items():
        sn, uop, rob, dest = key
        pc, commit = commits[sn]
        stages = defaultdict(list)
        for t, site, info, tags in sorted(trace):
            stages[site].append((t, info, tags))
        counts["keys"] += 1
        dispatch = stages["Enqueue"]
        issue = [t for t, flags, _ in stages["Issue"] if flags & 1 and not flags & 48]
        execute = [t for t, flags, _ in stages["Execute"] if flags & 1]
        result = [t for t, flags, _ in stages["Result"] if flags & 1]
        wb = stages["Writeback"]
        if any(len(group) != 1 for group in (dispatch, issue, execute, result, wb)):
            counts["ambiguous_or_incomplete"] += 1
            continue
        start, info, sources = dispatch[0]
        times = [start, issue[0], execute[0], result[0], wb[0][0], commit]
        if times != sorted(times) or start < sn >> 8:
            counts["order_mismatch"] += 1
            continue
        counts["complete"] += 1
        changes = [(t, f & 255, f >> 8 & 255, f >> 16) for t, f, _ in stages["Change"]]
        yield dict(sn=sn, pc=hex(pc), uop=uop, rob=rob, dest=dest, writes=info >> 16 & 31,
                   memory=bool(info >> 21), fu=info >> 8 & 255, ready=info & 255,
                   sources=[(s >> 10, s & 1023) for s in sources], changes=changes,
                   execute_blocked=sum(not (f & 1) for _, f, _ in stages["Execute"]),
                   result_blocked=sum(not (f & 1) for _, f, _ in stages["Result"]),
                   attempts=[(t, f) for t, f, _ in stages["Issue"]],
                   enqueue=start, issue=issue[0], execute=execute[0], result=result[0],
                   wb=wb[0][0], commit=commit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--events", type=Path, help="Write matched per-uop JSONL")
    args = parser.parse_args()
    with sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True) as db:
        if args.events:
            from diffperf.storage import temporary_output
            with temporary_output(args.events).open("x") as out:
                summary = analyze(db, lambda row: print(json.dumps(row), file=out))
        else:
            summary = analyze(db)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
