"""Module entrypoint for `python -m voicekit`."""

import sys

from voicekit.cli import main

if __name__ == "__main__":
    sys.exit(main())
