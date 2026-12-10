from market.global_cues import GlobalCuesService, build_cues


def rows(**moves):
    """Scanner rows keyed by TradingView symbol: {symbol: (close, change_pct)}."""
    return {sym: {"close": close, "change": chg} for sym, (close, chg) in moves.items()}


def test_tally_marks_supportive_and_adverse_moves_and_gift_premium():
    data = rows(**{
        "NSEIX:NIFTY1!": (26100.0, 0.5),   # supportive, counts twice
        "SP:SPX": (7258.0, 1.0),           # supportive
        "TVC:US10Y": (5.0, 2.0),           # yield up 2% of itself: adverse
        "CBOE:VIX": (20.0, -0.1),          # under the flat threshold
        "OANDA:XAUUSD": (3780.0, 1.5),     # informational only
    })
    out = build_cues(data, nifty_close=26000.0)
    by_id = {c["id"]: c for c in out["cues"]}
    assert by_id["GIFTNIFTY"]["effect"] == "supportive"
    assert by_id["GIFTNIFTY"]["vs_nifty"] == 100.0
    assert by_id["US10Y"]["effect"] == "adverse"
    assert by_id["US10Y"]["change_bps"] == round((5.0 - 5.0 / 1.02) * 100, 1)
    assert by_id["VIX"]["effect"] == "neutral"
    assert by_id["GOLD"]["effect"] == "neutral"
    assert out["score"] == 2 + 1 - 1
    assert out["label"] == "Mixed"


def test_strong_risk_off_label_and_missing_quotes_skipped():
    data = rows(**{"NSEIX:NIFTY1!": (25800.0, -1.2), "SP:SPX": (7000.0, -2.0), "NASDAQ:IXIC": (23000.0, -2.5),
                   "TVC:DXY": (106.0, 0.8), "CBOE:VIX": (28.0, 15.0)})
    out = build_cues(data)
    assert out["label"] == "Risk-off"
    assert "vs_nifty" not in out["cues"][0]
    assert {c["id"] for c in out["cues"]} == {"GIFTNIFTY", "SP500", "NASDAQ", "DXY", "VIX"}


def test_service_survives_a_failing_screener_and_does_not_cache_empty_results():
    calls = []

    def fetch(screener, symbols):
        calls.append(screener)
        if screener == "futures":
            raise ConnectionError("blocked")
        return {s: {"close": 100.0, "change": 0.5} for s in symbols}

    svc = GlobalCuesService(fetch=fetch, nifty_close=lambda: None)
    out = svc.snapshot()
    assert "GIFTNIFTY" not in {c["id"] for c in out["cues"]}
    assert out["errors"] == ["futures: ConnectionError"]
    assert svc.snapshot() is out          # cached

    empty = GlobalCuesService(fetch=lambda s, syms: {}, nifty_close=lambda: None)
    assert empty.snapshot()["label"] == "No data"
    assert empty._cache is None


def test_market_page_and_route(monkeypatch):
    from dashboard.app import create_app
    import market.global_cues as gc

    class FakeIndia:
        def snapshot(self):
            return {"indices": [{"name": "NIFTY 50", "ltp": 26000.0}]}

    monkeypatch.setattr(gc, "fetch_scanner", lambda screener, symbols: {s: {"close": 26050.0, "change": 1.0} for s in symbols})
    client = create_app(india_market=FakeIndia()).test_client()
    assert 'id="cuesPanel"' in client.get("/market").get_data(as_text=True)
    data = client.get("/api/market/global-cues").get_json()
    assert data["source"].startswith("TradingView")
    assert len(data["cues"]) == len(gc.CUES)
    assert data["cues"][0]["vs_nifty"] == 50.0
