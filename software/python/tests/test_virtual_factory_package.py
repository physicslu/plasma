"""Host-only: the package of the Virtual Factory (AF-05 PR 4), installed in a folder without the
source tree, on Linux, Windows and macOS. The Manager here is a stub that opens no session, so
nothing is programmed. ``VIRTUAL_FACTORY_ARCHIVE`` tests an archive that was built before."""
from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
TOOL = ROOT / "tools/engineering/virtual-factory"
MODULES = {"__init__", "__main__", "checks", "engine", "equipment", "faults", "handler", "modbus", "rest", "scenario", "ui"}


def make(folder):
    return subprocess.run([sys.executable, str(TOOL / "package.py"), str(folder)], text=True, capture_output=True)


@pytest.fixture(scope="module")
def archive(tmp_path_factory):
    if given := os.environ.get("VIRTUAL_FACTORY_ARCHIVE"):
        return Path(given)
    done = make(tmp_path_factory.mktemp("dist"))
    if "not committed" in done.stderr:
        pytest.skip(done.stderr)                            # CI always has a clean tree
    assert done.returncode == 0, done.stderr
    return Path(done.stdout.strip())


@pytest.fixture
def installed(archive, tmp_path):
    with tarfile.open(archive) as package:
        package.extractall(tmp_path / "apps", filter="data")
    home, = (tmp_path / "apps").iterdir()
    assert home.name == archive.name.removesuffix(".tar.gz")
    return home


def start(home, *words, env=None, **more):
    """The installed command, in another folder and without anything of this source tree."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")} | {"COLUMNS": "200"} | (env or {})
    command = [str(home / "virtual-factory.cmd")] if os.name == "nt" else [sys.executable, str(home / "virtual-factory")]
    return subprocess.Popen([*command, *map(str, words)], cwd=home.parents[1], env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **more)


def say(home, *words):
    process = start(home, *words)
    said = process.communicate(timeout=60)[0]
    return process.returncode, said


@pytest.fixture
def manager():
    """One Mock PPU with one Site, and an order that never gets a session."""
    orders = {}

    class Stub(BaseHTTPRequestHandler):
        def do_GET(self):
            size = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(size)) if size else {}
            status, said = 200, {"ok": True}
            if self.path == "/api/fleet":
                said |= {"contract_version": "1", "ppus": [
                    {"alias": "m1", "ppu_class": "mock", "execution_ready": True, "sites": [{"site_id": 1}]}]}
            elif self.path == "/api/programming/work-orders":
                orders.setdefault(body["work_order_id"], body)
            elif not self.path.startswith("/api/programming/work-orders/"):
                status, said = 409, {"ok": False, "error": {"code": "stub_opens_no_session", "message": ""}}
            if status == 200 and "work-orders" in self.path:
                number = body.get("work_order_id") or self.path.rpartition("/")[2]
                said["work_order"] = {
                    **orders[number], "state": "OPEN", "status": "OPEN", "missing": 1, "running": 0,
                    "counts": dict.fromkeys(("pass", "fail", "unknown", "blocked", "attempts"), 0),
                    "sites": [{"ppu_alias": "m1", "site_id": 1, "state": "EMPTY", "session": None, "cycle_id": "0" * 32,
                               "unload_permitted": False, "result": None, "load_seq": 0}]}
            data = json.dumps(said).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def token(tmp_path):
    path = tmp_path / "cell.token"
    path.write_text("plasma_mc_test." + "A" * 43)
    path.chmod(0o600)
    return path


def plan(url, **more):
    return json.dumps({"schema": "plasma.virtual-factory.scenario/1", "name": "t", "seed": 1, "controller": url,
                       "orders": [{"target": 1, "ppus": 1, "sites": 1}], "limits": {"max_minutes": 2}, **more})


def wait(what, seconds=30):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end, "too long"
        time.sleep(.1)


def test_the_archive_holds_the_tool_and_nothing_else(archive, installed):
    digest, name = Path(f"{archive}.sha256").read_text().split()
    assert (digest, name) == (hashlib.sha256(archive.read_bytes()).hexdigest(), archive.name)
    files = {p.relative_to(installed).as_posix() for p in installed.rglob("*") if p.is_file()}
    assert files == {"BUILD", "README.md", "SHA256SUMS", "virtual-factory", "virtual-factory.cmd",
                     "examples/10000-jobs.json", "examples/64-sites.json", "examples/faults.json",
                     "examples/faults-modbus.json", "lib/virtual_factory/page.html",
                     "lib/plasma_cli/__init__.py", "lib/plasma_cli/api.py",
                     *(f"lib/virtual_factory/{module}.py" for module in MODULES)}
    sums = dict(reversed(line.split("  ")) for line in (installed / "SHA256SUMS").read_text().splitlines())
    assert sums == {name: hashlib.sha256((installed / name).read_bytes()).hexdigest() for name in files - {"SHA256SUMS"}}
    assert "](../" not in (installed / "README.md").read_text(encoding="utf-8")


@pytest.mark.skipif("VIRTUAL_FACTORY_ARCHIVE" in os.environ, reason="nothing is built here")
def test_the_same_commit_is_the_same_archive(archive, tmp_path):
    again = Path(make(tmp_path).stdout.strip())
    assert again.name == archive.name and again.read_bytes() == archive.read_bytes()
    assert "exists" in make(tmp_path).stderr                # never written over


def test_the_controller_has_nothing_of_it():
    project = (ROOT / "software/python/pyproject.toml").read_text()
    release = (ROOT / "scripts/product-release.py").read_text() + (ROOT / "release/product.json").read_text()
    assert "virtual" not in project and "virtual-factory" not in release and "virtual_factory" not in release


def test_an_installation_says_what_it_is_and_what_is_missing(installed, token, tmp_path):
    status, said = say(installed, "--version")
    build = (installed / "BUILD").read_text().strip()
    assert len(build) == 40 and status == 0 and build in said and "Manager contract 1; register map 1; plasma.virtual-factory.scenario/1" in said
    (tmp_path / "s.json").write_text(plan("http://127.0.0.1:1"))
    (tmp_path / "bad.json").write_text("{}")
    (tmp_path / "wire.json").write_text(plan("http://127.0.0.1:1", transport="modbus://nowhere"))
    for words, why in ((("check", tmp_path / "s.json", "--credential-file", token), "Manager GET failed"),
                       (("check", tmp_path / "s.json", "--credential-file", tmp_path / "none"), "credential file"),
                       (("run", tmp_path / "none.json", "--credential-file", token), "none.json"),
                       (("run", tmp_path / "bad.json", "--credential-file", token), "missing"),
                       (("run", tmp_path / "wire.json", "--credential-file", token), "transport"),
                       (("report", tmp_path / "none", "--credential-file", token), "none"),
                       (("witness", tmp_path / "none", tmp_path / "out"), "no log")):
        status, said = say(installed, *words)
        assert status == 4 and "refused: " in said and why in said and "Traceback" not in said, said
    assert {p.name for p in tmp_path.iterdir()} == {"apps", "cell.token", "s.json", "bad.json", "wire.json"}


def test_it_uses_its_own_client(installed, tmp_path):
    (tmp_path / "other/plasma_cli").mkdir(parents=True)
    (tmp_path / "other/plasma_cli/__init__.py").write_text("raise SystemExit('the client of somebody else')")
    process = start(installed, "--version", env={"PYTHONPATH": str(tmp_path / "other")})
    assert "Manager contract 1" in process.communicate(timeout=60)[0] and process.returncode == 0


def test_an_older_python_is_refused(installed):
    text = (installed / "virtual-factory").read_text().replace("(3, 12)", "(99, 0)")
    (installed / "virtual-factory").write_text(text)
    status, said = say(installed, "--version")
    assert status == 4 and said.startswith("refused: Python") and said.count("\n") == 1


def test_a_run_of_the_page_lives_on_and_has_one_writer(installed, manager, token, tmp_path):
    decoy = tmp_path / "virtual_factory"                    # in the folder where the command is typed
    decoy.mkdir()
    (decoy / "__init__.py").write_text("raise SystemExit('the wrong tool')")
    page = start(installed, "ui", tmp_path / "home", "--credential-file", token, start_new_session=True)
    here, key = page.stdout.readline().strip().split("/#")

    def ask(path, body):
        request = urllib.request.Request(f"{here}/api/{path}", json.dumps(body).encode(), {"X-Key": key, "Origin": here})
        return json.load(urllib.request.urlopen(request, timeout=60))

    with urllib.request.urlopen(here + "/") as answer:
        assert b"Not a hardware result" in answer.read()
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(here + "/api/list")
    ask("save", {"name": "a", "text": plan(manager)})
    assert ask("check", {"name": "a"})["ok"]
    folder = tmp_path / "home/runs" / ask("start", {"name": "a"})["run"]
    wait(lambda: "look" in ((folder / "events.jsonl").read_text() if (folder / "events.jsonl").exists() else ""))
    if os.name == "nt":                                     # the start command and the Python below it
        subprocess.run(["taskkill", "/F", "/PID", str(page.pid)], check=True)
        urllib_pid = subprocess.run(["powershell", "-c", "(Get-NetTCPConnection -State Listen -LocalPort "
                                     f"{here.rpartition(':')[2]}).OwningProcess"], capture_output=True, text=True, check=True)
        subprocess.run(["taskkill", "/F", "/PID", urllib_pid.stdout.strip()], check=True)
    else:
        os.killpg(page.pid, signal.SIGKILL)                 # as Ctrl-C and a closed terminal: the whole group
    page.wait(10)
    before = (folder / "events.jsonl").stat().st_size
    run = ("run", folder / "scenario.json", "--credential-file", token, "--out", folder)
    status, said = say(installed, *run)
    assert status == 4 and "another run" in said            # it lives, and it keeps its folder
    (folder / "stop").touch()
    wait(lambda: (folder / "report.json").exists() and (folder / "report.json").read_text().endswith("}"))
    report = json.loads((folder / "report.json").read_text())
    assert report["verdict"] == "INCOMPLETE" and report["stops"][0]["why"] == "stopped by the user"
    assert (folder / "events.jsonl").stat().st_size > before
    wait(lambda: (folder / "report.html").exists() and (folder / "report.html").stat().st_size > 5000)     # written after it


def test_a_witness_is_the_jobs_and_nothing_else(installed, tmp_path):
    line = "2026 INFO job_queued ppu_id='p' site_id='1' job_id='{}' execution_owner_id='b'\n"
    (tmp_path / "logs/a").mkdir(parents=True)
    (tmp_path / "logs/a/server.log.1").write_text(line.format("j1") + "2026 INFO key='secret'\n")
    (tmp_path / "logs/a/server.log").write_text(line.format("j2").rstrip("\n"))
    words = ("witness", tmp_path / "logs", tmp_path / "out")
    status, said = say(installed, *words)
    assert (status, said.strip()) == (0, "2 Jobs")
    assert sorted((tmp_path / "out/server.log").read_text().splitlines(True)) == [line.format("j1"), line.format("j2")]
    assert say(installed, *words)[0] == 4                   # never written over
