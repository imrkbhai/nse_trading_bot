"""Paper trading desk and journal (simulated fills only; nothing reaches a broker).

Registered by dashboard.app.create_app; shared helpers arrive through ``ctx``.
"""
from __future__ import annotations

import math
from flask import jsonify, request
from shared_state import state


def register(app, ctx):
    _DESK_FX_PREFIXES = ctx._DESK_FX_PREFIXES
    _new_chart_data = ctx._new_chart_data
    _service = ctx._service
    paper_desk = ctx.paper_desk

    def _desk_fill_price(symbol: str, client_price):
        """Last traded price from this server's chart feed; the chart's own last price only as a labelled fallback."""
        prefix = symbol.partition(":")[0]
        provider = "fyers" if prefix in ("NSE", "BSE") else "fx" if prefix in _DESK_FX_PREFIXES else None
        reason = "this server has no feed for that market"
        if provider:
            try:
                bars = _service("chart", _new_chart_data).bars(provider, symbol, "1", limit=2)
                if bars and bars[-1].get("close"):
                    return float(bars[-1]["close"]), "server"
                reason = "no recent bars"
            except Exception as exc:
                reason = str(exc)
        if client_price is not None:
            return client_price, "chart"
        raise LookupError(f"No price for {symbol}: {reason}")

    def _desk_payload():
        return jsonify({**paper_desk.ledger(), "journal": paper_desk.journal()})

    @app.route("/api/paper-desk")
    def api_paper_desk():
        return _desk_payload()

    @app.route("/api/paper-desk/orders", methods=["POST"])
    def api_paper_desk_order():
        from storage.paper_desk_store import normalize_symbol
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "A JSON object is required."}), 400
        try:
            symbol = normalize_symbol(payload.get("symbol"))
            if payload.get("close"):
                order = paper_desk.close_order(symbol)
                if order is None:
                    return jsonify({"error": f"No open paper position in {symbol}."}), 400
            else:
                order = {"symbol": symbol, "side": payload.get("side"), "qty": payload.get("qty")}
            client_price = payload.get("price")
            if client_price is not None:
                client_price = float(client_price)
                if not math.isfinite(client_price) or client_price <= 0:
                    raise ValueError("Price must be a positive number.")
            price, source = _desk_fill_price(symbol, client_price)
            fill = paper_desk.place(order["symbol"], order["side"], order["qty"], price, source)
        except (TypeError, ValueError) as exc:
            return jsonify({"error": str(exc)}), 400
        except LookupError as exc:
            return jsonify({"error": str(exc)}), 503
        return jsonify({"fill": fill, **paper_desk.ledger(), "journal": paper_desk.journal()}), 201

    @app.route("/api/paper-desk/reset", methods=["POST"])
    def api_paper_desk_reset():
        payload = request.get_json(silent=True) or {}
        try:
            paper_desk.reset(payload.get("starting_capital"))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return _desk_payload()

    @app.route("/api/paper-desk/journal", methods=["POST"])
    def api_paper_desk_journal_add():
        try:
            entry = paper_desk.add_journal(request.get_json(silent=True))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(entry), 201

    @app.route("/api/paper-desk/journal/<int:entry_id>", methods=["PUT", "DELETE"])
    def api_paper_desk_journal_entry(entry_id):
        if request.method == "DELETE":
            if not paper_desk.delete_journal(entry_id):
                return jsonify({"error": "Unknown journal entry."}), 404
            return jsonify({"deleted": entry_id})
        try:
            entry = paper_desk.update_journal(entry_id, request.get_json(silent=True))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        if entry is None:
            return jsonify({"error": "Unknown journal entry."}), 404
        return jsonify(entry)

    @app.route("/api/paper")
    def api_paper():
        paper = state.paper
        if paper is None:
            return jsonify({"error": "Paper trading is not enabled (PAPER_ENABLED=true, run python main.py)"}), 503
        return jsonify({"summary": paper.summary(), "trades": paper.trades(limit=200)})
