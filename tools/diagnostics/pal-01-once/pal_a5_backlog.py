"""PAL-01 E6-T02 (A5) single-variable Gateway backlog switch (disposable diagnostic venv only).

Loaded from pal_a5_backlog.pth only when PAL_A5_GATEWAY_BACKLOG is set, and acts only in the
shared Mock *gateway role* process (``-m plasma_server.mock_fleet_role --role gateway``).

  PAL_A5_GATEWAY_BACKLOG=record  Baseline A: keep the stdlib value (socketserver default 5);
                                 only record the value each listener passes to listen().
  PAL_A5_GATEWAY_BACKLOG=64      Candidate B: ThreadingHTTPServer.request_queue_size = 64 in
                                 this process, then record the same way.

Both arms run the same wrapper, so the only difference is the integer given to listen().
The record (one JSON line per listener) goes to PAL_A5_MARKER_DIR; the harness fails the stack
closed if the recorded value does not match the arm. Nothing in the product tree is changed,
and the setting disappears with the process. listen(n) sizes the kernel accept queue only:
it creates no thread and no connection.
"""
import json
import os
import sys

_APPLIED = False


def apply():
    global _APPLIED
    if _APPLIED:
        return
    argv = sys.argv
    if "--role" not in argv or argv[argv.index("--role") + 1:][:1] != ["gateway"]:
        return
    _APPLIED = True
    mode = os.environ.get("PAL_A5_GATEWAY_BACKLOG", "")
    marker_dir = os.environ.get("PAL_A5_MARKER_DIR")
    import http.server
    import socketserver
    cls = http.server.ThreadingHTTPServer
    if mode == "64":
        cls.request_queue_size = 64
    elif mode != "record":
        raise SystemExit(f"PAL_A5_GATEWAY_BACKLOG must be 'record' or '64', got {mode!r}")
    orig = cls.server_activate

    def server_activate(self):
        orig(self)
        if marker_dir:
            line = json.dumps({"pid": os.getpid(), "arm": mode, "listener": list(self.server_address[:2]),
                               "listen_backlog": self.request_queue_size,
                               "stdlib_default": socketserver.TCPServer.request_queue_size})
            host, port = self.server_address[:2]
            name = f"gateway-listen-{os.getpid()}-{host}-{port}.jsonl"  # one file per listener thread
            with open(os.path.join(marker_dir, name), "w", encoding="ascii") as f:
                f.write(line + "\n")

    cls.server_activate = server_activate
    print(f"PAL01_A5_DIAG gateway arm={mode} request_queue_size={cls.request_queue_size}",
          file=sys.stderr, flush=True)
