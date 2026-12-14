"""Home, watchlist, live signals, SSE stream, health, performance and the TradingView webhook.

Registered by dashboard.app.create_app; shared helpers arrive through ``ctx``.
"""
from __future__ import annotations

import csv
import hmac
import io
import json
import os
import random
import threading
from datetime import datetime, timedelta, timezone
from flask import Response, jsonify, redirect, render_template, request
from shared_state import state

from dashboard.app import IST, _DEMO_STOCKS, _EXPORT_FIELDS, _make_demo_signal


def register(app, ctx):
    _fyers_client = ctx._fyers_client
    _int_arg = ctx._int_arg
    _store = ctx._store
    candle_fetch = ctx.candle_fetch
    cfg = ctx.cfg
    lens_store = ctx.lens_store
    notifier = ctx.notifier
    services = ctx.services
    watchlist_store = ctx.watchlist_store
    webhook_secret = ctx.webhook_secret

    @app.route("/")
    def index():
        # The header's "NSE BOT" tab is the Terminal; the old Signals home page is no longer shown.
        return redirect("/terminal")

    @app.route("/watchlist")
    def watchlist_page():
        return render_template("watchlist.html")

    @app.route("/api/watchlist", methods=["GET", "POST", "DELETE"])
    def api_watchlist():
        if request.method == "GET":
            return jsonify(watchlist_store.list())
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "A JSON object is required."}), 400
        try:
            if request.method == "POST":
                item, inserted = watchlist_store.add(payload.get("symbol"), payload.get("label"))
                return jsonify({"item": item, "inserted": inserted}), 201 if inserted else 200
            symbol = payload.get("symbol")
            if not watchlist_store.remove(symbol):
                return jsonify({"error": "Symbol is not in the watchlist."}), 404
            return jsonify({"removed": True, "symbol": symbol.strip().upper()})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/status")
    def api_status():
        return jsonify(state.to_status_dict())

    @app.route("/api/signals")
    def api_signals():
        return jsonify(state.get_signals(200))

    @app.route("/api/scan/now", methods=["POST"])
    def api_scan_now():
        """Trigger an immediate scan cycle regardless of market hours."""
        import threading
        if state.scanner is None:
            return jsonify({"ok": False, "error": "Scanner not ready yet"}), 503
        if state.scanner_running:
            return jsonify({"ok": False, "error": "Scan already running"}), 409
        threading.Thread(target=state.scanner.run_cycle, daemon=True, name="force-scan").start()
        return jsonify({"ok": True})

    @app.route("/api/demo", methods=["POST"])
    def api_demo():
        """Inject 5 random demo signals so you can see the dashboard in action."""
        picks = random.sample(_DEMO_STOCKS, 5)
        for sym, sig in picks:
            state.add_signal(_make_demo_signal(sym, sig))
        state.update_scan_stats(162)
        return jsonify({"ok": True, "injected": 5})

    @app.route("/api/stream")
    def api_stream():
        """Server-Sent Events — pushes new signals and status in real time."""
        def generate():
            q = state.register_sse_client()
            try:
                # Send current status immediately on connect
                yield f"data: {json.dumps({'type': 'init', 'status': state.to_status_dict()})}\n\n"
                while True:
                    try:
                        msg = q.get(timeout=25)
                        yield f"data: {msg}\n\n"
                    except Exception:
                        yield "data: {\"type\":\"ping\"}\n\n"  # keepalive
            finally:
                state.unregister_sse_client(q)

        return Response(
            generate(),
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    # ── Health / status strip ─────────────────────────────────────────────
    @app.route("/api/health")
    def api_health():
        from market.holidays import market_status

        def provider_health(service, max_age_seconds):
            if service is None:
                return {"status": "not_started", "updated": None, "age_seconds": None,
                        "message": "Service has not started yet."}
            snapshot_fn = getattr(service, "snapshot", None)
            if not callable(snapshot_fn):
                return {"status": "unknown", "updated": None, "age_seconds": None,
                        "message": "Provider health is unavailable."}
            try:
                snapshot = snapshot_fn()
            except Exception as exc:
                return {"status": "error", "updated": None, "age_seconds": None, "message": str(exc)}
            status = str(snapshot.get("status") or "unknown")
            updated = snapshot.get("updated")
            age_seconds = None
            if updated:
                try:
                    stamp = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
                    if stamp.tzinfo is None:
                        stamp = stamp.replace(tzinfo=IST)
                    age_seconds = max(0, int((datetime.now(timezone.utc) - stamp.astimezone(timezone.utc)).total_seconds()))
                    if status == "ok" and age_seconds > max_age_seconds:
                        status = "stale"
                except ValueError:
                    status = "unknown"
            elif status == "ok":
                status = "unknown"
            if status == "auth_error":
                status = "error"
            return {
                "status": status,
                "updated": updated,
                "age_seconds": age_seconds,
                "message": snapshot.get("message", ""),
                "market_open": snapshot.get("market_open"),
            }

        token = {"status": "unknown", "message": ""}
        india = services["india"]
        if india is not None:
            try:
                snap = india.snapshot()
                token = {"status": "expired" if snap.get("status") == "auth_error" else "ok",
                         "message": snap.get("message", "") if snap.get("status") == "auth_error" else ""}
            except Exception as exc:
                token = {"status": "unknown", "message": str(exc)}
        try:
            from fyers_token_manager import token_status
            token.update(token_status(os.getenv("FYERS_ACCESS_TOKEN") or cfg.FYERS_ACCESS_TOKEN))
            if token.get("expired"):
                token["status"] = "expired"
        except Exception:
            pass
        db = _store()
        tracker = state.tracker
        from data import fyers_usage
        india_snapshot = {}
        if india is not None and callable(getattr(india, "snapshot", None)):
            try:
                india_snapshot = india.snapshot()
            except Exception:
                india_snapshot = {}
        india_max_age = max(120, int(cfg.MARKET_REFRESH_SECONDS * 3))
        if not india_snapshot.get("market_open"):
            india_max_age = max(india_max_age, 600)
        providers = {
            "fyers": provider_health(india, india_max_age),
            "global": provider_health(services["global"], max(60, int(cfg.GLOBAL_REFRESH_SECONDS * 3))),
        }
        if token.get("status") == "expired" or token.get("expired"):
            providers["fyers"]["status"] = "error"
            providers["fyers"]["message"] = token.get("message") or "Fyers access token has expired."
        return jsonify({
            "time": datetime.now(IST).isoformat(timespec="seconds"),
            "market": market_status(),
            "providers": providers,
            "token": token,
            "fyers_usage": fyers_usage.snapshot(),
            "scanner": state.to_status_dict(),
            "tracker": dict(tracker.status) if tracker is not None else None,
            "db": bool(db and db.healthy()),
        })

    # ── Performance & history ─────────────────────────────────────────────
    def _range_args():
        today = datetime.now(IST).date()
        rng = request.args.get("range", "30d")
        start = request.args.get("from") or None
        end = request.args.get("to") or None
        if not start:
            days = {"today": 0, "7d": 6, "30d": 29, "90d": 89, "all": None}.get(rng, 29)
            start = None if days is None else (today - timedelta(days=days)).isoformat()
        for value in (start, end):
            if value:
                datetime.strptime(value, "%Y-%m-%d")
        return start, end

    def _history(limit_default=5000):
        db = _store()
        if db is None:
            return None, (jsonify({"error": "Signal history is not enabled (run python main.py)"}), 503)
        try:
            start, end = _range_args()
            limit = min(_int_arg("limit") or limit_default, 20000)
        except ValueError:
            return None, (jsonify({"error": "Dates must be YYYY-MM-DD and limit a number"}), 400)
        rows = db.query(start=start, end=end, source=request.args.get("source") or None,
                        status=request.args.get("status") or None, kind=request.args.get("kind") or None,
                        symbol=request.args.get("symbol") or None, limit=limit)
        return rows, None

    @app.route("/performance")
    def performance_page():
        return render_template("performance.html", risk={
            "capital": cfg.RISK_CAPITAL, "risk_pct": cfg.RISK_PER_TRADE_PCT, "max_loss_r": cfg.DAILY_MAX_LOSS_R,
            "lot": getattr(cfg, "GAP_LOT_SIZE", 65)})

    @app.route("/api/performance")
    def api_performance():
        from performance.stats import compute

        rows, err = _history()
        if err:
            return err
        result = compute(rows, today=datetime.now(IST).date().isoformat(), daily_max_loss_r=cfg.DAILY_MAX_LOSS_R)
        trades = [r for r in rows if r.get("kind") == "ENTRY"][:500]
        result["trades"] = [{k: r.get(k) for k in _EXPORT_FIELDS} for r in trades]
        return jsonify(result)

    @app.route("/api/performance/validation")
    def api_performance_validation():
        from performance.validation import analyze

        rows, err = _history()
        if err:
            return err
        closed = [r for r in rows if r.get("kind") == "ENTRY" and r.get("status") == "CLOSED"
                  and r.get("r_multiple") is not None]
        closed.sort(key=lambda r: r.get("exit_time") or r.get("time") or "")
        return jsonify(analyze([r["r_multiple"] for r in closed]))

    @app.route("/api/signals/<int:signal_id>/committee")
    def api_signal_committee(signal_id):
        from signals import committee

        db = _store()
        sig = db.get(signal_id) if db is not None else None
        if sig is None:
            return jsonify({"error": "Signal not found"}), 404
        recent = [r["r_multiple"] for r in db.query(source=sig.get("source"), status="CLOSED", kind="ENTRY", limit=30)
                  if r.get("r_multiple") is not None]
        return jsonify(committee.debate(sig, state.market_context, recent, cfg.REGIME_VIX_HIGH))

    @app.route("/api/signals/history")
    def api_signals_history():
        rows, err = _history(1000)
        return err or jsonify(rows)

    @app.route("/api/signals/export.csv")
    def api_signals_export():
        rows, err = _history(20000)
        if err:
            return err
        buf = io.StringIO()
        writer = csv.DictWriter(buf, fieldnames=_EXPORT_FIELDS + ("reasons",), extrasaction="ignore")
        writer.writeheader()
        for r in rows:
            writer.writerow({**{k: r.get(k) for k in _EXPORT_FIELDS},
                             "reasons": " | ".join(r.get("reasons") or [])})
        name = f"signals_{datetime.now(IST):%Y%m%d_%H%M}.csv"
        return Response(buf.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename={name}"})

    # ── TradingView alert webhook ─────────────────────────────────────────
    @app.route("/api/webhook/tradingview", methods=["POST"])
    def api_webhook_tradingview():
        from alerts.tradingview_webhook import WebhookError, parse_payload

        if not webhook_secret:
            return jsonify({"error": "Webhook disabled (set TRADINGVIEW_WEBHOOK_SECRET)"}), 404
        supplied = request.args.get("token") or request.headers.get("X-Webhook-Token") or ""
        body = request.get_data(as_text=True) or ""
        body_data = None
        if body.lstrip().startswith("{"):
            try:
                body_data = json.loads(body)
            except (ValueError, AttributeError):
                body_data = None
        if not supplied and isinstance(body_data, dict):
            supplied = str(body_data.get("token") or "")
        if not hmac.compare_digest(supplied.encode(), webhook_secret.encode()):
            return jsonify({"error": "Invalid webhook token"}), 403
        if isinstance(body_data, dict) and str(body_data.get("schema", "")).startswith("ai-agent-lens/"):
            from alerts.ai_agent_lens import PacketError, parse_packet

            try:
                packet = parse_packet(body_data)
            except PacketError as exc:
                return jsonify({"error": str(exc)}), 400
            packet_id, inserted = lens_store.add(packet)
            return jsonify({"ok": True, "type": "ai-agent-lens", "id": packet_id, "inserted": inserted})
        try:
            sig = parse_payload(body)
        except WebhookError as exc:
            return jsonify({"error": str(exc)}), 400
        state.add_signal(sig)
        _notify_webhook(sig)
        return jsonify({"ok": True, "signal": sig})

    def _notify_webhook(sig):
        n = notifier
        if n is None:
            try:
                from alerts.telegram_notifier import TelegramNotifier
                n = TelegramNotifier(cfg.TELEGRAM_BOT_TOKEN, cfg.TELEGRAM_CHAT_ID)
            except Exception:
                return
        emoji = "🟢" if sig["signal"] == "BUY" else "🔴"
        text = (f"{emoji} TradingView {sig['signal']} — {sig['symbol']} @ {sig['price']}\n"
                + "\n".join(sig.get("reasons", [])))
        threading.Thread(target=n.notify_text, args=(text,), daemon=True, name="tv-notify").start()

    # ── Signal detail (drawer) ────────────────────────────────────────────
    def _candles_for(symbol: str, day: str):
        from datetime import date as _date
        fetch = candle_fetch
        if fetch is None:
            from performance.tracker import fyers_fetcher
            fetch = fyers_fetcher(_fyers_client())
        df = fetch(symbol, _date.fromisoformat(day))
        if df is None or df.empty:
            return []
        df = df[df.index.date == _date.fromisoformat(day)]
        # Lightweight-charts shows UTC; encode IST wall-clock times as UTC seconds.
        return [{"time": int(ts.replace(tzinfo=timezone.utc).timestamp()), "open": float(r["open"]),
                 "high": float(r["high"]), "low": float(r["low"]), "close": float(r["close"])}
                for ts, r in df.iterrows()]

    @app.route("/api/signals/<int:signal_id>")
    def api_signal_detail(signal_id):
        db = _store()
        if db is None:
            return jsonify({"error": "Signal history is not enabled"}), 503
        sig = db.get(signal_id)
        if sig is None:
            return jsonify({"error": "Signal not found"}), 404
        candles, error = [], None
        if request.args.get("candles", "1") != "0" and sig.get("symbol"):
            try:
                candles = _candles_for(sig["symbol"], sig["day"])
            except Exception as exc:
                error = f"Candles unavailable: {exc}"
        related = []
        if sig.get("source") == "fno" and sig.get("kind") == "ENTRY":
            side = (sig.get("signal_type") or "")[-2:]
            related = [r for r in db.query(start=sig["day"], end=sig["day"], source=sig["source"], kind="EVENT", limit=200)
                       if (r.get("signal_type") or "").startswith(side + "_") and r["time"] >= sig["time"]]
            related.sort(key=lambda r: r["time"])
        return jsonify({"signal": sig, "candles": candles, "events": related, "candles_error": error})
