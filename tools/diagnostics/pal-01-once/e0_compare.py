"""PAL-01 E0 overhead comparison across linux_e0.py runs (thresholds: T02 section 7.1)."""
import collections
import glob
import json
import statistics
import sys
from pathlib import Path

matrix = Path(sys.argv[1])
runs = sorted(p for p in matrix.iterdir() if p.is_dir() and (p / "rounds.json").exists())


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else None


def m0(run):
    out = []
    for line in open(run / "logs/manager.err", encoding="utf-8", errors="replace"):
        if "PLASMA_M0 " in line:
            try:
                out.append(json.loads(line.split("PLASMA_M0 ", 1)[1]))
            except ValueError:
                pass
    return out


per_mode = collections.defaultdict(lambda: collections.defaultdict(list))
runs_out = []
for run in runs:
    meta = json.loads((run / "meta.json").read_text())
    rounds = json.loads((run / "rounds.json").read_text())
    mode = meta["mode"]
    recs = [r for r in m0(run) if r.get("event") == "manager_readiness_http"]
    tck = rounds[0]["clk_tck"] if rounds else 100
    for r in rounds:
        lo, hi = r["mono_begin_ns"], r["mono_end_ns"]
        d = [x["duration_ms"] for x in recs if lo <= x["monotonic_ns"] <= hi]
        per_mode[mode][r["kind"] + "_ready_ms"] += d
        per_mode[mode][r["kind"] + "_elapsed_s"].append(r["elapsed_s"])
        if r["kind"] == "full":
            per_mode[mode]["full_runtime_cpu_s"].append((r["cpu_ticks"].get("runtime") or 0) / tck)
            per_mode[mode]["full_gateway_cpu_s"].append((r["cpu_ticks"].get("gateway") or 0) / tck)
            per_mode[mode]["full_manager_cpu_s"].append((r["cpu_ticks"].get("manager") or 0) / tck)
        per_mode[mode]["failures"].append(r["failure"])
        per_mode[mode]["units"].append((r.get("units_pass"), r.get("units"), r.get("safe_off_true")))
    tb = sum(Path(f).stat().st_size for f in glob.glob(str(run / "trace" / "*")))
    runs_out.append({"run": run.name, "mode": mode, "trace_files": len(glob.glob(str(run / "trace" / "*"))),
                     "trace_bytes": tb, "rounds": [(r["round"], r["kind"], r.get("outcome"), r.get("units_pass"),
                                                    round(r["elapsed_s"], 2), r["failure"]) for r in rounds]})

summary = {}
for mode, d in per_mode.items():
    summary[mode] = {
        "low_ready_n": len(d["low_ready_ms"]), "low_ready_p50": pct(d["low_ready_ms"], .5),
        "low_ready_p95": pct(d["low_ready_ms"], .95),
        "full_ready_n": len(d["full_ready_ms"]), "full_ready_p50": pct(d["full_ready_ms"], .5),
        "full_ready_p95": pct(d["full_ready_ms"], .95),
        "full_elapsed_median_s": statistics.median(d["full_elapsed_s"]) if d["full_elapsed_s"] else None,
        "low_elapsed_median_s": statistics.median(d["low_elapsed_s"]) if d["low_elapsed_s"] else None,
        "full_runtime_cpu_mean_s": statistics.mean(d["full_runtime_cpu_s"]) if d["full_runtime_cpu_s"] else None,
        "full_gateway_cpu_mean_s": statistics.mean(d["full_gateway_cpu_s"]) if d["full_gateway_cpu_s"] else None,
        "full_manager_cpu_mean_s": statistics.mean(d["full_manager_cpu_s"]) if d["full_manager_cpu_s"] else None,
        "failures": [f for f in d["failures"] if f], "units": d["units"]}
off = summary.get("off")
verdict = {}
if off:
    for mode, s in summary.items():
        if mode == "off":
            continue
        verdict[mode] = {
            "low_dp50_ms": round(s["low_ready_p50"] - off["low_ready_p50"], 3),
            "low_dp95_ms": round(s["low_ready_p95"] - off["low_ready_p95"], 3),
            "full_dp50_ms": round(s["full_ready_p50"] - off["full_ready_p50"], 3),
            "full_dp95_ms": round(s["full_ready_p95"] - off["full_ready_p95"], 3),
            "full_elapsed_ratio": round(s["full_elapsed_median_s"] / off["full_elapsed_median_s"], 4),
            "runtime_cpu_delta_per_full_round_s": round(s["full_runtime_cpu_mean_s"] - off["full_runtime_cpu_mean_s"], 3)}
print(json.dumps({"runs": runs_out, "summary": summary, "vs_off": verdict}, indent=1))
