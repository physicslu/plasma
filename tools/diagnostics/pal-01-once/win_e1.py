"""PAL-01 E1 helpers for the Windows Source preflight (diagnostic only).

  stamp            print perf_counter_ns / monotonic_ns / time_ns (round boundaries)
  low  --out --rounds N [--ppus P --sites S --kind K --first-round F]
                   Manager API batches over P PPUs x S Sites (default 1 x 8 = S02; the
                   S01/S03/S04/S05api scaling points use the same path);
                   reuses demo/tools/mock-cd.py; exit 1 = natural failure, 2 = tool error
  probe            post-run flush probe: GET every Gateway / Bootstrap listener twice
  clock            clock API / implementation / reported and observed resolution
"""
import argparse
import base64
import importlib.util
import json
from pathlib import Path
import sys
import time
from urllib.request import urlopen

MANAGER_PORT = 18180
HOSTS = ["127.0.0.1"] + [f"127.0.80.{i}" for i in range(2, 9)]  # fleet_specs on win32


def stamp():
    return {"perf_ns": time.perf_counter_ns(), "monotonic_ns": time.monotonic_ns(), "wall_ns": time.time_ns()}


def low(args):
    try:
        root = Path.cwd()
        spec = importlib.util.spec_from_file_location("pal_mock_cd", root / "demo/tools/mock-cd.py")
        cd = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cd
        spec.loader.exec_module(cd)
        cd.MANAGER_PORT = MANAGER_PORT
        image = base64.b64encode(cd.mock_image(4096, 7)).decode("ascii")
    except Exception as exc:  # tool failure, not a product failure
        Path(args.out).write_text(json.dumps({"tool_error": f"{type(exc).__name__}: {exc}"}))
        return 2
    rounds = []
    code = 0
    for n in range(1, args.rounds + 1):
        if args.ppus == 1:  # rotate the single PPU so every listener is exercised
            aliases = [f"mock-ppu-{(n - 1) % 8 + 1:02d}"]
        else:
            aliases = [f"mock-ppu-{i:02d}" for i in range(1, args.ppus + 1)]
        body = {"icpn": cd.MOCK_ROUTE_ICPN,
                "targets": [{"ppu_alias": a, "site_ids": list(range(1, args.sites + 1))} for a in aliases],
                "operations": ["erase", "program", "verify"], "image_base64": image,
                "image_filename": "pal01-e1-low.bin"}
        b = stamp()
        failure = batch = None
        try:
            batch = cd.run_manager_batch(body, label=f"E1 {args.kind} round {n} {'+'.join(aliases)}")
        except Exception as exc:  # first natural failure: record and stop, never retry
            failure = f"{type(exc).__name__}: {exc}"[:4000]
        e = stamp()
        units = (batch or {}).get("units") or []
        rounds.append({"round": args.first_round + n - 1, "kind": args.kind, "ppus": args.ppus,
                       "sites": args.sites, "targets": aliases, "mono_begin_ns": b["perf_ns"],
                       "mono_end_ns": e["perf_ns"], "monotonic_begin_ns": b["monotonic_ns"],
                       "monotonic_end_ns": e["monotonic_ns"], "wall_begin_ns": b["wall_ns"], "wall_end_ns": e["wall_ns"],
                       "elapsed_s": (e["perf_ns"] - b["perf_ns"]) / 1e9, "failure": failure,
                       "outcome": (batch or {}).get("outcome"), "units": len(units),
                       "units_pass": sum(u.get("outcome") == "PASS" for u in units),
                       "safe_off_true": json.dumps(batch).count('"safe_off": true') if batch else None})
        if failure:
            code = 1
            break
    Path(args.out).write_text(json.dumps(rounds, indent=1))
    return code


def probe(_args):
    for _ in range(2):
        for host in HOSTS:
            for url in (f"http://{host}:18080/api/health/live", f"http://{host}:18080/api/status",
                        f"http://{host}:18081/v1/status"):
                try:
                    with urlopen(url, timeout=5) as r:
                        r.read()
                except OSError:
                    pass
        time.sleep(0.4)
    time.sleep(2.5)  # > 250 ms flush throttle and > one 2 s Manager poll
    return 0


def clock(_args):
    import platform
    out = {"python": sys.version, "platform": platform.platform(),
           "m0_clock_api": "time.monotonic (plasma_manager.programming default; durations) "
                           "+ time.monotonic_ns (record timestamp)",
           "timing_trace_clock_api": "time.perf_counter_ns (pal_trace._now)"}
    for name, fn in (("monotonic", time.monotonic_ns), ("perf_counter", time.perf_counter_ns),
                     ("time", time.time_ns), ("thread_time", time.thread_time_ns)):
        info = time.get_clock_info(name)
        steps, last, end = {}, fn(), time.perf_counter_ns() + 300_000_000
        while time.perf_counter_ns() < end:  # observe the real step size for 0.3 s
            now = fn()
            if now != last:
                d = now - last
                steps[d] = steps.get(d, 0) + 1
                last = now
        top = sorted(steps.items(), key=lambda kv: -kv[1])[:5]
        out[name] = {"implementation": info.implementation, "reported_resolution_s": info.resolution,
                     "monotonic": info.monotonic, "adjustable": info.adjustable,
                     "observed_min_step_ns": min(steps) if steps else None,
                     "observed_top_steps_ns": top, "observed_changes_in_0_3s": sum(steps.values())}
    print(json.dumps(out, indent=1))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stamp")
    lo = sub.add_parser("low"); lo.add_argument("--out", required=True); lo.add_argument("--rounds", type=int, default=4)
    lo.add_argument("--ppus", type=int, choices=(1, 2, 4, 8), default=1)
    lo.add_argument("--sites", type=int, choices=(1, 8), default=8)
    lo.add_argument("--kind", default="low")
    lo.add_argument("--first-round", type=int, default=1)
    sub.add_parser("probe")
    sub.add_parser("clock")
    args = ap.parse_args()
    if args.cmd == "stamp":
        print(json.dumps(stamp()))
        return 0
    return {"low": low, "probe": probe, "clock": clock}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
