"""Size-capped log files: app logs and the Fyers SDK's own fyersApi.log / fyersRequests.log."""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

MAX_BYTES = int(os.getenv("LOG_MAX_MB", "5")) * 1024 * 1024
BACKUPS = int(os.getenv("LOG_BACKUPS", "5"))
LOG_DIR = Path(__file__).resolve().parent / "logs"

_handlers: dict = {}


def rotating_file_handler(path, max_bytes: int = MAX_BYTES, backups: int = BACKUPS) -> RotatingFileHandler:
    """One shared handler per file: Windows cannot rotate a file that a second handler keeps open."""
    key = str(Path(path).resolve())
    handler = _handlers.get(key)
    if handler is None:
        Path(key).parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(key, maxBytes=max_bytes, backupCount=backups, encoding="utf-8", delay=True)
        _handlers[key] = handler
    return handler


class _LoggingProxy:
    """The stdlib ``logging`` module, except FileHandler rotates and writes under logs/."""

    def __getattr__(self, name):
        return getattr(logging, name)

    @staticmethod
    def FileHandler(filename, *args, **kwargs):
        return rotating_file_handler(LOG_DIR / Path(filename).name)


def patch_fyers_sdk_logging() -> None:
    """FyersModel opens fyersApi.log / fyersRequests.log in the working directory with no size limit."""
    import fyers_apiv3.fyersModel as fyers_model
    if not isinstance(fyers_model.logging, _LoggingProxy):
        fyers_model.logging = _LoggingProxy()
