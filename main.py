"""
Entry point — runs the NSE scanner + local web dashboard.

Usage:
    python main.py

Make sure you have:
  1. Filled in .env with your Fyers and Telegram credentials.
  2. Run `python auth_fyers.py` to get today's access token.
  3. Installed dependencies: pip install -r requirements.txt

Dashboard: http://localhost:5000
"""
import logging
import os
import signal
import sys
import threading
from datetime import datetime
from pathlib import Path

# Force UTF-8 console output (Windows cp1252 can't encode → and — characters)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except AttributeError:
    pass

import pytz
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from config import Config
from scanner import NSEScanner
from fno.fno_scanner import FNOScanner
from bot_runner import CombinedScanner
from dashboard.app import create_app
from data.fyers_client import FyersClient
from market.heatmap import INDEX_SYMBOLS as HEATMAP_INDEX_SYMBOLS
from market.india_market import IndiaMarketService
from market.nse_india import fetch_nse_live_market_data
from fyers_token_manager import ensure_fyers_token
from logging_setup import rotating_file_handler

# ── Logging setup ─────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        rotating_file_handler(Path(__file__).with_name("scanner.log")),
    ],
)
logger = logging.getLogger(__name__)

IST = pytz.timezone("Asia/Kolkata")

MARKET_OPEN_HOUR = 9
MARKET_OPEN_MIN = 20
MARKET_CLOSE_HOUR = 15
MARKET_CLOSE_MIN = 25


def is_market_open() -> bool:
    from market.holidays import is_trading_day

    now = datetime.now(IST)
    if not is_trading_day(now.date()):  # weekends + NSE holidays
        return False
    open_t = now.replace(hour=MARKET_OPEN_HOUR, minute=MARKET_OPEN_MIN, second=0, microsecond=0)
    close_t = now.replace(hour=MARKET_CLOSE_HOUR, minute=MARKET_CLOSE_MIN, second=0, microsecond=0)
    return open_t <= now <= close_t


def scheduled_scan(scanner: CombinedScanner):
    if not is_market_open():
        from market.holidays import holiday_name
        holiday = holiday_name(datetime.now(IST).date())
        logger.info(f"Market closed{f' (holiday: {holiday})' if holiday else ''} — skipping scan")
        return
    try:
        scanner.run_cycle()
    except Exception as exc:
        logger.error(f"Unhandled error in scan cycle: {exc}", exc_info=True)


def setup_signal_history(cfg: Config, client: FyersClient):
    """SQLite signal history + outcome tracker (shared with the dashboard via shared_state)."""
    from pathlib import Path

    from performance.tracker import OutcomeTracker, fyers_fetcher
    from shared_state import state
    from storage.signal_store import SignalStore

    db_path = Path(cfg.SIGNAL_DB_PATH)
    if not db_path.is_absolute():
        db_path = Path(__file__).resolve().parent / db_path
    store = SignalStore(db_path)
    history_dir = Path(__file__).resolve().parent / "signal_history"
    imported = store.import_json_files(sorted(history_dir.glob("*.json")))
    if imported:
        logger.info(f"Imported {imported} signal(s) from {history_dir} into {db_path}")
    state.attach_store(store)
    tracker = OutcomeTracker(store, fyers_fetcher(client))
    state.tracker = tracker
    logger.info(f"Signal history → {db_path}")
    return tracker


def run_web(cfg: Config, india_market: IndiaMarketService, market_context=None):
    app = create_app(india_market=india_market, market_context=market_context)
    if cfg.WEB_HOST not in ("127.0.0.1", "localhost", "::1") and not cfg.DASHBOARD_TOKEN:
        logger.warning("Dashboard is reachable from your network without a DASHBOARD_TOKEN — "
                       "remote devices can view it but not change anything. Set DASHBOARD_TOKEN for full remote use.")
    logger.info(f"Dashboard → http://{cfg.WEB_HOST}:{cfg.WEB_PORT}")
    app.run(host=cfg.WEB_HOST, port=cfg.WEB_PORT, debug=False, use_reloader=False)


def _single_instance_lock(path: Path = Path(__file__).with_name(".bot.lock")):
    """Hold an OS file lock for the process lifetime; None if another main.py already holds it."""
    handle = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


def main():
    # A second copy would double Fyers API usage and silently share port 5000 on Windows.
    lock = _single_instance_lock()
    if lock is None:
        logger.critical("Another main.py is already running — stop it first (Ctrl+C in its terminal).")
        sys.exit(1)

    cfg = Config()
    try:
        cfg.validate()
    except EnvironmentError as exc:
        logger.critical(str(exc))
        sys.exit(1)

    if not ensure_fyers_token(cfg, interactive="--no-prompt" not in sys.argv):
        logger.critical("FYERS token refresh failed — exiting")
        if "--no-prompt" in sys.argv:
            from alerts.telegram_notifier import TelegramNotifier
            TelegramNotifier(cfg.TELEGRAM_BOT_TOKEN, cfg.TELEGRAM_CHAT_ID).notify_text(
                "🔴 Bot could not start: Fyers token expired and auto-refresh failed. "
                "Run `python auth_fyers.py`.")
        sys.exit(1)

    # This runner is deliberately signals-only even if the local .env enables
    # AUTO_TRADE_ENABLED for another workflow.
    cfg.AUTO_TRADE_ENABLED = False
    logger.info("Execution mode: SIGNALS ONLY — live order placement is disabled")

    equity_scanner = None
    if cfg.EQUITY_SCANNER_ENABLED:
        equity_scanner = NSEScanner(cfg)
        equity_scanner.initialize()
    else:
        logger.info("Equity scanner off (EQUITY_SCANNER_ENABLED=false) — saves Fyers API requests")
    options_scanner = FNOScanner(cfg)
    scanner = CombinedScanner(equity_scanner, options_scanner)

    # Expose both scanners to the dashboard's immediate-scan endpoint.
    from shared_state import state as _state
    _state.scanner = scanner

    # Live India market page (/market) uses the token validated above.
    india_market = IndiaMarketService(
        FyersClient(cfg.FYERS_CLIENT_ID, cfg.FYERS_ACCESS_TOKEN),
        refresh_seconds=cfg.MARKET_REFRESH_SECONDS,
        extra_symbols=HEATMAP_INDEX_SYMBOLS,
        nse_market_fetch=fetch_nse_live_market_data,
    )
    india_market.start()

    tracker = setup_signal_history(cfg, india_market.client)
    threading.Thread(target=tracker.run, daemon=True, name="tracker-startup").start()

    paper = None
    if cfg.PAPER_ENABLED:
        from paper.trader import PaperTrader, RiskLimits
        from shared_state import state as _paper_state
        paper = PaperTrader(_paper_state.store, RiskLimits.from_config(cfg),
                            context_fn=lambda: _paper_state.market_context)
        _paper_state.paper = paper
        threading.Thread(target=paper.sync, daemon=True, name="paper-startup").start()
        logger.info(f"Paper trading ON — risk ₹{paper.limits.risk_budget:,.0f}/trade, "
                    f"max {cfg.MAX_OPEN_TRADES} open, daily loss limit ₹{paper.limits.daily_loss_limit:,.0f}")

    # Market context (PCR / max pain / FII-DII / regime) shared by the dashboard and
    # the scanner's regime filter (India VIX).
    from fno.option_chain import OptionChainService
    from market.context import FiiDiiStore, MarketContextService
    chain_service = OptionChainService(india_market.client.fyers.optionchain)
    market_context = MarketContextService(
        chain_service=lambda: chain_service, client=lambda: india_market.client,
        regime_cfg={"adx_trend": cfg.REGIME_ADX_TREND, "adx_range": cfg.REGIME_ADX_RANGE,
                    "vix_high": cfg.REGIME_VIX_HIGH},
        fii_store=FiiDiiStore(Path(cfg.SIGNAL_DB_PATH).parent / "fii_dii_cash.json"))

    def refresh_context():
        from shared_state import state as _st
        try:
            _st.market_context = market_context.snapshot()
        except Exception as exc:
            logger.warning(f"Market context refresh failed: {exc}")

    threading.Thread(target=refresh_context, daemon=True, name="context-startup").start()

    def ensure_fii_dii(startup: bool = False):
        """Download the FII/DII cash report only when the saved one is not the latest published session."""
        try:
            res = market_context.ensure_latest_fii_dii()
        except Exception as exc:
            logger.warning(f"FII/DII check failed: {exc}")
            return
        fmt = lambda d: d.strftime("%d-%b-%Y") if d else "none"
        if res["status"] == "updated":
            logger.info(f"FII/DII report downloaded: {fmt(res['saved'])} (latest)")
        elif res["status"] == "stale":
            logger.warning(f"FII/DII report is {fmt(res['saved'])}, latest is {fmt(res['expected'])}: "
                           f"{res['error']}. Retrying every 15 min.")
        elif startup:
            logger.info(f"FII/DII report is up to date ({fmt(res['saved'])})")

    threading.Thread(target=ensure_fii_dii, kwargs={"startup": True}, daemon=True, name="fii-dii-startup").start()

    # Telegram reminder before / when the Fyers token expires.
    import os
    from alerts.telegram_notifier import TelegramNotifier
    from fyers_token_manager import AutoRefresher, TokenReminder, token_status, validate_fyers_token
    notifier = TelegramNotifier(cfg.TELEGRAM_BOT_TOKEN, cfg.TELEGRAM_CHAT_ID)
    auto_refresher = AutoRefresher(cfg, notifier.notify_text)
    reminder = TokenReminder(
        notify=notifier.notify_text,
        get_token=lambda: os.getenv("FYERS_ACCESS_TOKEN") or cfg.FYERS_ACCESS_TOKEN,
        validate=lambda t: validate_fyers_token(cfg.FYERS_CLIENT_ID, t),
        warn_hours=cfg.TOKEN_WARN_HOURS,
    )
    exp = token_status(os.getenv("FYERS_ACCESS_TOKEN") or cfg.FYERS_ACCESS_TOKEN)
    if exp["expires_at"]:
        logger.info(f"Fyers token valid for {exp['hours_left']:.1f} h (expires {exp['expires_at']})")

    # ── Web dashboard in background thread ───────────────────────────────────
    from market.order_flow import recorder_enabled
    if recorder_enabled(cfg.ORDERFLOW_ENABLED):
        from market.order_flow import get_recorder
        get_recorder().start()
        logger.info("Order flow recorder on for %s futures (switch it off on the Order Flow page)", cfg.ORDERFLOW_UNDERLYINGS)

    web_thread = threading.Thread(
        target=run_web, args=(cfg, india_market, market_context), daemon=True, name="WebDashboard"
    )
    web_thread.start()

    # ── Scanner scheduler ─────────────────────────────────────────────────────
    # Run once immediately on startup
    scheduled_scan(scanner)

    # Then schedule repeating scans
    scheduler = BackgroundScheduler(timezone=IST)
    scheduler.add_job(
        scheduled_scan,
        trigger=CronTrigger(
            minute=f"*/{cfg.SCAN_INTERVAL_MINUTES}",
            hour=f"{MARKET_OPEN_HOUR}-{MARKET_CLOSE_HOUR}",
            day_of_week="mon-fri",
            timezone=IST,
        ),
        args=[scanner],
        id="nse_scan",
        name="NSE Scanner",
        misfire_grace_time=60,
    )
    # Resolve open signals during the session, then once after the close (expiries).
    scheduler.add_job(
        tracker.run,
        trigger=CronTrigger(minute=f"*/{max(1, cfg.OUTCOME_TRACK_MINUTES)}", hour="9-15",
                            day_of_week="mon-fri", timezone=IST),
        id="outcome_tracker", name="Outcome tracker", misfire_grace_time=120, max_instances=1,
    )
    scheduler.add_job(
        tracker.run,
        trigger=CronTrigger(hour=15, minute=40, day_of_week="mon-fri", timezone=IST),
        id="outcome_tracker_eod", name="Outcome tracker (EOD)", misfire_grace_time=3600,
    )
    if paper is not None:
        scheduler.add_job(
            paper.sync,
            trigger=CronTrigger(minute="*", hour="9-15", day_of_week="mon-fri", timezone=IST),
            id="paper_sync", name="Paper trader", misfire_grace_time=60, max_instances=1,
        )
        scheduler.add_job(
            paper.sync,
            trigger=CronTrigger(hour=15, minute=45, day_of_week="mon-fri", timezone=IST),
            id="paper_sync_eod", name="Paper trader (EOD)", misfire_grace_time=3600,
        )
    scheduler.add_job(
        refresh_context,
        trigger=CronTrigger(minute="*/5", hour="9-15", day_of_week="mon-fri", timezone=IST),
        id="market_context", name="Market context", misfire_grace_time=120, max_instances=1,
    )
    # NSE posts the provisional FII/DII cash figures in the evening. Every 15 minutes, download the report if
    # the saved one is not the latest published session (no request while it is current), so a missed or
    # failed download is retried until it succeeds and the FII/DII page keeps the last report meanwhile.
    scheduler.add_job(
        ensure_fii_dii,
        trigger=CronTrigger(minute="*/15", timezone=IST),
        id="fii_dii_download", name="FII/DII cash report", misfire_grace_time=300, max_instances=1,
    )
    # Renew the token after Fyers' 06:30 expiry (every day: weekend logins keep Monday ready), then remind
    # only if that failed.
    scheduler.add_job(
        auto_refresher.run,
        trigger=CronTrigger(minute=5, hour="6-21", timezone=IST),
        id="token_auto_refresh", name="Fyers token auto-refresh", misfire_grace_time=600, max_instances=1,
    )
    scheduler.add_job(
        reminder.check,
        trigger=CronTrigger(minute=15, hour="7-21", day_of_week="mon-fri", timezone=IST),
        id="token_reminder", name="Fyers token reminder", misfire_grace_time=600, max_instances=1,
    )

    def _shutdown(sig, frame):
        logger.info("Shutting down scheduler…")
        scheduler.shutdown(wait=False)
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    logger.info(
        f"Scheduler running — scan every {cfg.SCAN_INTERVAL_MINUTES} min "
        f"(Mon-Fri {MARKET_OPEN_HOUR}:{MARKET_OPEN_MIN:02d}–"
        f"{MARKET_CLOSE_HOUR}:{MARKET_CLOSE_MIN:02d} IST)"
    )
    scheduler.start()

    # Keep main thread alive (web_thread is daemon, scheduler is background)
    web_thread.join()


if __name__ == "__main__":
    main()
