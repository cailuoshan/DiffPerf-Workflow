"""Allow running DiffPerf via `python -m diffperf`."""

import sys
from diffperf.cli import main

if __name__ == "__main__":
    sys.exit(main())
