"""Run exactly one contract in the selected environment."""

import sys
from pathlib import Path

if __name__ == "__main__":
    root = Path(__file__).resolve().parents[2]
    sys.path[:0] = [str(root / "tests"), str(root / "scripts")]

    from contracts.cli import main

    main()
