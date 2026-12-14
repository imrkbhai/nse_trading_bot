"""Chart workspace, terminal and Pine Script APIs.

Registered by dashboard.app.create_app; shared helpers arrive through ``ctx``.
"""
from __future__ import annotations

from flask import Response, abort, jsonify, redirect, render_template, request

from dashboard.app import _is_loopback

from dashboard.pine_store import PineStoreError
from dashboard.pine_store import slugify


def register(app, ctx):
    _chart_call = ctx._chart_call
    _int_arg = ctx._int_arg
    pine = ctx.pine

    # ── Chart workspace and legacy Pine Script page ───────────────────────

    @app.route("/terminal")
    def terminal_page():
        return render_template("terminal.html")

    @app.route("/wickline")
    def wickline_page():
        # Old bookmarks: Wickline was replaced by the Vela Charts page.
        return redirect("/chart")

    @app.route("/chart")
    def chart_page():
        return render_template("chart.html")

    @app.route("/pine-chart")
    def pine_chart_page():
        # Old links: same page as Charts; keep the symbol/tf query.
        qs = request.query_string.decode()
        return redirect("/chart" + (f"?{qs}" if qs else ""))

    @app.route("/api/chart/symbols")
    def api_chart_symbols():
        return _chart_call(lambda svc: svc.symbols(request.args.get("provider", "")))

    @app.route("/api/chart/symbolinfo")
    def api_chart_symbolinfo():
        return _chart_call(lambda svc: svc.symbol_info(request.args.get("provider", ""), request.args.get("ticker", "")))

    @app.route("/api/chart/bars")
    def api_chart_bars():
        return _chart_call(lambda svc: svc.bars(
            request.args.get("provider", ""), request.args.get("ticker", ""), request.args.get("tf", ""),
            frm_ms=_int_arg("from"), to_ms=_int_arg("to"), limit=_int_arg("limit"),
        ))

    @app.route("/api/chart/calendar")
    def api_chart_calendar():
        return _chart_call(lambda svc: svc.calendar(
            request.args.get("provider", ""), request.args.get("ticker", ""),
            _int_arg("from") or 0, _int_arg("to") or 0,
        ))

    @app.route("/api/pine/manifest")
    def api_pine_manifest():
        return jsonify(pine.manifest())

    @app.route("/api/pine/scripts", methods=["GET"])
    def api_pine_list():
        return jsonify(pine.list())

    @app.route("/api/pine/scripts/<sid>", methods=["GET", "PUT", "DELETE"])
    def api_pine_script(sid):
        if request.method != "GET" and not _is_loopback(request.remote_addr):
            # Scripts execute in every viewer's browser, so only this machine may change them.
            return jsonify({"error": "Pine scripts can only be edited from this computer"}), 403
        try:
            if request.method == "GET":
                return Response(pine.get(sid), mimetype="text/plain; charset=utf-8")
            if request.method == "DELETE":
                pine.delete(sid)
                return jsonify({"ok": True})
            body = request.get_json(silent=True) or {}
            return jsonify(pine.save(sid, body.get("source", "")))
        except KeyError:
            abort(404)
        except PineStoreError as exc:
            return jsonify({"error": str(exc)}), 400

    @app.route("/api/pine/slug")
    def api_pine_slug():
        try:
            return jsonify({"id": slugify(request.args.get("name", ""))})
        except PineStoreError as exc:
            return jsonify({"error": str(exc)}), 400
