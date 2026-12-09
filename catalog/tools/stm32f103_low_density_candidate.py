"""Host-only entry point for the shared low-density evidence validator."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "software/python")]
from catalog.qualification.stm32f103_low_density_candidate import audit_candidate

if __name__ == "__main__":
    import json
    print(json.dumps(audit_candidate(), indent=2, sort_keys=True))
