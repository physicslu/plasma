"""PLASMA Virtual Factory: plays the MES and the loading machine around a real
Controller with Mock PPUs. A tool of its own; the Controller does not know it.

It uses the public REST API with a machine credential, through the client of
``plasmactl``, and nothing of the Manager. The machine can speak Modbus TCP instead.
It never makes a PASS.
"""
import sys
from pathlib import Path

__version__ = "0.5.0"

try:
    import plasma_cli  # noqa: F401
except ImportError:         # started from a source tree without an installed plasmactl
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "utilities/plasmactl/src"))
