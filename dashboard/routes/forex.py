"""Forex, gold and crypto pages and APIs.

Registered by dashboard.app.create_app; shared helpers arrive through ``ctx``.
"""
from __future__ import annotations

from flask import jsonify, render_template

from dashboard.app import _new_global_market, logger


def register(app, ctx):
    _forex_lock = ctx._forex_lock
    _forex_scanner = ctx._forex_scanner
    _service = ctx._service

    @app.route("/forex")
    def forex():
        from config import Config
        return render_template("forex.html", refresh_ms=int(Config().GLOBAL_REFRESH_SECONDS * 1000))

    @app.route("/api/forex/live")
    def api_forex_live():
        return jsonify(_service("global", _new_global_market).snapshot())

    def _get_forex_scanner():
        with _forex_lock:
            if not _forex_scanner:
                try:
                    from config import Config
                    from forex.forex_scanner import ForexScanner
                    fs = ForexScanner(Config())
                    fs.start()
                    _forex_scanner.append(fs)
                    logger.info("ForexScanner started from dashboard app")
                except Exception as exc:
                    logger.warning("Could not start ForexScanner: %s", exc)
                    return None
        return _forex_scanner[0] if _forex_scanner else None

    @app.route("/api/forex/prices")
    def api_forex_prices():
        fs = _get_forex_scanner()
        return jsonify(fs.get_prices() if fs else [])

    @app.route("/api/forex/signals")
    def api_forex_signals():
        fs = _get_forex_scanner()
        return jsonify(fs.get_signals() if fs else [])
