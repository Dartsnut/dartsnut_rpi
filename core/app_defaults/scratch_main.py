"""Firmware-owned entry point for an installed Scratch app."""

import os
import sys


if __name__ == "__main__":
    os.execv(sys.executable, [sys.executable, "-I", "-m", "pydartsnut_scratch", *sys.argv[1:]])
