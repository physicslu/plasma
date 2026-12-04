"""Protected SPI entry; reuse existing native Site admission without MMIO."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from plasma_iic_site_admission import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], protocol="spi"))
