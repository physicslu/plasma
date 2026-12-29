"""mock_run.py COMMAND SCENARIO OUT [FAULT ...]: one run against a real Manager and real Mock PPUs.

A test helper, not in the package. It starts the stack of demo/tools/mock-cd.py with MOCK_PPUS (2)
PPUs of 8 Sites, the adapter if the scenario needs it, and COMMAND, whose exit code it returns.
FAULT, of a process: WHAT:kill|stop:IC[:SECONDS], when the machine has taken that IC. WHAT:
manager, adapter, tool or a PPU. All but a killed PPU go on after SECONDS (1)."""
import importlib, json, os, signal, subprocess, sys, tempfile, time  # noqa: E401
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "demo/tools"))
cd = importlib.import_module("mock-cd")
cd.PPUS = tuple({"name": f"ppu-{i}", "ppu_id": f"ppu-{i}", "sites": 8, "host": f"127.0.0.{i}",
                 "server_port": 19900 + i, "gateway_port": 19800 + i}
                for i in range(1, int(os.environ.get("MOCK_PPUS", 2)) + 1))
command, scenario, out = sys.argv[1], json.loads(Path(sys.argv[2]).read_text()), Path(sys.argv[3]).resolve()
work, token, stack = Path(tempfile.mkdtemp(prefix="mock-run-")), "", []
out.mkdir(parents=True)
cd.LOG_DIR = out / "logs"
os.environ.update(cd.manager_env())
os.environ["PYTHONPATH"] += os.pathsep + str(ROOT / "utilities/plasmactl/src")


def start(name):
    if name == "manager":
        return cd.start_manager(work, stack)
    words = [command, "run", str(out / "scenario.json"), "--credential-file", token, "--out", str(out / "run"),
             "--ppu-logs", str(work)] if name == "tool" else [
        sys.executable, "-m", "plasma_cli.main", "modbus", "serve", "--manager-url", scenario["controller"],
        "--credential-file", token, "--listen", "127.0.0.1:15020", "--client", "127.0.0.1",
        *(word for ppu in cd.PPUS for word in ("--ppu", ppu["name"]))]
    stack.append((name, cd.start_process(name, words, cwd=out, env={"PYTHONPATH": ""} if name == "tool" else {})))
    time.sleep(2)                                           # the adapter has no line that says "ready"


def last(name):
    return next(process for known, process in reversed(stack) if known in (name, f"{name}-ppu"))


try:
    start("manager")
    cd.wait_enrolled(cd.start_managed_ppus(work, stack), stack)
    token = str(work / "tool.token")
    subprocess.run([sys.executable, "-m", "plasma_manager.machine_auth", "--config", str(work / "manager.yaml"), "issue",
                    "tool", "--days", "1", "--token-file", token, "--action", "observe", "--action", "submit",
                    *(w for o in ("erase", "program", "verify") for w in ("--operation", o)),
                    *(w for p in cd.PPUS for w in ("--site", f"{p['name']}:1,2,3,4,5,6,7,8"))],
                   check=True, stdout=subprocess.DEVNULL)
    scenario["controller"] = f"http://127.0.0.1:{cd.MANAGER_PORT}"
    if scenario.get("transport", "rest") != "rest":
        scenario["transport"] = "modbus://127.0.0.1:15020"
        start("adapter")
    (out / "scenario.json").write_text(json.dumps(scenario))
    start("tool")
    for what, action, ic, *seconds in (word.split(":") for word in sys.argv[4:]):
        book = out / "run/ics-1.jsonl"
        while last("tool").poll() is None and not (book.exists() and f'"ic": {ic},' in book.read_text()):
            time.sleep(.2)
        group = last(what).pid
        os.killpg(group, signal.SIGKILL if action == "kill" else signal.SIGSTOP)
        time.sleep(float(*seconds or [1]))
        if action == "stop":
            os.killpg(group, signal.SIGCONT)
        elif not what.startswith("ppu"):
            start(what)
        print("FAULT", what, action, *seconds, flush=True)
    status = last("tool").wait()
finally:
    cd.stop_processes(stack)
sys.exit(status)
