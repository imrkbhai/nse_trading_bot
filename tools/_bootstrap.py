"""Lets a script in tools/ run from any folder as ``python tools/<script>.py``.

Puts the project root on sys.path (so ``config``, ``data``, ``fno`` ... import) and makes it the
working directory (so ``.env``, ``db/`` and ``reports/`` resolve as they do for main.py).
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
