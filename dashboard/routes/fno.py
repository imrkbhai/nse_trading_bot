"""F&O option chain, analytics, payoff, replay, gap and Kronos forecast.

Registered by dashboard.app.create_app; shared helpers arrive through ``ctx``.
"""
from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta
from flask import jsonify, render_template, request
from shared_state import state

import dashboard.app as dashboard_app
from dashboard.app import IST, logger


def register(app, ctx):
    _fyers_client = ctx._fyers_client
    _new_option_chain = ctx._new_option_chain
    _service = ctx._service
    gap_cache = ctx.gap_cache
    replay_caches = ctx.replay_caches

    @app.route("/fno")
    def fno():
        return render_template("fno.html")

    @app.route("/api/fno/status")
    def api_fno_status():
        return jsonify({"status": getattr(state, "fno_status", {})})

    @app.route("/api/fno/chain")
    def api_fno_chain():
        from fno.option_analytics import oi_directional_signal
        from fno.option_chain import DISPLAY_STRIKES, OptionChainError
        expiry = request.args.get("expiry", "")
        if expiry and not expiry.isdigit():
            return jsonify({"error": "expiry must be a Fyers expiry timestamp"}), 400
        window = min(max(request.args.get("window", DISPLAY_STRIKES, type=int), 1), 10)
        try:
            chain = dict(_service("chain", _new_option_chain).chain(expiry, window))
            chain["oi_signal"] = oi_directional_signal(chain)
            return jsonify(chain)
        except OptionChainError as exc:
            return jsonify({"error": str(exc)}), 502
        except Exception as exc:
            logger.warning("Option chain fetch failed: %s", exc)
            return jsonify({"error": f"Option chain unavailable: {exc}"}), 502

    @app.route("/api/fno/analytics")
    def api_fno_analytics():
        from fno.option_analytics import RISK_FREE_RATE, STRATEGY_TEMPLATES, summarize_chain
        from fno.option_chain import OptionChainError, SPOT_SYMBOL

        expiry = request.args.get("expiry", "")
        if expiry and not expiry.isdigit():
            return jsonify({"error": "expiry must be a Fyers expiry timestamp"}), 400
        try:
            rate = float(request.args.get("risk_free_rate", RISK_FREE_RATE * 100))
        except ValueError:
            return jsonify({"error": "risk_free_rate must be a number"}), 400
        if not math.isfinite(rate) or not 0 <= rate <= 25:
            return jsonify({"error": "risk_free_rate must be between 0 and 25 percent"}), 400

        try:
            chain = _service("chain", _new_option_chain).chain(expiry)
        except OptionChainError as exc:
            return jsonify({"error": str(exc)}), 502

        history_cache = app.config.setdefault("_FNO_HV_CACHE", {})
        history_item = history_cache.get(SPOT_SYMBOL)
        if history_item and time.monotonic() - history_item[0] < 300:
            closes, history_error = history_item[1], history_item[2]
        else:
            closes = []
            history_error = None
            try:
                now = datetime.now(IST)
                history = _fyers_client().fyers.history(data={
                    "symbol": SPOT_SYMBOL,
                    "resolution": "D",
                    "date_format": "1",
                    "range_from": (now.date() - timedelta(days=120)).isoformat(),
                    "range_to": now.date().isoformat(),
                    "cont_flag": "1",
                })
                if history.get("s") != "ok":
                    raise RuntimeError(history.get("message") or "Fyers daily history unavailable")
                candles = sorted(history.get("candles") or [], key=lambda candle: candle[0])
                closes = [float(candle[4]) for candle in candles if len(candle) >= 5 and candle[4] is not None]
            except Exception as exc:
                history_error = str(exc)
            history_cache[SPOT_SYMBOL] = (time.monotonic(), closes, history_error)

        selected_expiry = chain.get("selected_expiry") or expiry or (
            chain.get("expiries") or [{}]
        )[0].get("ts", "")
        try:
            result = summarize_chain(chain, selected_expiry, closes, rate / 100)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            logger.warning("Could not calculate FNO analytics: %s", exc)
            return jsonify({"error": f"Option analytics unavailable: {exc}"}), 502
        result.update({
            "source": chain.get("source", "fyers"),
            "source_label": chain.get("source_label", "Fyers live"),
            "updated": chain.get("updated"),
            "data_date": chain.get("data_date"),
            "data_note": chain.get("data_note"),
            "historical_volatility_error": history_error,
            "strategy_templates": STRATEGY_TEMPLATES,
        })
        return jsonify(result)

    @app.route("/api/fno/payoff")
    def api_fno_payoff():
        from fno.option_analytics import RISK_FREE_RATE, strategy_payoff
        from fno.option_chain import OptionChainError

        expiry = request.args.get("expiry", "")
        strategy = request.args.get("strategy", "")
        try:
            units = int(request.args.get("units", "1"))
        except ValueError:
            return jsonify({"error": "units must be an integer from 1 to 10000"}), 400
        try:
            rate = float(request.args.get("risk_free_rate", RISK_FREE_RATE * 100))
        except ValueError:
            return jsonify({"error": "risk_free_rate must be a number"}), 400
        if not strategy:
            return jsonify({"error": "strategy is required"}), 400
        if expiry and not expiry.isdigit():
            return jsonify({"error": "expiry must be a Fyers expiry timestamp"}), 400
        if not 1 <= units <= 10000:
            return jsonify({"error": "units must be between 1 and 10000"}), 400
        if not math.isfinite(rate) or not 0 <= rate <= 25:
            return jsonify({"error": "risk_free_rate must be between 0 and 25 percent"}), 400
        try:
            chain_service = _service("chain", _new_option_chain)
            chain = chain_service.chain(expiry, 10)
            far_chain = None
            if strategy in {"calendar_spread", "double_diagonal"}:
                available = sorted(
                    (item for item in chain.get("expiries", []) if item.get("ts") and item["ts"].isdigit()),
                    key=lambda item: int(item["ts"]),
                )
                selected = chain.get("selected_expiry") or expiry or (available[0]["ts"] if available else "")
                next_expiry = next(
                    (item["ts"] for item in available if selected and int(item["ts"]) > int(selected)),
                    None,
                )
                if next_expiry:
                    far_chain = chain_service.chain(next_expiry, 10)
            result = strategy_payoff(chain, strategy, units, far_chain, rate / 100)
            result.update({
                "source_label": chain.get("source_label", "Fyers live"),
                "updated": chain.get("updated"),
                "data_date": chain.get("data_date"),
                "data_note": chain.get("data_note"),
                "model_note": (
                    "Calendar and diagonal far-expiry values at the selected expiry are "
                    "Black-Scholes estimates; fees, slippage and margin are excluded."
                ) if strategy in {"calendar_spread", "double_diagonal"} else None,
            })
            return jsonify(result)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except OptionChainError as exc:
            return jsonify({"error": str(exc)}), 502
        except Exception as exc:
            logger.warning("FNO payoff calculation failed: %s", exc)
            return jsonify({"error": f"Payoff calculation unavailable: {exc}"}), 502

    @app.route("/api/fno/option-chart")
    def api_fno_option_chart():
        from fno.option_chain import OptionChainError
        from market.india_market import FyersAuthError, _raise_for_error

        symbol = request.args.get("symbol", "").upper()
        expiry = request.args.get("expiry", "")
        resolution = request.args.get("resolution", "5")
        option_pattern = r"NSE:NIFTY\d{2}(?:[1-9OND]\d{2}|(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC))\d+(?:CE|PE)"
        if not re.fullmatch(option_pattern, symbol):
            return jsonify({"error": "Select a valid NIFTY option contract"}), 400
        if expiry and not expiry.isdigit():
            return jsonify({"error": "expiry must be a Fyers expiry timestamp"}), 400
        if resolution not in {"1", "3", "5", "15"}:
            return jsonify({"error": "resolution must be 1, 3, 5, or 15 minutes"}), 400

        try:
            chain = _service("chain", _new_option_chain).chain(expiry, 10)
            contracts = {
                leg.get("symbol")
                for row in chain.get("rows", [])
                for leg in (row.get("ce"), row.get("pe"))
                if leg
            }
            if symbol not in contracts:
                return jsonify({"error": "Option contract is not in the selected expiry chain"}), 400

            now = datetime.now(IST)
            history = _fyers_client().fyers.history(data={
                "symbol": symbol,
                "resolution": resolution,
                "date_format": "1",
                "range_from": (now.date() - timedelta(days=7)).isoformat(),
                "range_to": now.date().isoformat(),
                "cont_flag": "1",
            })
            _raise_for_error(history, "option history")
            candles = history.get("candles") or []
            candles = sorted({int(c[0]): c for c in candles}.values(), key=lambda c: c[0])   # Fyers can repeat candles
            if candles:
                last_day = datetime.fromtimestamp(candles[-1][0], IST).date()
                candles = [c for c in candles if datetime.fromtimestamp(c[0], IST).date() == last_day]
            bars = [
                {"time": int(c[0]) + 19800, "open": c[1], "high": c[2], "low": c[3], "close": c[4],
                 "volume": c[5] if len(c) > 5 else None}
                for c in candles
            ]
            return jsonify({"symbol": symbol, "resolution": resolution, "bars": bars})
        except OptionChainError as exc:
            return jsonify({"error": str(exc)}), 502
        except FyersAuthError as exc:
            return jsonify({"error": f"Fyers token rejected ({exc}). Run `python auth_fyers.py` and restart."}), 401
        except Exception as exc:
            logger.warning("FNO option chart fetch failed for %s: %s", symbol, exc)
            return jsonify({"error": f"Option chart unavailable: {exc}"}), 502

    def _day_range():
        """Weekdays in ?from=YYYY-MM-DD&to=YYYY-MM-DD (both default to today, IST) plus the IST now."""
        from datetime import date, timedelta
        from market.india_market import IST

        now = datetime.now(IST)
        try:
            start = date.fromisoformat(request.args.get("from") or now.date().isoformat())
            end = date.fromisoformat(request.args.get("to") or start.isoformat())
        except ValueError:
            raise ValueError("from/to must be dates like 2026-11-03")
        if start > end or end > now.date():
            raise ValueError("date range must be in order and not in the future")
        days = [d for d in (start + timedelta(n) for n in range((end - start).days + 1)) if d.weekday() < 5]
        if len(days) > 10:
            raise ValueError("replay at most 10 trading days at a time")
        return days, now

    def _per_day(cache: dict, run, is_final, label: str):
        from fno.replay import ReplayError
        try:
            days, now = _day_range()
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        fyers = dashboard_app._new_fyers_client().fyers
        results = []
        for day in days:
            if day in cache:
                results.append(cache[day])
                continue
            try:
                result = run(fyers, day, now)
            except ReplayError as exc:
                results.append({"date": day.isoformat(), "error": str(exc), "signals": []})
                continue
            except Exception as exc:
                logger.warning("%s %s failed: %s", label, day, exc)
                results.append({"date": day.isoformat(), "error": f"{label} failed: {exc}", "signals": []})
                continue
            if is_final(day, now):
                cache[day] = result
            results.append(result)
        return jsonify({"days": results})

    @app.route("/api/fno/replay")
    def api_fno_replay():
        """Replay the FNO engine: ?from=YYYY-MM-DD&to=YYYY-MM-DD&source=fyers|tv (tv = TradingView candles)."""
        from config import Config
        from fno.fno_scanner import FNOScanner
        from fno.replay import SOURCES, replay_day

        source = request.args.get("source", "fyers")
        if source not in SOURCES:
            return jsonify({"error": f"source must be one of {', '.join(SOURCES)}"}), 400
        return _per_day(replay_caches.setdefault(source, {}),
                        lambda fyers, day, now: replay_day(fyers, Config(), day, FNOScanner._to_state_dict,
                                                           source=source),
                        lambda day, now: day < now.date(), "Replay")

    @app.route("/api/fno/gap")
    def api_fno_gap():
        """Gap strategy (paper) for ?from&to, default today; today stays live until 09:20."""
        from datetime import time as dtime
        from config import Config
        from fno.gap_strategy import run_gap_day

        return _per_day(gap_cache,
                        lambda fyers, day, now: run_gap_day(fyers, Config(), day, now if day == now.date() else None),
                        lambda day, now: day < now.date() or now.time() >= dtime(9, 21), "Gap strategy")

    @app.route("/api/forecast/kronos")
    def api_forecast_kronos():
        """Kronos next-bars forecast: ?symbol=NSE:NIFTY50-INDEX|RELIANCE|XAUUSD|BTCUSDT&tf=5|15|60."""
        from config import Config

        cfg = Config()
        if not cfg.KRONOS_ENABLED:
            return jsonify({"error": "Kronos forecasts are off (set KRONOS_ENABLED=true)"}), 404
        try:
            from forecast.kronos_forecaster import RESOLUTIONS, latest
        except ImportError as exc:
            return jsonify({"error": f"Kronos needs torch, einops, huggingface_hub: {exc}"}), 503
        tf = request.args.get("tf", "5")
        if tf not in RESOLUTIONS:
            return jsonify({"error": "tf must be 5, 15 or 60"}), 400
        try:
            return jsonify(latest(request.args.get("symbol", "NSE:NIFTY50-INDEX"), tf,
                                  cfg.KRONOS_PRED_LEN, cfg.KRONOS_SAMPLES))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
