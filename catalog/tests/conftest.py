"""Research Catalog tests: the repository root makes the ``catalog`` research
package importable beside the installed Product distribution."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (Path(__file__).resolve().parent, ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
