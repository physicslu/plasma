"""PAL-01 E6-T02 (A5) Windows helpers (diagnostic only; never product).

  tcpstats                 one JSON line of host IPv4 TCP MIB counters (iphlpapi
                           GetTcpStatisticsEx: kernel counters, host-wide) + perf_counter_ns
  burst --out --cells-out  synchronized raw-socket connection bursts at the shared Mock Gateway
                           listeners (IP literals only: no name resolution of any kind)

Burst cells (same shapes as the Linux E5-T03 A1/A2/A4 cells, fewer repetitions):
  L1_live_N8 / L1_live_N16   /api/health/live (Gateway only), listener of mock-ppu-01
  L1_ready_N8                /api/health/ready (Gateway -> Runtime STATUS), same listener
  all64_simul                8 /api/health/ready per listener x 8 listeners, one barrier
  all64_stagger1ms           the same 64 connections, started 1 ms apart
Per connection: connect latency (connect() call -> established), first response byte,
complete, error. Per cell: kernel TCP counter deltas taken immediately around the burst.
The Gateway pending (accept) queue depth itself is not observable on Windows from user mode.
"""
import argparse
import ctypes
import json
import socket
import sys
import threading
import time

PORT = 18080
HOSTS = ["127.0.0.1"] + [f"127.0.80.{i}" for i in range(2, 9)]  # fleet_specs on win32
FIELDS = ("RtoAlgorithm", "RtoMin", "RtoMax", "MaxConn", "ActiveOpens", "PassiveOpens", "AttemptFails",
          "EstabResets", "CurrEstab", "InSegs", "OutSegs", "RetransSegs", "InErrs", "OutRsts", "NumConns")


class _MIB_TCPSTATS(ctypes.Structure):
    _fields_ = [(f, ctypes.c_ulong) for f in FIELDS]


def tcpstats():
    st = _MIB_TCPSTATS()
    rc = ctypes.windll.iphlpapi.GetTcpStatisticsEx(ctypes.byref(st), 2)  # AF_INET
    out = {"perf_ns": time.perf_counter_ns(), "wall_ns": time.time_ns(), "rc": rc}
    if rc == 0:
        out.update({f: getattr(st, f) for f in FIELDS})
    return out


def delta(a, b):
    keep = ("ActiveOpens", "PassiveOpens", "AttemptFails", "EstabResets", "RetransSegs", "InErrs", "OutRsts")
    if a.get("rc") or b.get("rc"):
        return None
    return {k: b[k] - a[k] for k in keep}


def one(host, path, barrier, delay_s, rec):
    barrier.wait()
    if delay_s:
        time.sleep(delay_s)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(15)
    t0 = time.perf_counter_ns()
    rec["t0_ns"] = t0
    try:
        s.connect((host, PORT))  # IPv4 literal tuple: no getaddrinfo, no DNS
        rec["connect_ms"] = (time.perf_counter_ns() - t0) / 1e6
        s.sendall(f"GET {path} HTTP/1.0\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
        first = s.recv(65536)
        rec["first_byte_ms"] = (time.perf_counter_ns() - t0) / 1e6
        rec["status"] = first.split(b" ", 2)[1].decode() if first else None
        while s.recv(65536):
            pass
        rec["done_ms"] = (time.perf_counter_ns() - t0) / 1e6
    except OSError as exc:
        rec["error"] = f"{type(exc).__name__}: {exc}"[:200]
        rec["winerror"] = getattr(exc, "winerror", None)
        rec["fail_ms"] = (time.perf_counter_ns() - t0) / 1e6
    finally:
        s.close()


def burst(out, cells_out, cell, rep, targets, stagger_s=0.0):
    recs = [{"cell": cell, "rep": rep, "i": i, "host": h, "path": p} for i, (h, p) in enumerate(targets)]
    barrier = threading.Barrier(len(targets) + 1)
    ths = [threading.Thread(target=one, args=(h, p, barrier, i * stagger_s, r), daemon=True)
           for i, ((h, p), r) in enumerate(zip(targets, recs))]
    for t in ths:
        t.start()
    c0 = tcpstats()
    barrier.wait()
    for t in ths:
        t.join(30)
    c1 = tcpstats()
    for r in recs:
        out.write(json.dumps(r) + "\n")
    cells_out.write(json.dumps({"cell": cell, "rep": rep, "n": len(targets), "stagger_ms": stagger_s * 1e3,
                                "t0_ns": c0["perf_ns"], "t1_ns": c1["perf_ns"],
                                "tcp_delta": delta(c0, c1)}) + "\n")
    out.flush()
    cells_out.flush()


def run_bursts(args):
    live, ready, l1 = "/api/health/live", "/api/health/ready", HOSTS[0]
    deadline = time.monotonic() + args.max_seconds
    with open(args.out, "a", encoding="utf-8") as out, open(args.cells_out, "a", encoding="utf-8") as cells:
        for _ in range(3):  # warm-up, recorded under its own cell name
            burst(out, cells, f"{args.tag}warmup", 0, [(l1, live)] * 4)
            time.sleep(0.2)
        plan = [("L1_live_N8", [(l1, live)] * 8, 0.0), ("L1_live_N16", [(l1, live)] * 16, 0.0),
                ("L1_ready_N8", [(l1, ready)] * 8, 0.0),
                ("all64_simul", [(h, ready) for h in HOSTS for _ in range(8)], 0.0)]
        stagger = ("all64_stagger1ms", [(h, ready) for _ in range(8) for h in HOSTS], 0.001)
        skipped = []
        for r in range(args.reps):
            for cell, targets, st in plan + ([stagger] if r < max(1, args.reps // 2) else []):
                if time.monotonic() > deadline:
                    skipped.append(f"{cell} rep {r}")
                    continue
                burst(out, cells, args.tag + cell, r, targets, st)
                time.sleep(0.3)
    print(json.dumps({"skipped_for_time": skipped}))
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("tcpstats")
    b = sub.add_parser("burst")
    b.add_argument("--out", required=True)
    b.add_argument("--cells-out", required=True)
    b.add_argument("--reps", type=int, default=10)
    b.add_argument("--tag", default="")
    b.add_argument("--max-seconds", type=float, default=150.0)
    args = ap.parse_args()
    if sys.platform != "win32":
        raise SystemExit("Windows only")
    if args.cmd == "tcpstats":
        print(json.dumps(tcpstats()))
        return 0
    return run_bursts(args)


if __name__ == "__main__":
    sys.exit(main())
