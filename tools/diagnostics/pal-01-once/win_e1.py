"""PAL-01 E1 helpers for the Windows Source preflight (diagnostic only).

  stamp            print perf_counter_ns / monotonic_ns / time_ns (round boundaries)
  low  --out --rounds N   single-PPU 8-Site Manager API batches (low-volume segment);
                   reuses demo/tools/mock-cd.py; exit 1 = natural failure, 2 = tool error
  probe            post-run flush probe: GET every Gateway / Bootstrap listener twice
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
        alias = f"mock-ppu-{(n - 1) % 8 + 1:02d}"
        body = {"icpn": cd.MOCK_ROUTE_ICPN, "targets": [{"ppu_alias": alias, "site_ids": list(range(1, 9))}],
                "operations": ["erase", "program", "verify"], "image_base64": image,
                "image_filename": "pal01-e1-low.bin"}
        b = stamp()
        failure = batch = None
        try:
            batch = cd.run_manager_batch(body, label=f"E1 low round {n} {alias}")
        except Exception as exc:  # first natural failure: record and stop, never retry
            failure = f"{type(exc).__name__}: {exc}"[:4000]
        e = stamp()
        units = (batch or {}).get("units") or []
        rounds.append({"round": n, "kind": "low", "targets": [alias], "mono_begin_ns": b["perf_ns"],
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


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("stamp")
    lo = sub.add_parser("low"); lo.add_argument("--out", required=True); lo.add_argument("--rounds", type=int, default=4)
    sub.add_parser("probe")
    args = ap.parse_args()
    if args.cmd == "stamp":
        print(json.dumps(stamp()))
        return 0
    return low(args) if args.cmd == "low" else probe(args)


if __name__ == "__main__":
    sys.exit(main())
