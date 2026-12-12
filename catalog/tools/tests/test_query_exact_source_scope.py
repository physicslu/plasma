"""Exercise the CLI against real committed sources, without a Publisher."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[3]
PROGRAM = "catalog/tools/query-exact-dependency-owners.py"
ROUTE = "catalog/qualification/nxp_mcxn_route_evidence.py"
PACKETS = sorted(str(p.relative_to(ROOT)) for p in
                 ROOT.glob("data/device-catalog/research/nxp-k10-m100-*-l2-source-only-v1.json"))
AUDIT = """import os, runpy, sys
def guard(event, args):
    if event == 'open' and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT):
        raise AssertionError('write attempted by source query')
    if event == 'sqlite3.connect' or (event == 'exec' and '/catalog/qualification/' in args[0].co_filename):
        raise AssertionError('qualification or SQLite executed by source query')
sys.addaudithook(guard)
del sys.argv[0]
runpy.run_path(sys.argv[0], run_name='__main__')
"""


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def query(root, sha, *keys):
    return subprocess.run([sys.executable, "-I", "-B", "-c", AUDIT, PROGRAM, "--expected-sha", sha, *keys],
                          cwd=root, capture_output=True, text=True)


def rejected(result, reason):
    assert result.returncode and not result.stdout and reason in result.stderr, result


if __name__ == "__main__":
    head = git(ROOT, "rev-parse", "HEAD")
    result = query(ROOT, head, ROUTE, *PACKETS)
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["source_sha"] == head and set(summary["bindings"]) == {ROUTE, *PACKETS}
    assert hashlib.sha256(json.dumps(summary["bindings"], sort_keys=True).encode()).hexdigest() == (
        "2ece4b7fe937ee56a314455f503a706f1960167e35640631a79258ae80403a8e")
    rejected(query(ROOT, "0" * 40, ROUTE), "expected exact predecessor SHA")
    rejected(query(ROOT, head, ROUTE, "release/plasma-openocd-engine.json"), "unknown or unproved binding")
    with tempfile.TemporaryDirectory() as scratch:
        git(ROOT, "worktree", "add", "--detach", scratch, head)
        try:
            packet = Path(scratch) / PACKETS[0]
            packet.write_bytes(packet.read_bytes() + b"\n")
            git(scratch, "-c", "user.name=Contract Test", "-c", "user.email=contract@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-am", "Fixture: drift locked evidence")
            rejected(query(scratch, git(scratch, "rev-parse", "HEAD"), ROUTE, *PACKETS), "packet Evidence Lock drift")
        finally:
            git(ROOT, "worktree", "remove", "--force", scratch)
    print("Bound Exact scope, wrong SHA, incomplete/unknown scope, locked-input drift: PASS; no writes or qualification")
