"""DPS-01 host-test helper: publish the PPU Operation State gate.

A Bootstrap built in-process starts without its POST monitor, so its gate is
absent (fail-closed, not IDLE). Tests that exercise deployment behaviour
behind the gate publish the state a passed POST would have published.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

SCHEMA = "plasma.ppu.operation-state.v1"


def publish(paths_or_root, state: str = "IDLE") -> Path:
    path = getattr(paths_or_root, "operation_state", None)
    if path is None:
        path = Path(paths_or_root) / "operation-state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    path.write_text(json.dumps({"schema": SCHEMA, "operation_state": state,
                                "reason": "host test", "owner": None,
                                "since_epoch_s": now, "progress_epoch_s": now}),
                    encoding="utf-8")
    return path


def state(paths_or_root) -> str | None:
    path = getattr(paths_or_root, "operation_state", None) or Path(paths_or_root) / "operation-state.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))["operation_state"]
    except (OSError, ValueError, KeyError):
        return None


def passing_post() -> dict:
    return {"schema": "plasma.ppu.post.v1", "result": "PASS", "failed": [],
            "checks": {}, "electrical_safe_off": "NOT_CLAIMED", "host_test": True}


def idle(server):
    """Publish IDLE for an in-process Bootstrap and let its POST pass, as a
    healthy PPU's would after a successful deployment (BOOTING -> IDLE)."""
    server.post_runner = passing_post
    publish(server.bootstrap_paths)
    return server
