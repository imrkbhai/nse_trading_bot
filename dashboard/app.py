"""Flask web dashboard — REST API + SSE for real-time signal streaming."""
from __future__ import annotations

import hmac
import logging
import os
import random
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from flask import Flask, Response, jsonify, request

from shared_state import state

IST = ZoneInfo("Asia/Kolkata")

_DEMO_STOCKS = [
    ("RELIANCE","BUY"),("TCS","BUY"),("INFY","SELL"),("HDFCBANK","BUY"),
    ("ICICIBANK","SELL"),("BAJFINANCE","BUY"),("AXISBANK","SELL"),
    ("WIPRO","BUY"),("TATAMOTORS","BUY"),("SBIN","SELL"),
]

def _make_demo_signal(sym: str, sig: str) -> dict:
    price = round(random.uniform(200, 4000), 2)
    atr   = round(price * 0.012, 2)
    return {
        "time":         datetime.now().isoformat(),
        "symbol":       sym,
        "signal":       sig,
        "price":        price,
        "target":       round(price + (3 * atr if sig=="BUY" else -3 * atr), 2),
        "stop_loss":    round(price - (1.5 * atr if sig=="BUY" else -1.5 * atr), 2),
        "atr_value":    atr,
        "rsi_value":    round(random.uniform(38, 65), 1),
        "volume_ratio": round(random.uniform(1.5, 4.0), 1),
        "confidence":   round(random.uniform(65, 92), 1),
        "source":       "demo",
        "reasons":      random.sample([
            "EMA bullish alignment","MACD bullish crossover",
            "Supertrend bullish","Volume spike 2.4x",
            "20-period breakout","MTF aligned bullish (+2)",
        ], k=random.randint(2,4)),
    }

logger = logging.getLogger(__name__)


def _new_india_market():
    from config import Config
    from data.fyers_client import FyersClient
    from market.heatmap import INDEX_SYMBOLS
    from market.india_market import IndiaMarketService
    from market.nse_india import fetch_nse_live_market_data

    cfg = Config()
    # A token refreshed earlier in this process is only in os.environ, not in
    # the Config class attributes captured at import time.
    token = os.getenv("FYERS_ACCESS_TOKEN") or cfg.FYERS_ACCESS_TOKEN
    svc = IndiaMarketService(
        FyersClient(cfg.FYERS_CLIENT_ID, token),
        refresh_seconds=cfg.MARKET_REFRESH_SECONDS,
        extra_symbols=INDEX_SYMBOLS,
        nse_market_fetch=fetch_nse_live_market_data,
    )
    svc.start()
    return svc


def _new_global_market():
    from config import Config
    from market.global_market import GlobalMarketService

    svc = GlobalMarketService(refresh_seconds=Config().GLOBAL_REFRESH_SECONDS)
    svc.start()
    return svc


def _new_fyers_client():
    from config import Config
    from data.fyers_client import FyersClient

    cfg = Config()
    return FyersClient(cfg.FYERS_CLIENT_ID, os.getenv("FYERS_ACCESS_TOKEN") or cfg.FYERS_ACCESS_TOKEN)


def _is_loopback(addr) -> bool:
    return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


def create_app(india_market=None, global_market=None, chart_data=None, pine_dir=None, option_chain=None,
               store=None, dashboard_token=None, webhook_secret=None, notifier=None,
               market_context=None, candle_fetch=None, history_fetch=None,
               openbb_data=None, heatmap=None, picker=None, market_lab=None, data_lab=None,
               participant_oi=None) -> Flask:
    """Build the dashboard app.

    Market services passed in must already be started; any that are omitted
    are created and started lazily on first use. ``store`` defaults to the
    SignalStore attached to shared_state (None disables history pages).
    ``candle_fetch(symbol, since_date)`` (IST candles for the signal drawer) and
    ``history_fetch(symbol, interval, days)`` (raw candles for AI research)
    default to the Fyers client.
    """
    from config import Config
    from dashboard.pine_store import PineStore

    cfg = Config()
    dashboard_token = cfg.DASHBOARD_TOKEN if dashboard_token is None else dashboard_token
    webhook_secret = cfg.TRADINGVIEW_WEBHOOK_SECRET if webhook_secret is None else webhook_secret

    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024
    services = {"india": india_market, "global": global_market, "chart": chart_data, "chain": option_chain,
                "context": market_context, "openbb": openbb_data, "heatmap": heatmap, "picker": picker,
                "market_lab": market_lab, "data_lab": data_lab, "participant_oi": participant_oi,
                "global_cues": None, "qlib_rank": None}
    services_lock = threading.RLock()
    market_lab_sector_cache = {}
    market_lab_sector_lock = threading.Lock()
    market_lab_swing_cache = {}
    market_lab_swing_lock = threading.Lock()
    market_lab_swing_radar_cache = {}
    pine = PineStore(pine_dir or Path(__file__).resolve().parent.parent / "pine_scripts")

    def _service(name, factory):
        with services_lock:
            if services[name] is None:
                services[name] = factory()
            return services[name]

    def _new_chart_data():
        from market.chart_data import ChartDataService
        india = services["india"]
        return ChartDataService(india.client if india is not None else _new_fyers_client())

    def _new_heatmap(india):
        from market.heatmap import HeatmapService
        return HeatmapService(india.quotes, lambda: india.snapshot().get("market_open", False))

    def _new_picker(india, heat):
        from market.intraday_picker import IntradayPicker
        return IntradayPicker(heat.universe, lambda: india.snapshot().get("market_open", False))

    app.config["SECRET_KEY"] = "nse-scanner-secret"
    # Reload templates from disk on every request so UI edits appear
    # without needing a server restart.
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.auto_reload = True

    # ── Access control ────────────────────────────────────────────────────
    # This computer: full access. Other devices: need DASHBOARD_TOKEN (header
    # X-Dashboard-Token, ?token= or the cookie set by ?token=). Without a token
    # configured they may only read (GET). Webhooks use their own secret.
    def _token_ok() -> bool:
        if not dashboard_token:
            return False
        supplied = (request.headers.get("X-Dashboard-Token") or request.args.get("token")
                    or request.cookies.get("dash_token") or "")
        return hmac.compare_digest(supplied.encode(), dashboard_token.encode())

    @app.before_request
    def _guard():
        if request.path.startswith("/api/webhook/") or _is_loopback(request.remote_addr):
            return None
        if _token_ok():
            return None
        if not dashboard_token and request.method in ("GET", "HEAD", "OPTIONS"):
            return None
        msg = ("Dashboard token required" if dashboard_token
               else "Changes are only allowed from this computer (set DASHBOARD_TOKEN for remote use)")
        if request.path.startswith("/api/"):
            return jsonify({"error": msg}), 403
        return Response(msg, status=403, mimetype="text/plain")

    @app.after_request
    def _remember_token(resp):
        if dashboard_token and request.args.get("token") and _token_ok():
            resp.set_cookie("dash_token", dashboard_token, httponly=True, samesite="Strict",
                            max_age=30 * 24 * 3600)
        return resp

    def _store():
        return store if store is not None else state.store

    from storage.ai_agent_lens_store import AIAgentLensStore
    from storage.watchlist_store import WatchlistStore

    signal_store = _store()
    lens_store = AIAgentLensStore(getattr(signal_store, "path", cfg.SIGNAL_DB_PATH))
    watchlist_store = WatchlistStore(getattr(signal_store, "path", cfg.SIGNAL_DB_PATH))
    app.extensions["ai_agent_lens_store"] = lens_store
    app.extensions["watchlist_store"] = watchlist_store

    # ── Paper trading desk + journal (Charts tab). Simulated fills only; nothing reaches a broker. ──
    from storage.paper_desk_store import PaperDeskStore

    paper_desk = PaperDeskStore(getattr(signal_store, "path", cfg.SIGNAL_DB_PATH),
                                starting_capital=cfg.RISK_CAPITAL)
    app.extensions["paper_desk_store"] = paper_desk
    _DESK_FX_PREFIXES = {"FX", "INDEX", "NYMEX", "COMEX", "ICE"}

    from dashboard.tradingagents import TradingAgentsRunner

    project_root = Path(__file__).resolve().parent.parent

    def _refresh_ta_skill():
        from market.nse_participants import ParticipantOIService
        from market.ta_skill import install_skill
        install_skill(
            project_root,
            cash=lambda: _service("context", _new_context).fii_dii_report(),
            participants=lambda: _service("participant_oi", ParticipantOIService).history(10),
            cues=lambda: _service("global_cues", _new_global_cues).snapshot(),
        )

    tradingagents_runner = TradingAgentsRunner(project_root, before_run=_refresh_ta_skill)
    app.extensions["tradingagents_runner"] = tradingagents_runner

    from market.batch_research import BatchResearchService
    batch_research = BatchResearchService(tradingagents_runner, base_dir=project_root / "db" / "research_batches")

    def _new_qlib_rank():
        from market.qlib_rank import QlibRankService
        return QlibRankService(Path(__file__).resolve().parent.parent)

    def _nifty_close():
        for row in (_service("india", _new_india_market).snapshot().get("indices") or []):
            if row.get("name") == "NIFTY 50":
                return row.get("ltp")
        return None

    def _new_global_cues():
        from market.global_cues import GlobalCuesService
        return GlobalCuesService(nifty_close=_nifty_close)

    def _chart_call(fn):
        from market.chart_data import ChartDataError
        from market.india_market import FyersAuthError
        try:
            return jsonify(fn(_service("chart", _new_chart_data)))
        except (ChartDataError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        except FyersAuthError as exc:
            return jsonify({"error": f"Fyers token rejected ({exc}). Run `python auth_fyers.py` and restart."}), 401
        except Exception as exc:
            logger.warning("Chart data request failed: %s", exc)
            return jsonify({"error": f"Data source error: {exc}"}), 502

    def _int_arg(name):
        value = request.args.get(name)
        return int(float(value)) if value not in (None, "", "undefined", "null") else None

    def _new_option_chain():
        from fno.option_chain import OptionChainService
        from fno.nse_eod import NseEodOptionChain
        return OptionChainService(
            _new_fyers_client().fyers.optionchain,
            fallback=NseEodOptionChain().chain,
        )

    replay_caches: dict = {}
    gap_cache: dict = {}

    # ── Forex / Crypto endpoints ──────────────────────────────────────────
    _forex_scanner: list = []  # holds singleton [ForexScanner] once started
    _forex_lock = threading.Lock()

    # ── Market context (options positioning, FII/DII, regime, pivots) ─────
    def _fyers_client():
        india = services["india"]
        client = getattr(india, "client", None)
        return client if client is not None and hasattr(client, "get_ohlcv") else _new_fyers_client()

    def _new_openbb():
        from data.openbb_provider import OpenBBDataProvider
        return OpenBBDataProvider()

    def _new_context():
        from market.context import FiiDiiStore, MarketContextService
        return MarketContextService(
            chain_service=lambda: _service("chain", _new_option_chain), client=_fyers_client,
            regime_cfg={"adx_trend": cfg.REGIME_ADX_TREND, "adx_range": cfg.REGIME_ADX_RANGE,
                        "vix_high": cfg.REGIME_VIX_HIGH},
            openbb_provider=_service("openbb", _new_openbb) if cfg.OPENBB_ENABLED else None,
            fii_store=FiiDiiStore(Path(cfg.SIGNAL_DB_PATH).parent / "fii_dii_cash.json"))

    from dashboard.ai_research import AIResearchRunner

    def _research_history(symbol, interval, days):
        if history_fetch is not None:
            return history_fetch(symbol, interval, days)
        return _fyers_client().get_ohlcv(symbol, interval, days=days)

    research_runner = AIResearchRunner(
        _research_history,
        Path(__file__).resolve().parent.parent,
    )
    app.extensions["ai_research_runner"] = research_runner


    from types import SimpleNamespace

    from dashboard.routes import charts, fno, forex, market, paper, research, signals

    ctx = SimpleNamespace(**locals())
    for area in (charts, fno, forex, market, paper, research, signals):
        area.register(app, ctx)

    return app


_EXPORT_FIELDS = ("id", "time", "source", "symbol", "side", "signal_type", "entry", "target", "stop_loss",
                  "confidence", "status", "outcome", "exit_price", "exit_time", "pnl_pts", "r_multiple")
