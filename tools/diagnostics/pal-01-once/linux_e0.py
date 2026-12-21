"""PAL-01 E0: one Linux host-only 8x8 Mock stack per invocation (diagnostic only).

Reuses the product launchers (plasma_manager.asgi, plasma_server.mock_ppu serve
--fleet-size 8 -> three shared role processes) and demo/tools/mock-cd.py helpers.
Never touches 127.0.80.1-8 (the owner's local Control Station) or any real
registry: everything lives under a fresh --work directory.
"""
import argparse
import base64
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[3]
HOST0 = "127.0.80.11"   # fleet_specs: 127.0.80.11 .. 127.0.80.18
MANAGER_PORT = 19980


def load_mock_cd():
    spec = importlib.util.spec_from_file_location("pal_mock_cd", ROOT / "demo/tools/mock-cd.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.MANAGER_PORT = MANAGER_PORT
    return module


def cpu_ticks(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[11]) + int(fields[12])  # utime + stime, clock ticks
    except (OSError, IndexError, ValueError):
        return None


def role_pids(supervisor_pid):
    out = {}
    for child in Path("/proc").iterdir():
        if not child.name.isdigit():
            continue
        try:
            cmd = (child / "cmdline").read_bytes().split(b"\0")
            ppid = int((child / "stat").read_text().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        if b"plasma_server.mock_fleet_role" in cmd and ppid == supervisor_pid:
            out[cmd[cmd.index(b"--role") + 1].decode()] = int(child.name)
    return out


def get(url, timeout=5.0):
    with urlopen(Request(url), timeout=timeout) as response:
        return response.status, response.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--mode", choices=["off", "old", "love", "new"], required=True)
    ap.add_argument("--kit-dir", type=Path, help="directory holding sitecustomize.py + pal_trace.py")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--low-rounds", type=int, default=0,
                    help="8-Site single-PPU rounds first (low-volume overhead segment)")
    args = ap.parse_args()
    work = args.work.resolve()
    work.mkdir(parents=True, exist_ok=False)
    cd = load_mock_cd()
    trace = work / "trace"
    env = dict(os.environ)
    env.update(cd.manager_env())
    env["PLASMA_M0_TIMING"] = "1"
    env.pop("PAL_TRACE_DIR", None)
    if args.mode != "off":
        env["PAL_TRACE_DIR"] = str(trace)
        env["PYTHONPATH"] = str(args.kit_dir.resolve()) + os.pathsep + env["PYTHONPATH"]
    meta = {"mode": args.mode, "python": sys.version, "work": str(work), "host0": HOST0,
            "manager_port": MANAGER_PORT, "rounds": args.rounds, "low_rounds": args.low_rounds,
            "git_head": subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip(),
            "kit_sha256": None}
    if args.mode != "off":
        import hashlib
        meta["kit_sha256"] = hashlib.sha256((args.kit_dir / "pal_trace.py").read_bytes()).hexdigest()
    config = work / "manager.yaml"
    (work / "state").mkdir()
    config.write_text(json.dumps({"manager": {
        "host": "127.0.0.1", "port": MANAGER_PORT,
        # Same values as the Windows Source RCA launcher (windows_manager.py).
        "request_timeout_s": 2.0, "poll_interval_s": 2.0,
        "observation_db_path": str(work / "state/manager-observations.sqlite3"),
        "registry_state_path": str(work / "state/manager-registry.json")}, "ppus": []}))
    logs = work / "logs"; logs.mkdir()
    procs = []
    def spawn(name, command):
        out = open(logs / f"{name}.out", "w"); err = open(logs / f"{name}.err", "w")
        proc = subprocess.Popen(command, cwd=str(ROOT / "software/python"), env=env, stdout=out,
                                stderr=err, text=True, start_new_session=True)
        procs.append((name, proc)); return proc
    rounds = []
    try:
        manager = spawn("manager", [sys.executable, "-m", "plasma_manager.asgi", "--config", str(config)])
        cd.wait_json(f"http://127.0.0.1:{MANAGER_PORT}/api/health/live", lambda v: v.get("ok") is True,
                     label="manager live", timeout_s=60.0)
        plane = work / "plane"
        subprocess.run([sys.executable, str(ROOT / "scripts/ppu-runtime.py"), "control-plane",
                        "--repo-root", str(ROOT), "--output-dir", str(plane)], check=True,
                       stdout=subprocess.DEVNULL, env=env)
        fleet = spawn("mock-fleet", [sys.executable, "-m", "plasma_server.mock_ppu", "serve",
                                     "--root", str(work / "mock-ppu-01"), "--control-plane", str(plane),
                                     "--alias", "mock-ppu-01", "--sites", "8", "--fleet-size", "8",
                                     "--host", HOST0, "--manager-url", f"http://127.0.0.1:{MANAGER_PORT}",
                                     "--log-dir", str(logs)])
        aliases = [f"mock-ppu-{i:02d}" for i in range(1, 9)]
        cd.wait_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry",
                     lambda v: {p.get("alias") for p in v.get("ppus") or []} >= set(aliases),
                     label="8 PPUs registered", timeout_s=120.0)
        for i, alias in enumerate(aliases):
            cd.wait_json(f"http://127.0.0.1:{MANAGER_PORT}/api/registry/{alias}/bootstrap",
                         lambda v: (v.get("pairing") or {}).get("paired") and
                         (v.get("pairing") or {}).get("device_authenticated"),
                         label=f"{alias} enrolled", timeout_s=120.0)
        cd.wait_json(f"http://127.0.0.1:{MANAGER_PORT}/api/fleet",
                     lambda v: (v.get("summary") or {}).get("ready_ppus") == 8,
                     label="fleet ready 8/8", timeout_s=120.0)
        roles = role_pids(fleet.pid)
        meta["pids"] = {"manager": manager.pid, "supervisor": fleet.pid, **roles}
        image = cd.mock_image(4096, 7)
        def body(targets):
            return {"icpn": cd.MOCK_ROUTE_ICPN,
                    "targets": [{"ppu_alias": a, "site_ids": list(range(1, 9))} for a in targets],
                    "operations": ["erase", "program", "verify"],
                    "image_base64": base64.b64encode(image).decode("ascii"), "image_filename": "pal01-e0.bin"}
        plan = [("low", [aliases[i % 8]]) for i in range(args.low_rounds)] + [("full", aliases)] * args.rounds
        for n, (kind, targets) in enumerate(plan, 1):
            cpu0 = {k: cpu_ticks(v) for k, v in meta["pids"].items()}
            t0, w0 = time.perf_counter_ns(), time.time_ns()
            failure = None
            try:
                batch = cd.run_manager_batch(body(targets), label=f"E0 {args.mode} {kind} round {n}")
            except Exception as exc:  # first natural failure: record, stop, no retry
                batch, failure = None, f"{type(exc).__name__}: {exc}"[:4000]
            t1, w1 = time.perf_counter_ns(), time.time_ns()
            cpu1 = {k: cpu_ticks(v) for k, v in meta["pids"].items()}
            record = {"round": n, "kind": kind, "targets": targets, "mono_begin_ns": t0, "mono_end_ns": t1, "wall_begin_ns": w0,
                      "wall_end_ns": w1, "elapsed_s": (t1 - t0) / 1e9, "failure": failure,
                      "cpu_ticks": {k: (None if cpu0[k] is None or cpu1[k] is None else cpu1[k] - cpu0[k])
                                    for k in cpu0}, "clk_tck": os.sysconf("SC_CLK_TCK")}
            if batch is not None:
                (work / f"batch-{n}.json").write_text(json.dumps(batch, indent=1))
                units = batch.get("units") or []
                record.update(outcome=batch.get("outcome"), units=len(units),
                              units_pass=sum(u.get("outcome") == "PASS" for u in units),
                              safe_off_true=json.dumps(batch).count('"safe_off": true'))
            rounds.append(record)
            if failure:
                break
        # Flush probe: activity in every traced role after the last round, then let
        # the 250 ms throttled flush and the 2 s Manager poll land before stopping.
        time.sleep(1.0)
        for _ in range(2):
            for i in range(8):
                host = f"127.0.80.{11 + i}"
                for url in (f"http://{host}:18080/api/health/live", f"http://{host}:18080/api/status",
                            f"http://{host}:18081/v1/status"):
                    try: get(url)
                    except OSError: pass
            time.sleep(0.4)
        time.sleep(2.5)
        meta["probe_end_wall_ns"] = time.time_ns()
    finally:
        for name, proc in reversed(procs):
            if proc.poll() is None:
                try: os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError: pass
        for name, proc in procs:
            try: proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL); proc.wait()
        (work / "rounds.json").write_text(json.dumps(rounds, indent=1))
        (work / "meta.json").write_text(json.dumps(meta, indent=1))
    print(json.dumps({"mode": args.mode, "rounds": [(r["round"], r["kind"], r.get("outcome"), r.get("units_pass"),
                                                     round(r["elapsed_s"], 2), r["failure"]) for r in rounds]}))
    return 0 if rounds and all(not r["failure"] for r in rounds) else 1


if __name__ == "__main__":
    sys.exit(main())
