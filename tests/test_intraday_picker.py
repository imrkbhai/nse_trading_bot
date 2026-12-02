from datetime import datetime

from market.india_market import IST
from market.intraday_picker import (IntradayPicker, build_picks, evaluate, score_side, session_fraction)


def quote(**kw):
    q = {"close": 1000.0, "open": 990.0, "high": 1005.0, "low": 985.0, "volume": 1_000_000.0, "change": 1.0,
         "SMA5": 995.0, "SMA10": 970.0, "SMA20": 920.0, "SMA5[1]": 990.0, "SMA20[1]": 918.0, "RSI": 62.0,
         "MACD.macd": 12.0, "MACD.signal": 8.0, "MACD.macd[1]": 11.0, "MACD.signal[1]": 7.0, "ATR": 20.0,
         "average_volume_10d_calc": 1_000_000.0, "VWAP|5": 995.0, "EMA20|5": 997.0, "RSI|5": 60.0, "_pace": 1.0}
    q.update(kw)
    return q


def mirror(q):
    """Same setup reflected around 1000: a downtrend that should score identically for shorts."""
    out = dict(q)
    for k in ("close", "open", "high", "low", "SMA5", "SMA10", "SMA20", "SMA5[1]", "SMA20[1]", "VWAP|5", "EMA20|5"):
        out[k] = 2000 - q[k]
    for k in ("MACD.macd", "MACD.signal", "MACD.macd[1]", "MACD.signal[1]", "change"):
        out[k] = -q[k]
    out["RSI"] = 100 - q["RSI"]
    return out


def test_session_fraction():
    assert session_fraction(datetime(2025, 11, 17, 8, 0, tzinfo=IST)) == 1.0
    assert abs(session_fraction(datetime(2025, 11, 17, 12, 22, 30, tzinfo=IST)) - 0.5) < 0.01
    assert session_fraction(datetime(2025, 11, 17, 9, 16, tzinfo=IST)) == 0.05


def test_strong_uptrend_scores_high_long_and_low_short():
    q = quote()
    long_score, trend, reasons, _ = score_side(q, 1)
    short_score, _, _, short_risks = score_side(q, -1)
    assert trend == "strong bull" and long_score >= 70
    assert short_score < 40
    assert any("trend is against" in r for r in short_risks)


def test_short_side_mirrors_long():
    q = quote()
    assert score_side(q, 1)[0] == score_side(mirror(q), -1)[0]
    assert score_side(mirror(q), -1)[1] == "strong bear"


def test_chasing_is_penalised():
    near = score_side(quote(), 1)[0]
    stretched, _, _, risks = score_side(quote(close=1100.0, **{"VWAP|5": 1090.0, "EMA20|5": 1095.0}), 1)
    assert stretched < near
    assert any("do not chase" in r for r in risks)


def test_heavy_volume_against_you_scores_zero_volume_points():
    with_you = score_side(quote(_pace=2.0, change=1.0), 1)[0]
    against = score_side(quote(_pace=2.0, change=-1.0), 1)[0]
    assert with_you - against == 12


def test_buy_needs_intraday_trigger():
    assert evaluate("ABC", "Abc Ltd", quote()).signal == "BUY"
    below_vwap = evaluate("ABC", "Abc Ltd", quote(**{"VWAP|5": 1005.0}))
    assert below_vwap.signal == "WATCH"
    assert any("VWAP" in r for r in below_vwap.risks)


def test_sell_signal_levels():
    p = evaluate("XYZ", "Xyz Ltd", mirror(quote()))
    assert p.side == "SHORT" and p.signal == "SELL"
    assert p.stop > p.entry > p.target
    assert abs((p.entry - p.target) - 2 * (p.stop - p.entry)) < 0.02


def test_long_stop_is_below_entry_and_target_is_2r():
    p = evaluate("ABC", "Abc Ltd", quote())
    assert p.stop < p.entry < p.target
    assert p.stop == 993.0            # 1000 - 0.35 * ATR 20 is further than VWAP 995
    assert p.target == 1014.0


def test_build_picks_filters_illiquid_and_missing_and_sorts():
    raw = lambda **kw: {k: v for k, v in quote(**kw).items() if k != "_pace"}
    quotes = {
        "NSE:GOOD": raw(),
        "NSE:WATCHME": raw(**{"VWAP|5": 1005.0}),
        "NSE:TINY": raw(average_volume_10d_calc=1000.0),
        "NSE:BROKEN": raw(SMA20=None),
        "NSE:BAJAJ_AUTO": {k: v for k, v in mirror(quote()).items() if k != "_pace"},
    }
    universe = [{"symbol": s, "name": s} for s in ("WATCHME", "GOOD", "TINY", "BROKEN", "BAJAJ-AUTO", "MISSING")]
    out = build_picks(universe, quotes, datetime(2025, 11, 17, 16, 0, tzinfo=IST))
    assert out["scanned"] == 3
    assert [p["symbol"] for p in out["longs"]] == ["GOOD", "WATCHME"]
    assert [p["symbol"] for p in out["shorts"]] == ["BAJAJ-AUTO"]
    assert out["signals"] == 2


def test_picker_caches_and_keeps_last_good_result():
    calls = []

    def fetch(tickers):
        calls.append(tickers)
        if len(calls) > 1:
            raise RuntimeError("boom")
        return {"NSE:GOOD": {k: v for k, v in quote().items() if k != "_pace"}}

    picker = IntradayPicker(lambda: [{"symbol": "GOOD", "name": "Good"}], lambda: True, fetch=fetch)
    first = picker.snapshot()
    assert first["status"] == "ok" and first["longs"][0]["symbol"] == "GOOD"
    assert picker.snapshot() is first and len(calls) == 1
    picker._at = 0.0
    stale = picker.snapshot()
    assert stale["status"] == "stale" and stale["longs"] == first["longs"]
