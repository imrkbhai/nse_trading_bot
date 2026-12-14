"""
FNO Options Trading Bot
========================
Entry point for NIFTY CE / PE options signal scanner.

Usage:
    python fno_main.py

Requirements in .env:
    FYERS_CLIENT_ID       = BKTFUBBSCJ-100
    FYERS_ACCESS_TOKEN    = <today's token from auth_fyers.py>
    FNO_CE_SYMBOL         = NSE:NIFTY27JUN2624000CE
    FNO_PE_SYMBOL         = NSE:NIFTY27JUN2624000PE
    FNO_SPOT_SYMBOL       = NSE:NIFTY50-INDEX

Optional .env overrides:
    FNO_TARGET_TYPE       = Points        # Points | Percentage | ATR
    FNO_TARGET1_PTS       = 30
    FNO_TARGET2_PTS       = 50
    FNO_STRADDLE_ENTRY_HOUR = 9
    FNO_STRADDLE_ENTRY_MIN  = 20
    FNO_STRADDLE_SL_PCT   = 15.0
    FNO_WEB_PORT          = 5001

Dashboard: http://localhost:5001
"""
import logging
import os
import signal
import sys
import threading
from datetime import datetime

# Force UTF-8 console output (Windows cp1252 can't encode â†’ and â€” characters)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except AttributeError:
    pass

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# â”€â”€ must run from project root â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from config import Config
from fno.fno_scanner import FNOScanner
from dashboard.app import create_app
from shared_state import state, fno_signals_file
from fyers_token_manager import ensure_fyers_token
from logging_setup import rotating_file_handler

# â”€â”€ Logging â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s â€” %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        rotating_file_handler(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fno_scanner.log")),
    ],
)
logger = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")
MARKET_OPEN_HOUR  = 9
MARKET_OPEN_MIN   = 15
MARKET_CLOSE_HOUR = 15
MARKET_CLOSE_MIN  = 30


def is_market_open() -> bool:
    now = datetime.now(IST)
    if now.weekday() >= 5:
        return False
    ot = now.replace(hour=MARKET_OPEN_HOUR,  minute=MARKET_OPEN_MIN,  second=0, microsecond=0)
    ct = now.replace(hour=MARKET_CLOSE_HOUR, minute=MARKET_CLOSE_MIN, second=0, microsecond=0)
    return ot <= now <= ct


def scheduled_scan(scanner: FNOScanner):
    if not is_market_open():
        logger.info("Market closed â€” skipping FNO scan")
        return
    scanner.run_cycle()


def run_web(port: int):
    from flask import redirect
    app = create_app()

    # Override equity root â†’ redirect to FNO dashboard
    app.view_functions["index"] = lambda: redirect("/fno")

    logger.info(f"FNO Dashboard â†’ http://localhost:{port}/fno")
    app.run(host=os.getenv("WEB_HOST", "127.0.0.1"), port=port, debug=False, use_reloader=False)


def main():
    cfg = Config()

    # Validate FNO symbols
    if not getattr(cfg, "FNO_CE_SYMBOL", None):
        logger.critical("FNO_CE_SYMBOL not set in .env â€” exiting")
        sys.exit(1)
    if not getattr(cfg, "FNO_PE_SYMBOL", None):
        logger.critical("FNO_PE_SYMBOL not set in .env â€” exiting")
        sys.exit(1)
    if not getattr(cfg, "FNO_SPOT_SYMBOL", None):
        logger.critical("FNO_SPOT_SYMBOL not set in .env â€” exiting")
        sys.exit(1)
    if not cfg.FYERS_ACCESS_TOKEN:
        logger.critical("FYERS_ACCESS_TOKEN not set â€” run auth_fyers.py first")
        sys.exit(1)

    if not ensure_fyers_token(cfg, interactive=True):
        logger.critical("FYERS token refresh failed â€” exiting")
        sys.exit(1)

    logger.info(f"FNO Bot starting")
    logger.info(f"  CE    : {cfg.FNO_CE_SYMBOL}")
    logger.info(f"  PE    : {cfg.FNO_PE_SYMBOL}")
    logger.info(f"  Spot  : {cfg.FNO_SPOT_SYMBOL}")
    logger.info(f"  Target: {getattr(cfg, 'FNO_TARGET_TYPE', 'Points')}")

    scanner = FNOScanner(cfg)
    state.scanner = scanner

    # Persist signals to disk so they survive restarts and can be reconstructed
    # by the replay tool (tools/fno_replay_today.py).
    state.enable_persistence(fno_signals_file())

    # Same SQLite history as main.py, so FNO outcomes show on /performance.
    from storage.signal_store import SignalStore
    db_path = cfg.SIGNAL_DB_PATH if os.path.isabs(cfg.SIGNAL_DB_PATH) else os.path.join(
        os.path.dirname(os.path.abspath(__file__)), cfg.SIGNAL_DB_PATH)
    state.attach_store(SignalStore(db_path))
    state.store.import_json_files([fno_signals_file()])

    # Add fno_status to shared_state for dashboard
    if not hasattr(state, "fno_status"):
        state.fno_status = {}

    # Web dashboard
    fno_port = int(os.getenv("FNO_WEB_PORT", "5001"))
    web_thread = threading.Thread(
        target=run_web, args=(fno_port,), daemon=True, name="FNO-Dashboard"
    )
    web_thread.start()

    # Initial scan (runs even outside market hours for testing)
    logger.info("Running initial scanâ€¦")
    scanner.run_cycle()

    # Scheduler: every 5 min during market hours
    scheduler = BackgroundScheduler(timezone=IST)
    scheduler.add_job(
        scheduled_scan,
        trigger=CronTrigger(
            minute="*/5",
            hour=f"{MARKET_OPEN_HOUR}-{MARKET_CLOSE_HOUR}",
            day_of_week="mon-fri",
            timezone=IST,
        ),
        args=[scanner],
        id="fno_scan",
        name="FNO Scanner",
        misfire_grace_time=60,
    )

    def _shutdown(sig, frame):
        logger.info("FNO bot shutting downâ€¦")
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    scheduler.start()
    logger.info(
        f"FNO Scheduler running â€” Mon-Fri "
        f"{MARKET_OPEN_HOUR}:{MARKET_OPEN_MIN:02d}â€“"
        f"{MARKET_CLOSE_HOUR}:{MARKET_CLOSE_MIN:02d} IST, every 5 min"
    )

    web_thread.join()


if __name__ == "__main__":
    main()
