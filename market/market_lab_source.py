"""Load the vendored Market Lab app in-process and start its data workers once."""
import importlib.util
import logging
import sys
import threading
from pathlib import Path

MARKET_LAB_DIR = Path(__file__).resolve().parents[1] / "third_party" / "market-lab"
MARKET_LAB_WEB_DIR = MARKET_LAB_DIR / "web"
_MODULE_NAME = "_nse_trading_bot_market_lab_source"
_LOCK = threading.Lock()
_APP = None
_BOOT_STARTED = False
_BOOT_ERROR = None
_LOGGER = logging.getLogger(__name__)


def _load_app():
    if not MARKET_LAB_DIR.is_dir():
        raise FileNotFoundError(f"Vendored Market Lab directory is missing: {MARKET_LAB_DIR}")

    source_path = MARKET_LAB_DIR / "app.py"
    if str(MARKET_LAB_DIR) not in sys.path:
        sys.path.insert(0, str(MARKET_LAB_DIR))
    spec = importlib.util.spec_from_file_location(_MODULE_NAME, source_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load vendored Market Lab app: {source_path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules[_MODULE_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(_MODULE_NAME, None)
        raise
    return module


def _boot_app(source):
    global _BOOT_ERROR
    try:
        source.boot()
    except Exception as exc:
        _LOGGER.exception("Vendored Market Lab initialization failed")
        with _LOCK:
            _BOOT_ERROR = str(exc)


def start_market_lab_source():
    """Return the vendored app module and launch its existing boot process once."""
    global _APP, _BOOT_STARTED
    with _LOCK:
        if _APP is None:
            _APP = _load_app()
        if not _BOOT_STARTED:
            _BOOT_STARTED = True
            threading.Thread(
                target=_boot_app,
                args=(_APP,),
                daemon=True,
                name="MarketLabBootstrap",
            ).start()
        return _APP


def market_lab_startup_error():
    with _LOCK:
        return _BOOT_ERROR
