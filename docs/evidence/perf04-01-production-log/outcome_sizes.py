"""PERF-04-01: persisted bytes of one PASS / FAIL / FAIL->Retry PASS / Retry-exhausted /
OUTCOME_UNKNOWN Site, baseline versus candidate, on the existing coordinator rig.

Usage: python outcome_sizes.py --root <checkout> --output <json>

Each scenario runs one single-Site Batch in a private directory through the
real Manager engine (MultiplexGateway host model, no hardware). Measured:

* serialized_bytes: the whole journal per write (baseline, as the PR #1658
  harness counts it), or the appended framed records (candidate);
* persistent_bytes: Manager files on disk at the end (registry excluded);
* trace: for the candidate, the Production History envelope of every attempt,
  which must carry outcome, reason, retry decision, Job ID and SAFE_OFF.
"""
import argparse
import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCENARIOS = {
    "PASS": ({}, 0),
    "FAIL": ({"job_final": "failed"}, 0),
    "FAIL_RETRY_PASS": ({"job_final": ["failed", "success"]}, 2),
    "RETRY_EXHAUSTED": ({"job_final": "failed"}, 2),
    "OUTCOME_UNKNOWN": ({"post_raises": True}, 0),
}


def measure(root: Path, name: str) -> dict:
    sys.path[:0] = [str(root / "software/python"), str(root)]
    from tests.test_programming_batch_coordinator import ALIAS, body, final, rig, start

    gateway_kw, retry_limit = SCENARIOS[name]
    with tempfile.TemporaryDirectory(prefix="perf0401-outcome-") as tmp:
        folder = Path(tmp)
        batches, workflow, _gateway = rig(folder, **gateway_kw)
        log = getattr(workflow, "production_log", None)
        serialized = {"bytes": 0, "writes": 0}
        for owner in (workflow, batches):
            write = owner._write_journal_locked
            path = getattr(owner, "_v2_path", None) or owner.journal_path

            def persist(*a, write=write, path=path, **kw):
                try:
                    return write(*a, **kw)
                finally:
                    serialized["writes"] += 1
                    if log is None and path and path.exists():
                        serialized["bytes"] += path.stat().st_size
            owner._write_journal_locked = persist
        before = dict(log.stats) if log is not None else {}
        batch = final(batches, start(batches, ALIAS, body(retry_limit=retry_limit)))
        result = {
            "batch_outcome": batch["outcome"], "reason": batch.get("reason"),
            "attempts": len(batch["attempts"]), "journal_write_calls": serialized["writes"],
            "persistent_bytes": sum(p.stat().st_size for p in folder.rglob("*")
                                    if p.is_file() and p.name != "registry.json"),
        }
        if log is not None:
            for key, value in log.stats.items():
                result["production_log_" + key] = value - before.get(key, 0)
            result["serialized_bytes"] = result["production_log_serialized_bytes"]
            # Every attempt, from the log's own Batch unit records.
            result["trace"] = [{
                key: attempt.get(key)
                for key in ("attempt", "outcome", "reason", "job_id", "run_id", "safe_off",
                            "retry")} for unit in log.entities("unit").values()
                for attempt in unit.get("attempts", [])]
            history = list(log.history(lambda _record: True))
            result["history_kinds"] = sorted(envelope.get("kind") for envelope in history)
            result["history_severities"] = [envelope.get("severity") for envelope in history]
        else:
            result["serialized_bytes"] = serialized["bytes"]
        return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--scenario", choices=sorted(SCENARIOS))
    args = parser.parse_args()
    root = Path(args.root).resolve()
    if args.scenario:
        print(json.dumps(measure(root, args.scenario)))
        return 0
    results = {}
    for name in SCENARIOS:  # one fresh process per scenario
        raw = subprocess.check_output([sys.executable, __file__, "--root", str(root),
                                       "--output", args.output, "--scenario", name], text=True)
        results[name] = json.loads(raw.strip().splitlines()[-1])
    out = {
        "source_sha": subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"],
                                              text=True).strip(),
        "source_dirty": subprocess.check_output(["git", "-C", str(root), "status", "--porcelain"],
                                                text=True),
        "harness_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scenarios": results,
    }
    Path(args.output).parent.mkdir(parents=True, exist_ok=True)
    Path(args.output).write_text(json.dumps(out, indent=1) + "\n")
    print(json.dumps({name: {k: v for k, v in r.items() if k != "trace"} for name, r in results.items()}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
