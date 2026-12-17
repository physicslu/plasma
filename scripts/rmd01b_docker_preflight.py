#!/usr/bin/env python3
"""RMD-01B one-shot, read-only Runner Docker capability observation.

No sudo, container creation, builds, service mutation, or hardware access.
Only the existing local Unix socket is queried. No remote Docker context.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

def main():
    if len(sys.argv) != 1:
        return 2
    docker = shutil.which("docker")
    socket = Path("/var/run/docker.sock")
    result = {
        "experiment": "RMD-01B",
        "host": os.uname().nodename,
        "uid": os.geteuid(),
        "docker_cli": bool(docker),
        "socket_present": socket.is_socket(),
        "socket_access": os.access(socket, os.R_OK | os.W_OK),
        "cgroup_version": 2 if Path("/sys/fs/cgroup/cgroup.controllers").is_file() else 1,
        "git_cli": bool(shutil.which("git")),
        "docker_server": "NOT_RUN",
    }
    if not docker or not result["socket_present"]:
        result["status"] = "PREREQUISITE_UNAVAILABLE"
        print(json.dumps(result, sort_keys=True), flush=True)
        return 69
    if not result["socket_access"]:
        result["status"] = "SOCKET_PERMISSION_DENIED"
        print(json.dumps(result, sort_keys=True), flush=True)
        return 77
    try:
        p = subprocess.run(
            [docker, "--host", "unix:///var/run/docker.sock", "version",
             "--format", "{{.Server.Version}}"],
            env={"PATH": "/usr/bin:/bin", "HOME": "/nonexistent"},
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        result["status"] = "DOCKER_QUERY_UNAVAILABLE"
        print(json.dumps(result, sort_keys=True), flush=True)
        return 69
    if p.returncode:
        result["status"] = "DOCKER_QUERY_FAILED"
        result["docker_exit"] = p.returncode
        print(json.dumps(result, sort_keys=True), flush=True)
        return 69
    result["docker_server"] = p.stdout.strip()[:80]
    result["status"] = "READ_ONLY_DOCKER_QUERY_OK"
    print(json.dumps(result, sort_keys=True), flush=True)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
