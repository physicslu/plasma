import collections
import json
import re
import sys
from pathlib import Path

root = Path(sys.argv[1])
seen, starts, events, execs = set(), collections.Counter(), collections.Counter(), collections.Counter()
pending = {}
files_by_pid = collections.defaultdict(list)
paths_by_pid = collections.defaultdict(list)
for file in sorted(root.glob("*.strace.*")):
    pid = int(file.suffix[1:])
    lines = file.read_text(errors="replace").splitlines()
    files_by_pid[pid].extend(lines)
    for line in lines:
        m = re.match(r'execve\("([^"]+)"', line) or re.match(r'execveat\([^,]+, "([^"]+)"', line)
        if m:
            exe = Path(m[1]).name
            if not re.fullmatch(r"(?:python(?:[0-9]+(?:\.[0-9]+)*)?|pytest|pip[0-9.]*)", exe):
                continue
            if "<unfinished ...>" in line:
                assert pid not in pending
                pending[pid] = exe
            elif re.search(r"\)\s+= 0$", line):
                execs[pid] += 1
                seen.add((pid, exe, file.name, line.strip()))
                paths_by_pid[pid].append(m[1])
        elif re.match(r"<\.\.\. execve(?:at)? resumed>", line) and pid in pending:
            exe = pending.pop(pid)
            if re.search(r"\s+= 0$", line):
                execs[pid] += 1
                seen.add((pid, exe, file.name, line.strip()))
assert not pending, ("unresolved Python execve", pending)
for file in sorted(root.glob("python.*.jsonl")):
    for line in file.read_text().splitlines():
        item = json.loads(line)
        if item[0] == "start":
            starts[item[1]] += 1
        if item[0] == "call":
            events[tuple(item[2:7]) + tuple(item[7]) + (item[8],)] += 1
missing = {p: n - starts[p] for p, n in execs.items() if starts[p] < n}
fixtures = {}
for pid in list(missing):
    paths = paths_by_pid[pid]
    lines = files_by_pid[pid]
    # Distinguish a shell test double from a real interpreter by actual file access.
    if (missing[pid] == execs[pid] == 1 and len(paths) == 1
            and re.fullmatch(r"/tmp/pytest-of-[^/]+/pytest-[0-9]+/test_compare_requires_independ[0-9]+/bin/python", paths[0])
            and any(re.search(r'openat\(.*"' + re.escape(paths[0]) + r'".* = [0-9]+$', line) for line in lines)
            and not any(re.search(r"libpython|python3\.[0-9]+/(?:site|encodings|os)|/catalog/(?:qualification|catalog_engineering_repository)", line) for line in lines)):
        fixtures[pid] = paths[0]
        del missing[pid]
summary = {"non_python_test_doubles": fixtures, "python_execs": sum(execs.values()), "python_startups": sum(starts.values()),
           "missing_python_execs": sorted((p,n,sorted((exe, file, event) for q,exe,file,event in seen if q == p)) for p,n in missing.items()),
           "target_calls": sum(events.values()),
           "event_groups": [[*k,v] for k,v in sorted(events.items(), key=lambda kv: repr(kv[0]))]}
(root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
print(json.dumps({k:v for k,v in summary.items() if k != "event_groups"}, indent=2))
if sys.argv[2] == "control":
    # Runs the unmodified production validator on the 16 affected K32L2 rows.
    assert not missing, missing
    assert any(k[1] == "AdmittedRouteCandidateRegistry" and k[2] == "__init__" for k in events)
    assert len({k[4] for k in events if k[2] == "lookup" and k[4].startswith("K32L2")}) == 16
else:
    assert execs and starts and not missing, missing
