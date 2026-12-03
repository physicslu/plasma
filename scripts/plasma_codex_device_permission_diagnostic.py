#!/usr/bin/env python3
"""Fixed legacy entrypoint for the same-checkout engineering implementation."""
from pathlib import Path as _Path

_canonical = _Path(__file__).resolve().parents[1] / "tools/engineering/diagnostics/plasma_codex_device_permission_diagnostic.py"
__file__ = str(_canonical)
exec(compile(_canonical.read_bytes(), __file__, "exec"))
