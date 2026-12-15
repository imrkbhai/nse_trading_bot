"""Market pages: India market, FII/DII, global cues, Smart Money, heatmap, Market Lab, Intraday Picks and order flow.

Registered by dashboard.app.create_app; shared helpers arrive through ``ctx``.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

from flask import Response, abort, jsonify, redirect, render_template, request, stream_with_context
from shared_state import state
from market.market_lab_source import get_process as get_market_lab
from market.market_lab_source import market_lab_get


def rewrite_market_lab_page(html: str) -> str:
    """Point the upstream page's absolute /api/ and sibling-page URLs at this dashboard's proxy."""
    html = re.sub(r"""(["'`])/api/""", r"\1/api/market-lab/upstream/", html)
    return re.sub(r"""(["'`])/(smart|sector|lab)\.html""", r"\1/market-lab/\2.html", html)


# "Angel One API" button in place of Smart Money's market status (hidden; the dashboard header shows it). It opens
# upstream's own Live prices dialog (via its hidden "How it works" button), where the SmartAPI keys are entered.
_ML_ANGEL_BUTTON = """<script>
(() => {
  const label = s => !s ? "\\u26a1 Angel One API" : s.mode === "angel"
    ? "\\u26a1 Angel One \\u00b7 " + (s.error ? "error" : (s.state || "on")) : "\\u26a1 Angel One API \\u00b7 off";
  const status = () => fetch("/api/market-lab/upstream/rt/status", {cache: "no-store"}).then(r => r.json()).catch(() => null);
  const button = () => document.getElementById("smart-host")?.shadowRoot?.getElementById("nsebot-angel");
  const refresh = async () => { const b = button(); if (b) { const s = await status(); b.textContent = label(s); b.title = s && s.error ? s.error : "Set up your Angel One SmartAPI keys for real-time prices (market data only; no orders)"; } };
  function place() {
    const root = document.getElementById("smart-host")?.shadowRoot, live = root && root.getElementById("live");
    if (!live) return false;
    if (root.getElementById("nsebot-angel")) return true;
    const box = document.createElement("div");
    box.style.cssText = "display:flex;flex-direction:column;align-items:flex-end;gap:6px";
    const b = document.createElement("button");
    b.id = "nsebot-angel"; b.type = "button"; b.className = "rp"; b.textContent = label(null);
    b.addEventListener("click", () => document.getElementById("srchow")?.click());
    live.parentNode.insertBefore(box, live); box.append(b, live);
    live.style.display = "none";     // market status/time is already in the dashboard header
    refresh();
    return true;
  }
  const t = setInterval(() => { if (place()) clearInterval(t); }, 500);
  setTimeout(() => clearInterval(t), 120000);
  setInterval(refresh, 30000);
})();
</script>"""

from dashboard.app import IST, _is_loopback, _new_india_market, logger


def register(app, ctx):
    _chart_call = ctx._chart_call
    _new_chart_data = ctx._new_chart_data
    _new_context = ctx._new_context
    _new_global_cues = ctx._new_global_cues
    _new_heatmap = ctx._new_heatmap
    _new_picker = ctx._new_picker
    _new_qlib_rank = ctx._new_qlib_rank
    _service = ctx._service
    market_lab_sector_cache = ctx.market_lab_sector_cache
    market_lab_sector_lock = ctx.market_lab_sector_lock
    market_lab_swing_cache = ctx.market_lab_swing_cache
    market_lab_swing_lock = ctx.market_lab_swing_lock
    market_lab_swing_radar_cache = ctx.market_lab_swing_radar_cache

    def _new_market_lab():
        from market.market_lab import MarketLabService
        india = _service("india", _new_india_market)
        return MarketLabService(india.client, lambda: india.snapshot().get("market_open", False))

    @app.route("/market")
    def market():
        from config import Config
        return render_template(
            "market.html",
            refresh_ms=int(max(Config().MARKET_REFRESH_SECONDS, 30) * 1000),
        )

    @app.route("/fii-dii")
    def fii_dii_page():
        return render_template("fii_dii.html")

    @app.route("/api/market/fii-dii")
    def api_market_fii_dii():
        try:
            return jsonify(_service("context", _new_context).fii_dii_report())
        except Exception as exc:
            logger.exception("NSE FII/DII report unavailable")
            return jsonify({"error": f"NSE FII/DII report unavailable: {exc}"}), 502

    @app.route("/api/market/fii-dii/participants")
    def api_market_fii_dii_participants():
        from market.nse_participants import MAX_DAYS, ParticipantOIService

        try:
            days = int(request.args.get("days", "20"))
        except ValueError:
            return jsonify({"error": f"days must be an integer from 1 to {MAX_DAYS}."}), 400
        try:
            return jsonify(_service("participant_oi", ParticipantOIService).history(days))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            logger.exception("NSE participant-wise open interest unavailable")
            return jsonify({"error": f"NSE participant-wise open interest unavailable: {exc}"}), 502

    @app.route("/api/market/india")
    def api_market_india():
        return jsonify(_service("india", _new_india_market).snapshot())

    @app.route("/orderflow")
    def orderflow_page():
        return render_template("orderflow.html")

    @app.route("/api/orderflow")
    def api_orderflow():
        from datetime import date as _date

        from config import Config
        from market.order_flow import DEFAULT_ROW, SOURCE, build_bars, get_recorder, recorder_enabled, underlying_of

        rec = get_recorder()
        recorded = rec.recorded()
        symbol = request.args.get("symbol") or next(iter(rec.symbols().values()), None) \
            or (recorded[0]["symbol"] if recorded else None)
        day_arg = request.args.get("date") or next((r["date"] for r in recorded if r["symbol"] == symbol), None)
        try:
            tf = int(request.args.get("tf", "5"))
            row = float(request.args.get("row") or DEFAULT_ROW.get(underlying_of(symbol or ""), 5.0))
            day = _date.fromisoformat(day_arg) if day_arg else datetime.now(IST).date()
        except ValueError as exc:
            return jsonify({"error": f"Bad parameter: {exc}"}), 400
        if tf not in (1, 3, 5, 15, 30) or not 0.05 <= row <= 500:
            return jsonify({"error": "tf must be 1, 3, 5, 15 or 30 and row 0.05-500"}), 400
        ticks = rec.load(symbol, day) if symbol else []
        enabled = recorder_enabled(Config().ORDERFLOW_ENABLED)
        status = rec.status
        if not enabled and status.get("state") in ("idle", "off"):
            status = dict(status, message="Recorder off (switch it on to record)")
        return jsonify({"symbol": symbol, "date": day.isoformat(), "tf": tf, "row": row, "ticks": len(ticks),
                        "bars": build_bars(ticks, tf, row), "recorded": recorded, "status": status,
                        "enabled": enabled, "live_symbols": rec.symbols(), "source": SOURCE})

    @app.route("/api/orderflow/recorder", methods=["POST"])
    def api_orderflow_recorder():
        """Switch the tick recorder on or off; the choice is saved and applied at the next start too."""
        from market.order_flow import get_recorder, save_recorder_enabled

        enabled = (request.get_json(silent=True) or {}).get("enabled")
        if not isinstance(enabled, bool):
            return jsonify({"error": "enabled must be true or false"}), 400
        save_recorder_enabled(enabled)
        rec = get_recorder()
        if enabled:
            rec.start()
            rec.status.update(state="starting", message="Starting the recorder…")
        else:
            rec.stop()
        return jsonify({"enabled": enabled, "status": rec.status})

    @app.route("/api/market/global-cues")
    def api_market_global_cues():
        try:
            return jsonify(_service("global_cues", _new_global_cues).snapshot())
        except Exception as exc:
            logger.exception("Global cues unavailable")
            return jsonify({"error": f"Global cues unavailable: {exc}"}), 502

    @app.route("/api/market/smart-money")
    def api_market_smart_money():
        from market.nse_participants import ParticipantOIService
        from market.smart_money import gather
        india = _service("india", _new_india_market)
        return jsonify(gather(
            context=lambda: _service("context", _new_context).snapshot(),
            participants=lambda: _service("participant_oi", ParticipantOIService).history(2),
            heatmap=lambda: _service("heatmap", lambda: _new_heatmap(india)).snapshot(),
        ))

    @app.route("/heatmap")
    def heatmap_page():
        return render_template("heatmap.html")

    @app.route("/market-lab")
    def market_lab_root():
        # Served at /market-lab/ so the upstream pages' relative links and #anchors resolve.
        return redirect("/market-lab/")

    @app.route("/market-lab/native")
    def market_lab_native():
        return redirect("/data-lab")

    _ML_PAGES = {"index", "smart", "sector", "lab"}

    def _ml_unavailable(exc):
        logger.exception("Market Lab unavailable")
        return Response(f"Market Lab could not start: {exc}\nSee logs/market_lab.log.", status=503,
                        mimetype="text/plain")

    @app.route("/market-lab/")
    @app.route("/market-lab/<page>.html")
    def market_lab_page(page="index"):
        """The upstream Market Lab UI, unmodified apart from routing its URLs through this dashboard."""
        if not _is_loopback(request.remote_addr):
            return "Market Lab is available only on this computer.", 403
        if page not in _ML_PAGES:
            abort(404)
        try:
            resp = get_market_lab().request("GET", f"/{page}.html", timeout=30)
        except Exception as exc:
            return _ml_unavailable(exc)
        if resp.status_code != 200:
            return Response(resp.content, status=resp.status_code, mimetype="text/plain")
        html = rewrite_market_lab_page(resp.content.decode("utf-8", errors="replace"))   # upstream sends no charset
        if page == "index":
            # Embedded sections live in shadow roots, so only the top-level page gets the shared nav.
            nav = render_template("_nav.html")
            html = re.sub(r"(<body\b[^>]*>)", lambda m: m.group(1) + nav, html, count=1, flags=re.IGNORECASE)
            # Hide upstream's Live prices source bar and disclaimer strip; the Angel One button below replaces it.
            html = re.sub(r"(</head>)", "<style>#top{display:none!important}</style>\\1", html, count=1,
                          flags=re.IGNORECASE)
            html = re.sub(r"(</body>)", lambda m: _ML_ANGEL_BUTTON + m.group(1), html, count=1, flags=re.IGNORECASE)
        return Response(html, mimetype="text/html")

    @app.route("/api/market-lab/upstream/<path:api_path>", methods=["GET", "POST"])
    def api_market_lab_upstream(api_path):
        if not _is_loopback(request.remote_addr):
            return jsonify({"error": "Market Lab API is available only on this computer"}), 403
        try:
            lab = get_market_lab()
            lab.ensure()
        except Exception as exc:
            logger.exception("Market Lab unavailable")
            return jsonify({"error": f"Market Lab could not start: {exc}"}), 503
        path = f"/api/{api_path}"
        try:
            if request.method == "POST":
                # Settings (Live prices keys/mode). Same rule as upstream: only this dashboard's own pages.
                origin = request.headers.get("Origin")
                if origin and urlparse(origin).hostname not in ("localhost", "127.0.0.1"):
                    return jsonify({"error": "forbidden"}), 403
                resp = lab.request("POST", path, data=request.get_data()[:10000], timeout=60, headers={
                    "Content-Type": "application/json",
                    "X-Requested-With": request.headers.get("X-Requested-With", "")})
            elif api_path == "rt/stream":
                upstream = lab.request("GET", path, stream=True, timeout=(5, None))

                def relay():
                    try:
                        yield from upstream.iter_content(chunk_size=None)
                    finally:
                        upstream.close()
                return Response(stream_with_context(relay()), mimetype="text/event-stream",
                                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
            else:
                resp = lab.request("GET", path, params=request.args, timeout=120)
        except Exception as exc:
            logger.warning("Market Lab API %s failed: %s", path, exc)
            return jsonify({"error": f"Market Lab request failed: {exc}"}), 502
        return Response(resp.content, status=resp.status_code,
                        content_type=resp.headers.get("Content-Type", "application/json"))

    @app.route("/api/market-lab/research")
    def api_market_lab_research():
        symbol = request.args.get("symbol", "").strip().upper()
        if not re.fullmatch(r"[A-Z0-9&.-]{1,30}", symbol):
            return jsonify({"error": "A valid NSE stock symbol is required"}), 400
        if symbol in {"NIFTY", "BANKNIFTY", "SENSEX", "FINNIFTY", "MIDCPNIFTY"}:
            return jsonify({"error": "Index symbols do not have company research notes"}), 400
        fresh = request.args.get("fresh", "0")
        if fresh not in {"0", "1"}:
            return jsonify({"error": "fresh must be 0 or 1"}), 400

        try:
            report = market_lab_get("/api/research", {"sym": symbol, "fresh": fresh}, timeout=120)
        except Exception as exc:
            logger.exception("Market Lab research unavailable for %s", symbol)
            return jsonify({"error": f"Company research unavailable: {exc}"}), 502

        if not isinstance(report, dict) or report.get("sym") != symbol:
            return jsonify({"error": "Market Lab returned an invalid company report"}), 502
        swot = report.get("swot") or {}
        if not isinstance(swot, dict):
            return jsonify({"error": "Market Lab returned invalid SWOT data"}), 502
        built = report.get("built")
        if not isinstance(built, (int, float)):
            return jsonify({"error": "Market Lab report has no valid timestamp"}), 502
        updated = datetime.fromtimestamp(built, timezone.utc).astimezone(IST).isoformat()
        summary = report.get("summary") or []
        valuation = {
            "grade": report.get("grade"),
            "score": report.get("total"),
            "scores": report.get("scores", {}),
            "ttm": report.get("ttm", {}),
            "pe": report.get("pe"),
            "sector_pe": report.get("sector_pe"),
            "peers": report.get("peers", []),
            "sector_strength": report.get("sector_strength", {}),
        }
        return jsonify({
            "company": report.get("name") or symbol,
            "business": "\n".join(str(line) for line in summary) or report.get("what", ""),
            "quarters": report.get("results", []),
            "valuation": valuation,
            "drivers": report.get("economy", []),
            "strengths": swot.get("Strengths", []),
            "risks": swot.get("Weaknesses", []) + swot.get("Threats", []),
            "source": ", ".join(report.get("sources", [])),
            "updated": updated,
            "warnings": report.get("warnings", []),
        })

    @app.route("/api/market/heatmap")
    def api_market_heatmap():
        india = _service("india", _new_india_market)
        return jsonify(_service("heatmap", lambda: _new_heatmap(india)).snapshot())

    @app.route("/api/market-lab/live")
    def api_market_lab_live():
        force = request.args.get("refresh") == "1"
        return jsonify(_service("market_lab", _new_market_lab).snapshot(force=force))

    @app.route("/api/market-lab/sector-map")
    def api_market_lab_sector_map():
        period = request.args.get("period", "today").lower()
        if period not in {"today", "week", "month"}:
            return jsonify({"error": "period must be today, week, or month"}), 400
        heat = _service(
            "heatmap",
            lambda: _new_heatmap(_service("india", _new_india_market)),
        ).snapshot()
        if period == "today":
            return jsonify({
                **heat,
                "period": period,
                "benchmark": "NIFTY 50",
                "source": "Fyers index quotes; constituent quotes from the heatmap provider",
            })

        with market_lab_sector_lock:
            cached = market_lab_sector_cache.get(period)
            if cached and time.monotonic() - cached[0] < 900:
                return jsonify(cached[1])

            index_bars = {}
            errors = []
            chart_service = _service("chart", _new_chart_data)
            now = datetime.now(IST)
            end = now.replace(hour=9, minute=0, second=0, microsecond=0)
            end_ms = int(end.timestamp() * 1000)
            for tile in heat.get("tiles", []):
                if tile.get("source") != "index" or not tile.get("symbol"):
                    continue
                ticker = tile["symbol"].split(":", 1)[-1]
                try:
                    index_bars[tile["symbol"]] = chart_service.bars(
                        "fyers_nse", ticker, "D", to_ms=end_ms, limit=23
                    )
                except Exception as exc:
                    logger.warning("Market Lab sector history unavailable for %s: %s", ticker, exc)
                    errors.append({"symbol": tile["symbol"], "error": str(exc)})

            offset = 5 if period == "week" else 21
            updated_tiles = []
            for tile in heat.get("tiles", []):
                bars = index_bars.get(tile.get("symbol"), [])
                item = dict(tile)
                item["period_change_pct"] = None
                if tile.get("symbol") in index_bars and len(bars) > offset:
                    base = float(bars[-offset - 1]["close"])
                    current = float(tile.get("ltp") or bars[-1]["close"])
                    if base > 0:
                        item["period_change_pct"] = round((current / base - 1) * 100, 2)
                updated_tiles.append(item)

            benchmark = next(
                (tile for tile in updated_tiles if tile.get("symbol") == "NSE:NIFTY50-INDEX"),
                None,
            )
            benchmark_change = benchmark.get("period_change_pct") if benchmark else None
            for item in updated_tiles:
                change = item.get("period_change_pct")
                item["relative_to_nifty"] = (
                    round(change - benchmark_change, 2)
                    if change is not None and benchmark_change is not None else None
                )
            result = {
                **heat,
                "tiles": updated_tiles,
                "period": period,
                "benchmark": "NIFTY 50",
                "benchmark_change_pct": benchmark_change,
                "source": "Fyers daily index history and live index quotes; constituent tiles show live-day moves",
                "history_errors": errors,
            }
            market_lab_sector_cache[period] = (time.monotonic(), result)
            return jsonify(result)

    @app.route("/picks")
    def picks_page():
        return render_template("picks.html")

    @app.route("/api/market/picks")
    def api_market_picks():
        india = _service("india", _new_india_market)
        heat = _service("heatmap", lambda: _new_heatmap(india))
        snapshot = _service("picker", lambda: _new_picker(india, heat)).snapshot()
        longs = [pick for pick in snapshot.get("longs", []) if pick["score"] >= 80]
        shorts = [pick for pick in snapshot.get("shorts", []) if pick["score"] >= 80]
        signals = sum(pick["signal"] != "WATCH" for pick in longs + shorts)
        return jsonify(dict(snapshot, longs=longs, shorts=shorts, signals=signals))

    @app.route("/api/picks/debate", methods=["POST"])
    def api_picks_debate():
        from market.llm import LLMError
        from market.pick_debate import debate

        body = request.get_json(silent=True) or {}
        symbol, side = str(body.get("symbol") or "").upper(), str(body.get("side") or "").upper()
        india = _service("india", _new_india_market)
        heat = _service("heatmap", lambda: _new_heatmap(india))
        snapshot = _service("picker", lambda: _new_picker(india, heat)).snapshot()
        pick = next((p for p in snapshot.get("longs", []) + snapshot.get("shorts", [])
                     if p["symbol"].upper() == symbol and p["side"] == side), None)
        if pick is None:
            return jsonify({"error": f"{symbol} {side} is not in the current Intraday Picks"}), 404
        context = {"market_open": snapshot.get("market_open")}
        try:
            cues = _service("global_cues", _new_global_cues).snapshot()
            if cues.get("cues"):
                context["cues"] = f"{cues['label']} (score {cues['score']} of {cues['max_score']})"
        except Exception as exc:
            logger.info("Debate: global cues unavailable: %s", exc)
        try:
            ranking = _service("qlib_rank", _new_qlib_rank).ranking() or {}
            row = next((r for r in ranking.get("ranking", []) if r["symbol"] == symbol), None)
            if row:
                context["qlib"] = (f"percentile {row['percentile']} (rank {row['rank']} of {len(ranking['ranking'])}, "
                                   f"data through {ranking.get('data_through')})")
        except (OSError, ValueError) as exc:
            logger.info("Debate: Qlib ranking unavailable: %s", exc)
        try:
            return jsonify(debate(pick, context))
        except LLMError as exc:
            return jsonify({"error": str(exc)}), 503
        except Exception as exc:
            logger.warning("Pick debate failed: %s", exc)
            return jsonify({"error": f"AI model unavailable: {exc}"}), 502

    @app.route("/api/market/india/chart")
    def api_market_india_chart():
        symbol = request.args.get("symbol", "NSE:NIFTY50-INDEX")
        resolution = request.args.get("resolution", "5")
        try:
            return jsonify(_service("india", _new_india_market).chart(symbol, resolution))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            logger.warning("India chart fetch failed: %s", exc)
            return jsonify({"error": str(exc)}), 502

    @app.route("/api/market-lab/smc")
    def api_market_lab_smc():
        from datetime import datetime
        import pandas as pd
        from strategies.pine_port import drop_unfinished, to_ist_naive
        from market.market_lab_smc import analyze_smart_money

        symbol = request.args.get("symbol", "").strip()
        timeframe = request.args.get("tf", "5")
        if not symbol:
            return jsonify({"error": "symbol is required"}), 400

        def _analyze(svc):
            bars = svc.bars("fyers_nse", symbol, timeframe, limit=500)
            if not bars:
                from market.chart_data import ChartDataError
                raise ChartDataError(f"No Fyers candles available for {symbol}")
            frame = pd.DataFrame(bars)
            timestamps = pd.DatetimeIndex(pd.to_datetime(frame.pop("time"), unit="ms", utc=True))
            frame.index = timestamps
            frame = drop_unfinished(to_ist_naive(frame), datetime.now(IST).replace(tzinfo=None))
            if frame.empty:
                from market.chart_data import ChartDataError
                raise ChartDataError(f"No completed Fyers candles available for {symbol}")
            closed_times = set(frame.index)
            chart_bars = [
                bar for bar, timestamp in zip(bars, timestamps.tz_convert("Asia/Kolkata").tz_localize(None))
                if timestamp in closed_times
            ]
            return {
                "symbol": symbol,
                "timeframe": timeframe,
                "source": "Fyers",
                "updated": frame.index[-1].isoformat(),
                "bars": chart_bars,
                "analysis": analyze_smart_money(frame),
            }

        return _chart_call(_analyze)

    @app.route("/api/market-lab/swing")
    def api_market_lab_swing():
        from datetime import datetime
        import pandas as pd
        from market.market_lab_swing import STRATEGIES, backtest, generate_setups
        from strategies.pine_port import drop_unfinished, to_ist_naive

        symbol = request.args.get("symbol", "").strip()
        if not symbol:
            return jsonify({"error": "symbol is required"}), 400
        cache_key = symbol.upper()
        fresh = request.args.get("fresh") == "1"
        with market_lab_swing_lock:
            cached = market_lab_swing_cache.get(cache_key)
            if not fresh and cached and time.monotonic() - cached[0] < 900:
                return jsonify(cached[1])

        def _analyze(svc):
            def _history(ticker):
                rows = svc.bars("fyers_nse", ticker, "D", limit=1300)
                frame = pd.DataFrame(rows)
                if frame.empty:
                    return frame
                timestamps = pd.DatetimeIndex(pd.to_datetime(frame.pop("time"), unit="ms", utc=True))
                frame.index = timestamps
                return drop_unfinished(to_ist_naive(frame), datetime.now(IST).replace(tzinfo=None))

            frame = _history(symbol)
            if frame.empty:
                from market.chart_data import ChartDataError
                raise ChartDataError(f"No Fyers daily history available for {symbol}")
            warnings = []
            benchmark = None
            try:
                benchmark = _history("NIFTY50-INDEX")
                if benchmark.empty:
                    warnings.append("NIFTY 50 benchmark history is unavailable; relative-strength setups are disabled.")
            except Exception as exc:
                logger.warning("Market Lab NIFTY 50 benchmark history unavailable: %s", exc)
                warnings.append(f"NIFTY 50 benchmark unavailable: {exc}")

            tested = backtest(frame, benchmark)
            setups = generate_setups(frame, benchmark)
            last_date = frame.index[-1].date().isoformat()
            current_setups = setups[setups["signal_date"] == last_date]
            active = []
            for row in current_setups.to_dict(orient="records"):
                entry = float(row["close"])
                stop = float(row["stop_price"])
                target = round(entry + 2 * (entry - stop), 2) if stop < entry else None
                active.append({
                    "strategy": row["strategy"],
                    "side": "BUY",
                    "entry": round(entry, 2),
                    "stop": round(stop, 2),
                    "target": target,
                    "signal_date": row["signal_date"],
                })

            strategy_rows = []
            for name in STRATEGIES:
                item = tested["summary"][name]
                strategy_rows.append({
                    "name": name,
                    "trades": item["trade_count"],
                    "win_rate": item["win_rate_pct"],
                    "average_r": item["average_r_multiple"],
                })
            total_trades = sum(row["trades"] for row in strategy_rows)
            result = {
                "status": tested["status"],
                "symbol": symbol.upper(),
                "source": "Fyers daily candles",
                "benchmark_source": "Fyers NIFTY 50 daily candles" if benchmark is not None and not benchmark.empty else None,
                "updated": frame.index[-1].isoformat(),
                "bars": len(frame),
                "strategy_count": tested["strategy_count"],
                "strategies": strategy_rows,
                "setups": active,
                "summary": {
                    "window": "Up to five years of daily candles",
                    "total_trades": total_trades,
                    "strategies_with_trades": sum(row["trades"] > 0 for row in strategy_rows),
                    "minimum_history_bars": tested["minimum_history_bars"],
                },
                "warnings": warnings,
            }
            with market_lab_swing_lock:
                market_lab_swing_cache[cache_key] = (time.monotonic(), result)
            return result

        return _chart_call(_analyze)

    @app.route("/api/market-lab/swing/radar")
    def api_market_lab_swing_radar():
        from datetime import datetime, timedelta
        import pandas as pd
        from market.market_lab_swing import generate_setups
        from strategies.pine_port import drop_unfinished, to_ist_naive

        try:
            limit = int(request.args.get("limit", "20"))
        except ValueError:
            return jsonify({"error": "limit must be an integer"}), 400
        if not 1 <= limit <= 50:
            return jsonify({"error": "limit must be between 1 and 50"}), 400
        fresh = request.args.get("fresh") == "1"
        with market_lab_swing_lock:
            cached = market_lab_swing_radar_cache.get(limit)
            if not fresh and cached and time.monotonic() - cached[0] < 900:
                return jsonify(cached[1])

        market_snapshot = _service("market_lab", _new_market_lab).snapshot()
        if market_snapshot.get("status") in {"error", "loading"}:
            status_code = 503 if market_snapshot["status"] == "loading" else 502
            return jsonify({
                "error": market_snapshot.get("message", "F&O quote data unavailable")
            }), status_code
        candidates = sorted(
            market_snapshot.get("stocks", []),
            key=lambda stock: (-float(stock.get("volume") or 0), stock.get("symbol", "")),
        )[:limit]
        chart_service = _service("chart", _new_chart_data)
        now = datetime.now(IST)
        end = datetime.combine(now.date() - timedelta(days=1), datetime.max.time(), tzinfo=IST)
        end_ms = int(end.timestamp() * 1000)
        errors = []
        benchmark = None
        try:
            benchmark_bars = chart_service.bars(
                "fyers_nse", "NIFTY50-INDEX", "D", to_ms=end_ms, limit=1300
            )
            benchmark = pd.DataFrame(benchmark_bars)
            if not benchmark.empty:
                benchmark.index = pd.DatetimeIndex(pd.to_datetime(benchmark.pop("time"), unit="ms", utc=True))
                benchmark = drop_unfinished(to_ist_naive(benchmark), now.replace(tzinfo=None))
        except Exception as exc:
            logger.warning("Market Lab swing radar benchmark unavailable: %s", exc)
            errors.append({"symbol": "NIFTY50-INDEX", "error": str(exc)})

        setups = []
        for stock in candidates:
            symbol = stock["symbol"]
            try:
                bars = chart_service.bars("fyers_nse", symbol, "D", to_ms=end_ms, limit=1300)
                frame = pd.DataFrame(bars)
                if frame.empty:
                    errors.append({"symbol": symbol, "error": "No Fyers daily history"})
                    continue
                frame.index = pd.DatetimeIndex(pd.to_datetime(frame.pop("time"), unit="ms", utc=True))
                frame = drop_unfinished(to_ist_naive(frame), now.replace(tzinfo=None))
                if frame.empty:
                    errors.append({"symbol": symbol, "error": "No completed daily history"})
                    continue
                all_setups = generate_setups(frame, benchmark if benchmark is not None and not benchmark.empty else None)
                last_date = frame.index[-1].date().isoformat()
                for row in all_setups[all_setups["signal_date"] == last_date].to_dict(orient="records"):
                    entry, stop = float(row["close"]), float(row["stop_price"])
                    setups.append({
                        "symbol": symbol,
                        "name": stock.get("name", symbol),
                        "strategy": row["strategy"],
                        "side": "BUY",
                        "entry": round(entry, 2),
                        "stop": round(stop, 2),
                        "target": round(entry + 2 * (entry - stop), 2) if stop < entry else None,
                        "signal_date": row["signal_date"],
                    })
            except Exception as exc:
                logger.warning("Market Lab swing radar failed for %s: %s", symbol, exc)
                errors.append({"symbol": symbol, "error": str(exc)})

        result = {
            "status": "ok",
            "source": "Fyers daily candles",
            "universe_source": market_snapshot.get("universe_source"),
            "universe_count": market_snapshot.get("universe_count", 0),
            "scanned": len(candidates),
            "updated": now.isoformat(),
            "setups": setups,
            "errors": errors,
        }
        with market_lab_swing_lock:
            market_lab_swing_radar_cache[limit] = (time.monotonic(), result)
        return jsonify(result)

    @app.route("/api/market/context")
    def api_market_context():
        try:
            ctx = _service("context", _new_context).snapshot()
        except Exception as exc:
            return jsonify({"error": f"Market context unavailable: {exc}"}), 502
        state.market_context = ctx
        return jsonify(ctx)
