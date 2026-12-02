"""Backward-compatible entry point for Fyers authentication.

Use ``python auth_fyers.py`` as the canonical command.
"""
import runpy
from pathlib import Path


if __name__ == "__main__":
    runpy.run_path(str(Path(__file__).with_name("auth_fyers.py")), run_name="__main__")
