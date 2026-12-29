"""A local page: shows the folders of the runs, and starts the same command that a person
types. It has no order, session or safety logic, asks the Manager nothing and never
opens the credential file: only its path is handed on."""
from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
from contextlib import suppress
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import engine, equipment, rest, scenario

NAME, LIMIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"), 256 * 1024
NEW_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)     # Windows has no session of that kind
KNOWN = {"GET": ("list", "scenario", "run"), "POST": ("save", "check", "start", "stop")}


class Desk:
    """What the page can ask for."""

    def __init__(self, home: Path, credential: Path, ppu_logs: Path | None):
        self.scenarios, self.runs = home / "scenarios", home / "runs"
        for folder in (self.scenarios, self.runs):
            folder.mkdir(parents=True, exist_ok=True)
        self.options = ["--credential-file", str(credential.absolute())]
        self.logs = ["--ppu-logs", str(ppu_logs.absolute())] if ppu_logs else []
        self.lock, self.seen, self.started = threading.Lock(), lru_cache(4)(equipment.Run), {}

    @staticmethod
    def _in(folder: Path, name: Any, end: str = "") -> Path:
        path = folder / f"{name}{end}"
        if not isinstance(name, str) or not NAME.fullmatch(name) or path.resolve() != folder.resolve() / path.name:
            raise ValueError("a name has letters, digits, '.', '_' and '-' only")
        return path

    def _alive(self, folder: Path) -> bool:
        child = self.started.get(folder.name)
        if child and child.poll() is None:
            return True
        try:
            if (folder / "lock").exists():
                engine.lock(folder, tries=1).close()
            return False
        except rest.Refused:
            return True

    def _command(self, *words: str) -> dict[str, Any]:
        return {"args": [sys.executable, "-P", "-m", "virtual_factory", *words, *self.options],
                "stdin": subprocess.DEVNULL, "stderr": subprocess.STDOUT,
                "env": {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}}

    def list(self) -> dict[str, Any]:
        return {"scenarios": sorted(p.stem for p in self.scenarios.glob("*.json")),
                "runs": sorted((p.name for p in self.runs.iterdir()), reverse=True)[:100]}

    def scenario(self, name: str) -> dict[str, Any]:
        return {"text": self._in(self.scenarios, name, ".json").read_text(encoding="utf-8")}

    def save(self, name: str, text: str) -> None:
        path = self._in(self.scenarios, name, ".json")
        scenario.parse(json.loads(text))
        path.write_text(text, encoding="utf-8")

    def check(self, name: str) -> dict[str, Any]:
        path = self._in(self.scenarios, name, ".json")
        done = subprocess.run(**self._command("check", str(path)), stdout=subprocess.PIPE, text=True, timeout=60)
        return {"said": done.stdout[-LIMIT // 8:], "ok": done.returncode == 0}

    def start(self, name: str | None = None, run: str | None = None) -> dict[str, Any]:
        """A new run of a scenario, or go on with the run of a folder."""
        if run is None:
            plan = self._in(self.scenarios, name, ".json")
            plan.stat()                                     # an error if there is none
            if any(self._alive(p) for p in self.runs.iterdir() if p.name[21:] == name):
                raise ValueError(f"{name} is running; its Sites are taken")
            folder = self.runs / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}-{name}"
            folder.mkdir()
        else:
            folder = self._in(self.runs, run)
            plan = folder / "scenario.json"
            if self._alive(folder) or not plan.is_file():
                raise ValueError(f"{run} is running, or it was refused and has no order to go on with")
        with open(folder / "output.txt", "ab") as output:       # its own session: it outlives this page
            command = self._command("run", str(plan), "--out", str(folder), *self.logs)
            self.started[folder.name] = subprocess.Popen(**command, stdout=output, start_new_session=True,
                                                            creationflags=NEW_GROUP)
        return {"run": folder.name}

    def stop(self, run: str) -> None:
        folder = self._in(self.runs, run)
        if not self._alive(folder):
            raise ValueError(f"{run} does not run")
        (folder / "stop").touch()

    def run(self, name: str) -> dict[str, Any]:
        folder = self._in(self.runs, name)
        alive = self._alive(folder)                         # before the files: they may be of its end
        said = {"name": name, "alive": alive, "said": ""}
        if (folder / "output.txt").exists():
            said["said"] = (folder / "output.txt").read_bytes()[-4000:].decode(errors="replace")
        if not (folder / "scenario.json").exists():
            return said
        seen, report = self.seen(folder), folder / "report.json"
        machine = seen.look()
        judged = json.loads(report.read_text()) if not alive and report.exists() else {}
        if judged.get("lines", seen.lines) != seen.lines:   # it went on after that report
            judged = {}
        return {"run": json.loads((folder / "run.json").read_text()), **judged, **said,
                "equipment": machine.view(time.time() if alive else None)}


def serve(home: Path, credential: Path, ppu_logs: Path | None, port: int) -> int:
    desk, key = Desk(home, credential, ppu_logs), secrets.token_urlsafe(24)

    class Page(BaseHTTPRequestHandler):
        timeout = 10

        def answer(self, status: int, body: bytes, kind: str = "application/json") -> None:
            self.send_response(status)
            for name, value in (("Content-Type", f"{kind}; charset=utf-8"), ("Content-Length", str(len(body))),
                                ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff"),
                                ("Referrer-Policy", "no-referrer"), ("X-Frame-Options", "DENY")):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            post = self.command == "POST"
            origin = self.headers.get("Origin", None if post else here)     # a browser names it in every POST
            if self.headers.get("Host") != here.removeprefix("http://") or origin != here:
                return self.answer(403, b'{"error": "not from this page"}')
            if self.path == "/" and not post:
                return self.answer(200, equipment.page().encode(), "text/html")
            if not hmac.compare_digest(self.headers.get("X-Key", "").encode(), key.encode()):
                return self.answer(403, b'{"error": "wrong key: open the printed address"}')
            try:
                what, _, name = self.path.removeprefix("/api/").partition("/")
                if what not in KNOWN[self.command]:
                    return self.answer(404, b'{"error": "unknown"}')
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 <= size <= LIMIT:
                    raise ValueError("too long")
                given = json.loads(self.rfile.read(size)) if post else {"name": name} if name else {}
                with desk.lock:
                    said = getattr(desk, what)(**given)
                self.answer(200, json.dumps(said).encode())
            except (ValueError, TypeError, OSError, subprocess.SubprocessError) as exc:
                self.answer(400, json.dumps({"error": str(exc)}).encode())

        do_POST = do_GET

        def log_message(self, *_: Any) -> None:
            """Nothing: the page asks once a second."""

    server = ThreadingHTTPServer(("127.0.0.1", port), Page)
    here = f"http://127.0.0.1:{server.server_port}"
    print(f"{here}/#{key}", flush=True)
    with suppress(KeyboardInterrupt):
        server.serve_forever()
    return 0
