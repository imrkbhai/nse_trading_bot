"""
Forex / Crypto Signal Bot  â€”  Port 5003
Run: python forex_main.py
"""
from __future__ import annotations

import logging
import os
import sys

# Force UTF-8 console output (Windows cp1252 can't encode â†’ and â€” characters)
try:
    sys.stdout.reconfigure(encoding='utf-8')
except AttributeError:
    pass

sys.path.insert(0, os.path.dirname(__file__))

from flask import Flask, jsonify, redirect, render_template

from config import Config
from forex.forex_scanner import ForexScanner
from market.global_market import GlobalMarketService

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logger = logging.getLogger(__name__)


def create_app() -> Flask:
    cfg = Config()
    scanner = ForexScanner(cfg)
    scanner.start()
    live = GlobalMarketService(refresh_seconds=cfg.GLOBAL_REFRESH_SECONDS)
    live.start()

    app = Flask(__name__, template_folder="dashboard/templates")
    app.config["SECRET_KEY"] = "forex-scanner-secret"

    @app.route("/")
    def root():
        return redirect("/forex")

    @app.route("/forex")
    def forex():
        return render_template("forex.html", refresh_ms=int(cfg.GLOBAL_REFRESH_SECONDS * 1000))

    @app.route("/api/forex/live")
    def api_live():
        return jsonify(live.snapshot())

    @app.route("/api/forex/prices")
    def api_prices():
        return jsonify(scanner.get_prices())

    @app.route("/api/forex/signals")
    def api_signals():
        return jsonify(scanner.get_signals())

    return app


if __name__ == "__main__":
    port = int(os.getenv("FOREX_WEB_PORT", "5003"))
    app = create_app()
    logger.info(f"Forex dashboard â†’ http://localhost:{port}/forex")
    app.run(host=os.getenv("WEB_HOST", "127.0.0.1"), port=port, debug=False, use_reloader=False)
