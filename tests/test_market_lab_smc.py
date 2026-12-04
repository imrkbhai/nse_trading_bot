import pandas as pd
import pytest

from market.market_lab_smc import analyze_smart_money


def _bars(rows):
    index = pd.date_range("2026-03-02 09:15", periods=len(rows), freq="5min", tz="Asia/Kolkata")
    return pd.DataFrame(rows, columns=["open", "high", "low", "close"], index=index).assign(volume=100)


def test_smart_money_reports_causal_bos_and_fvg():
    frame = _bars([
        (10, 11, 9, 10), (10, 12, 10, 11), (11, 11.5, 9, 10),
        (10, 10.5, 8, 9), (9, 10, 8.5, 9.5), (9.5, 13, 11, 12.5),
    ])
    result = analyze_smart_money(frame, swing_bars=1)
    assert result["bias"] == "bullish"
    assert any(event["kind"] in {"BOS", "CHoCH"} for event in result["events"])
    assert result["fair_value_gaps"]
    assert result["indicators"]["vwap"] is not None
    assert result["levels"]["opening_range_high"] == 12


def test_smart_money_validates_inputs_and_empty_history():
    with pytest.raises(ValueError, match="swing_bars"):
        analyze_smart_money(pd.DataFrame(), swing_bars=0)
    with pytest.raises(ValueError, match="OHLC data"):
        analyze_smart_money(pd.DataFrame({"close": [1]}))
    result = analyze_smart_money(pd.DataFrame(columns=["open", "high", "low", "close"]))
    assert result["events"] == []
    assert result["bias"] == "neutral"
