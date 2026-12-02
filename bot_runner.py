"""Coordinate the equity and NIFTY options scanners as one scheduled cycle."""
from __future__ import annotations

import logging
import threading
from typing import Optional, Protocol

from shared_state import state

logger = logging.getLogger(__name__)


class Scanner(Protocol):
    def run_cycle(self) -> None: ...


class CombinedScanner:
    def __init__(self, equity_scanner: Optional[Scanner], options_scanner: Scanner):
        self._scanners = tuple((name, s) for name, s in (
            ("equity", equity_scanner),
            ("NIFTY options", options_scanner),
        ) if s is not None)
        self._cycle_lock = threading.Lock()

    def run_cycle(self) -> None:
        if not self._cycle_lock.acquire(blocking=False):
            raise RuntimeError("A combined scan cycle is already running")

        failures = []
        state.set_running(True)
        try:
            for index, (name, scanner) in enumerate(self._scanners):
                try:
                    scanner.run_cycle()
                except Exception as exc:
                    logger.exception("%s scan cycle failed", name)
                    failures.append((name, exc))
                finally:
                    if index < len(self._scanners) - 1:
                        state.set_running(True)

            if failures:
                names = ", ".join(name for name, _ in failures)
                raise RuntimeError(f"Combined scan failed for: {names}") from failures[0][1]
        finally:
            state.set_running(False)
            self._cycle_lock.release()
