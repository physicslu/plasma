"""Preserve the installed module command-line entry point."""
from . import main

if __name__ == "__main__":
    raise SystemExit(main())
