import json
from types import SimpleNamespace

import pytest

import market.screener as sc
from market.screener import ScreenerError, build_request, interpret, parse_rules, run, validate


def filt(spec):
    return [(f["field"], f["op"], f["value"]) + ((f["of"],) if "of" in f else ()) for f in spec["filters"]]


def test_phrase_parser_on_the_example_request():
    spec, _ = parse_rules("NIFTY 500 stocks above their 200-day average, RSI under 40, volume up 2x today")
    assert spec["universe"] == "nifty500"
    assert filt(spec) == [("price", ">", "sma200"), ("rsi", "<", 40.0), ("rel_volume", ">=", 2.0)]
    assert spec["sort"] == {"field": "rsi", "order": "asc"}


def test_phrase_parser_edge_cases():
    spec, _ = parse_rules("rsi under 20 smallcap 250")          # "under 20 sma..." is not a moving average
    assert (spec["universe"], filt(spec)) == ("smallcap250", [("rsi", "<", 20.0)])
    spec, _ = parse_rules("top 10 gainers in nifty 50 up more than 2% today")
    assert (spec["universe"], spec["limit"], spec["sort"]["field"]) == ("nifty50", 10, "change_pct")
    assert filt(spec) == [("change_pct", ">", 2.0)]
    spec, _ = parse_rules("bank stocks within 5% of their 52-week high, market cap above 50 thousand crore")
    assert filt(spec) == [("price", "within_pct", 5.0, "high_52w"), ("market_cap_cr", ">", 50000.0)]
    spec, notes = parse_rules("show me something nice")
    assert spec["filters"] == [] and notes


def test_validation_rejects_anything_outside_the_whitelist():
    for bad in ({"universe": "nasdaq"}, {"filters": [{"field": "close; drop", "op": ">", "value": 1}]},
                {"filters": [{"field": "rsi", "op": "matches", "value": 1}]},
                {"filters": [{"field": "rsi", "op": ">", "value": "RSI)"}]},
                {"filters": [{"field": "price", "op": "within_pct", "value": 5}]},
                {"sort": {"field": "rsi", "order": "sideways"}}):
        with pytest.raises(ScreenerError):
            validate(bad)
    assert validate({"limit": 1000})["limit"] == 100


def test_request_mapping_scales_market_cap_and_compares_fields():
    spec = validate({"universe": "bank", "filters": [
        {"field": "price", "op": ">", "value": "sma200"},
        {"field": "market_cap_cr", "op": ">", "value": 20000},
        {"field": "rsi", "op": "between", "value": [60, 40]}]})
    body = build_request(spec)["body"]
    assert body["symbols"] == {"symbolset": ["SYML:NSE;BANKNIFTY"]}
    assert {"left": "close", "operation": "greater", "right": "SMA200"} in body["filter"]
    assert {"left": "market_cap_basic", "operation": "greater", "right": 20000 * 1e7} in body["filter"]
    assert {"left": "RSI", "operation": "in_range", "right": [40.0, 60.0]} in body["filter"]
    assert "markets" not in body
    allnse = build_request(validate({"universe": "all"}))["body"]
    assert {"left": "exchange", "operation": "equal", "right": "NSE"} in allnse["filter"]


def test_run_applies_local_within_pct_filter():
    spec = validate({"filters": [{"field": "price", "op": "within_pct", "value": 3, "of": "high_52w"}], "limit": 5})
    cols = build_request(spec)["columns"]

    def row(sym, close, hi):
        d = {c: None for c in cols} | {"name": sym, "close": close, "price_52_week_high": hi}
        return {"s": f"NSE:{sym}", "d": [d[c] for c in cols]}

    data = {"totalCount": 2, "data": [row("NEAR", 98, 100), row("FAR", 80, 100)]}
    out = run(spec, post=lambda url, json, timeout: SimpleNamespace(json=lambda: data, raise_for_status=lambda: None))
    assert [r["symbol"] for r in out["rows"]] == ["NEAR"]


def test_ai_translation_is_validated_and_falls_back(monkeypatch):
    monkeypatch.setenv("SCREENER_LLM_MODEL", "test-model")
    monkeypatch.setenv("SCREENER_LLM_BASE_URL", "http://localhost:11434/v1")
    sent = {}

    def ok(url, json, headers, timeout):
        sent.update(url=url, body=json, headers=headers)
        content = '{"universe": "it", "filters": [{"field": "rsi", "op": "<", "value": 35}]}'
        return SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": {"content": content}}]})

    r = interpret("oversold IT stocks", post=ok)
    assert r["engine"] == "AI (test-model)" and r["spec"]["universe"] == "it"
    assert sent["url"] == "http://localhost:11434/v1/chat/completions" and "Authorization" not in sent["headers"]

    def bad(url, json, headers, timeout):
        content = '{"universe": "it", "filters": [{"field": "secret_column", "op": ">", "value": 1}]}'
        return SimpleNamespace(status_code=200, json=lambda: {"choices": [{"message": {"content": content}}]})

    r = interpret("IT stocks with rsi under 35", post=bad)
    assert r["engine"] == "Built-in phrase parser" and "AI translation failed" in r["notes"][0]
    assert filt(r["spec"]) == [("rsi", "<", 35.0)]


def test_routes(monkeypatch):
    from dashboard.app import create_app

    monkeypatch.delenv("SCREENER_LLM_MODEL", raising=False)
    monkeypatch.setattr(sc, "run", lambda spec, post=None: {"rows": [], "matched": 0, "columns": [], "source": "test"})
    client = create_app().test_client()
    assert "AI Screener" in client.get("/screener").get_data(as_text=True)
    assert 'href="/screener"' in client.get("/market").get_data(as_text=True)
    data = client.post("/api/screener", json={"query": "nifty 50 rsi above 60"}).get_json()
    assert data["spec"]["universe"] == "nifty50" and data["engine"] == "Built-in phrase parser"
    edited = client.post("/api/screener", json={"spec": {"universe": "it", "filters": []}}).get_json()
    assert edited["engine"] == "Edited filters"
    assert client.post("/api/screener", json={"spec": {"universe": "nope"}}).status_code == 400
    assert client.post("/api/screener", json={"query": ""}).status_code == 400
    remote = client.post("/api/screener", data=json.dumps({"query": "x"}), content_type="application/json",
                         environ_base={"REMOTE_ADDR": "203.0.113.9"})
    assert remote.status_code == 403
