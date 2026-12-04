import threading
import time
from datetime import datetime, timezone
from unittest.mock import Mock

from market.market_lab import MarketLabService, parse_fno_universe


def test_parse_fno_universe_filters_non_equity_and_duplicates():
    result = parse_fno_universe({"data": {"data": [
        {"symbol": "TCS", "series": "EQ", "companyName": "Tata Consultancy"},
        {"symbol": "TCS", "series": "EQ"},
        {"symbol": "NIFTY", "series": "INDEX"},
    ]}})
    assert result == [{"symbol": "TCS", "name": "Tata Consultancy", "industry": ""}]


def test_market_lab_quotes_all_fno_symbols_in_fyers_batches():
    members = [{"symbol": f"S{i}", "name": f"Stock {i}", "industry": "Test"} for i in range(51)]
    get = Mock()
    get.return_value.raise_for_status.return_value = None
    get.return_value.json.return_value = {
        "data": {"data": [{"symbol": row["symbol"], "series": "EQ", "companyName": row["name"]}
                          for row in members]}
    }
    client = Mock()

    def quotes(*, data):
        symbols = data["symbols"].split(",")
        return {"s": "ok", "d": [
            {"s": "ok", "n": symbol, "v": {"lp": 100, "chp": 1.0, "ch": 1}}
            for symbol in symbols
        ]}

    started = threading.Event()
    release = threading.Event()

    def delayed_quotes(*, data):
        started.set()
        assert release.wait(timeout=2)
        return quotes(data=data)

    client.fyers.quotes.side_effect = delayed_quotes
    service = MarketLabService(client, lambda: True, get=get,
                               now=lambda: datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc))
    result = service.snapshot()

    assert result["status"] == "loading"
    assert started.wait(timeout=2)
    release.set()
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        result = service.snapshot()
        if result["status"] == "ok":
            break
        time.sleep(0.01)

    assert result["status"] == "ok"
    assert result["universe_count"] == 51
    assert result["quoted_count"] == 51
    assert client.fyers.quotes.call_count == 2
    assert result["stocks"][0]["source"] == "Fyers"
