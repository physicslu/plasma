#!/usr/bin/env python3
"""Compatibility entrypoint for the fixed, same-checkout engineering tool."""
from pathlib import Path as _Path

_canonical = _Path(__file__).resolve().parents[1] / "tools/engineering/experiments/plasma_path3_session_resume_probe.py"
# Keep imported symbols, argv, __name__ and exit status; works with -I -S.
exec(compile(_canonical.read_bytes(), str(_canonical), "exec"))
