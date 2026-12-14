"""PERF-04-01: 64 MiB rotation and restart recovery of the production log.

Usage: python rotation_recovery.py --root <checkout> --output <json> [--mib 200]

Writes a B05-shaped working set through the real ProductionLog (64 Run
entities and 2 Batches of 64 units kept live, as B05 retention keeps them;
each Cycle patches a Run's outcome/receipt and appends one Cycle History
record) until about ``--mib`` MiB have been appended at the default 64 MiB
file limit. Then:

* every file is at most max(64 MiB, 2 x checkpoint), and every line parses
  (no record is split);
* each file starts with a complete checkpoint, and HEAD names the newest;
* a fresh ProductionLog (the restart path) recovers exactly the last
  written state, and the time is recorded;
* Cycle History of a retained Batch is readable across files.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--mib", type=int, default=200)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    sys.path[:0] = [str(root / "software/python")]
    from plasma_manager import production_log as pl

    receipt = {"job_id": "job-20261207-000000-00000000", "safe_off": True,
               "readback_sha256": "a" * 64, "flash_result": "PASS",
               "stage_events": [{"stage": s, "state": "completed"} for s in ("erase", "program", "verify")],
               "padding": "x" * 1500}
    with tempfile.TemporaryDirectory(prefix="perf0401-rotation-") as tmp:
        directory = Path(tmp) / "production-log"
        log = pl.ProductionLog(directory)
        runs = {f"{i:032x}": {"run_id": f"{i:032x}", "outcome": "PASS", "receipt": receipt,
                              "plan": {"execution_owner_id": "b" * 32}} for i in range(64)}
        batches = {}
        for b in range(2):
            batch_id = f"{b + 1:x}" * 32
            batches[batch_id] = {"batch_id": batch_id, "state": "running", "outcome": None,
                                 "units": [{"ppu_alias": f"ppu{u // 8}", "site_id": u % 8 + 1,
                                            "cycle": {"index": 0}} for u in range(64)]}

        def entities():
            heads, units = {}, {}
            for batch_id, batch in batches.items():
                head, parts = pl.split_batch(batch)
                heads[batch_id] = head
                units.update(parts)
            return {"run": runs, "batch": heads, "unit": units}

        def sync(**kwargs):
            # Every entity is retained and named as changed (worst case).
            current = entities()
            return log.sync(current, members={kind: list(values) for kind, values
                                              in current.items()}, **kwargs)

        sync()
        target = args.mib * 1024 * 1024
        cycle = 0
        began = time.monotonic()
        while log.stats["bytes_written"] < target:
            cycle += 1
            run_id = f"{cycle % 64:032x}"
            runs[run_id] = {**runs[run_id], "receipt": {**receipt, "job_id": f"job-{cycle:012d}"}}
            batch_id = list(batches)[cycle % 2]
            unit = batches[batch_id]["units"][cycle % 64]
            unit["cycle"] = {"index": cycle}
            sync(ledger=[(batch_id, {
                "type": "cycle", "batch_id": batch_id, "cycle_id": f"c{cycle}",
                "cycle_index": cycle, "ppu_alias": unit["ppu_alias"], "site_id": unit["site_id"],
                "outcome": "FAIL" if cycle % 50 == 0 else "PASS", "attempts": [{"attempt": 1}]})])
        write_s = time.monotonic() - began
        expected = {kind: log.entities(kind) for kind in ("run", "batch", "unit")}
        stats = dict(log.stats)
        log.close()

        files = sorted(directory.glob("*.jsonl"), key=lambda p: pl.file_order(p.name))
        limit = pl.DEFAULT_MAX_FILE_BYTES
        report = []
        for path in files:
            lines = path.read_bytes().split(b"\n")
            assert lines[-1] == b"", f"{path.name} ends inside a record"
            parsed = [json.loads(line) for line in lines[:-1]]  # raises on a split record
            first = parsed[0]
            assert first["kind"] == "checkpoint", path.name
            checkpoint = sum(len(line) + 1 for line in lines[:first.get("group", [0, 1])[1]])
            report.append({"file": path.name, "bytes": path.stat().st_size,
                           "records": len(parsed), "checkpoint_bytes": checkpoint,
                           "within_limit": path.stat().st_size <= max(limit, 2 * checkpoint)})
        head = json.loads((directory / pl.HEAD_NAME).read_text())

        began = time.monotonic()
        restarted = pl.ProductionLog(directory)
        recovery_s = time.monotonic() - began
        recovered = {kind: restarted.entities(kind) for kind in ("run", "batch", "unit")}
        batch_id = list(batches)[0]
        cycles = restarted.ledger_records(batch_id)
        restarted.close()

    result = {
        "source_sha": subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                              text=True).strip(),
        "source_dirty": subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"],
                                                text=True),
        "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "max_file_bytes": limit, "cycles": cycle, "commits": cycle + 1,
        "write_s": write_s, "stats": stats, "files": report,
        "all_files_within_limit": all(item["within_limit"] for item in report),
        "rotations_by_size": len(report) - 1,
        "head_names_newest": head["checkpoint_file"] == report[-1]["file"],
        "restart_recovery_s": recovery_s,
        "recovered_state_equal": recovered == expected,
        "cycle_history_across_files": len(cycles),
        "cycle_history_expected": cycle // 2,   # Batch 0 receives the even Cycles
    }
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(result, indent=1) + "\n")
    print(json.dumps({k: v for k, v in result.items() if k != "files"}, indent=1))
    ok = (result["all_files_within_limit"] and result["head_names_newest"]
          and result["recovered_state_equal"] and result["rotations_by_size"] >= 2
          and result["cycle_history_across_files"] == result["cycle_history_expected"])
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
