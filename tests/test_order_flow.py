from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from market.order_flow import OrderFlowRecorder, Tick, build_bars, classify, nearest_futures

IST = ZoneInfo("Asia/Kolkata")


def ts(hh, mm, ss=0, day=date(2026, 12, 14)):
    return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=IST).timestamp()


def test_classify_uses_prevailing_quote_then_tick_rule_and_skips_quote_only_updates():
    ticks = [Tick(ts(9, 20), 100.0, 1000, 99.9, 100.1),
             Tick(ts(9, 20, 1), 100.1, 1050, 100.0, 100.2),   # at the prior ask: buy 50
             Tick(ts(9, 20, 2), 100.0, 1050, 99.9, 100.1),    # price moved, no volume: ignored
             Tick(ts(9, 20, 3), 99.9, 1080, 99.8, 100.0),     # at the prior bid: sell 30
             Tick(ts(9, 20, 4), 99.95, 1100, 99.9, 100.0),    # between bid/ask, up-tick: buy 20
             Tick(ts(9, 20, 5), 99.95, 1110, 99.9, 100.0)]    # between, unchanged: previous side (buy)
    assert [(dv, side) for _, _, dv, side in classify(ticks)] == [(50, 1), (30, -1), (20, 1), (10, 1)]


def test_bars_delta_poc_imbalance_and_daily_cumulative_reset():
    t = [Tick(ts(9, 15), 100.0, 0, 99.9, 100.1),
         Tick(ts(9, 16), 100.1, 300, 100.0, 100.2),            # buy 300 @100 row
         Tick(ts(9, 17), 95.0, 340, 95.0, 95.2),               # sell 40 @95 row (prev bid 100.0 > 95)
         Tick(ts(9, 21), 101.0, 400, 100.9, 101.2),            # next 5m bar: buy 60
         Tick(ts(15, 31), 102.0, 900, 101.9, 102.1),           # after the close: ignored
         Tick(ts(9, 15, day=date(2026, 12, 15)), 103.0, 10, 102.9, 103.1),     # new day: counter resets
         Tick(ts(9, 16, day=date(2026, 12, 15)), 102.9, 30, 102.9, 103.1)]     # sell 20
    bars = build_bars(t, tf_minutes=5, row=5.0)
    assert [(b["buy"], b["sell"], b["delta"], b["cum_delta"]) for b in bars] == [
        (300, 40, 260, 260), (60, 0, 60, 320), (0, 20, -20, -20)]
    first = bars[0]
    assert first["poc"] == 100.0
    by_price = {lv["price"]: lv for lv in first["levels"]}
    assert by_price[100.0]["buy_imb"] is True          # 300 bought at 100 vs 40 sold one row lower (95)
    assert by_price[95.0]["sell_imb"] is False         # 40 sold vs 300 bought one row higher


def test_recorder_writes_ticks_and_reloads_them(tmp_path):
    rec = OrderFlowRecorder(lambda: "x:y", ["NIFTY"], data_dir=tmp_path)
    rec._day = date(2026, 12, 14)
    msg = {"type": "sf", "symbol": "NSE:NIFTY26DECFUT", "ltp": 25948.7, "vol_traded_today": 1000,
           "exch_feed_time": ts(10, 0), "bid_price": 25948.0, "ask_price": 25948.8}
    rec.on_message(msg)
    rec.on_message(dict(msg))                                    # duplicate snapshot: not stored twice
    rec.on_message({**msg, "vol_traded_today": 1065, "ltp": 25948.8})
    rec.on_message({"type": "sub", "code": 200})                 # control messages ignored
    rec._disconnect()
    assert len((tmp_path / "NIFTY26DECFUT_20261214.jsonl").read_text().splitlines()) == 2
    fresh = OrderFlowRecorder(lambda: "x:y", ["NIFTY"], data_dir=tmp_path)
    assert [t.vol for t in fresh.load("NSE:NIFTY26DECFUT", date(2026, 12, 14))] == [1000, 1065]
    assert fresh.recorded()[0]["symbol"] == "NSE:NIFTY26DECFUT"


def test_nearest_futures_picks_the_closest_unexpired_contract():
    rows = [
        ["1", "NIFTY 25 Nov 26 FUT", "", "", "", "", "", "", str(int(ts(15, 30, day=date(2026, 11, 25)))), "NSE:NIFTY26NOVFUT", "", "", "", "NIFTY"],
        ["2", "NIFTY 29 Dec 26 FUT", "", "", "", "", "", "", str(int(ts(15, 30, day=date(2026, 12, 29)))), "NSE:NIFTY26DECFUT", "", "", "", "NIFTY"],
        ["3", "NIFTY 25 Jan 27 FUT", "", "", "", "", "", "", str(int(ts(15, 30, day=date(2027, 1, 25)))), "NSE:NIFTY27JANFUT", "", "", "", "NIFTY"],
        ["4", "NIFTY 26000 CE", "", "", "", "", "", "", str(int(ts(15, 30, day=date(2026, 12, 16)))), "NSE:NIFTY26D1626000CE", "", "", "", "NIFTY"],
    ]
    text = "\n".join(",".join(r) for r in rows)
    fake = lambda url, timeout: SimpleNamespace(text=text, raise_for_status=lambda: None)
    assert nearest_futures(["NIFTY", "BANKNIFTY"], today=date(2026, 12, 14), get=fake) == {"NIFTY": "NSE:NIFTY26DECFUT"}


def test_route_and_page(tmp_path, monkeypatch):
    import market.order_flow as of
    from dashboard.app import create_app

    rec = OrderFlowRecorder(lambda: "x:y", ["NIFTY"], data_dir=tmp_path)
    rec._day = date(2026, 12, 14)
    for i, (px, vol) in enumerate([(100.0, 0), (100.1, 300), (95.0, 340)]):
        rec.on_message({"type": "sf", "symbol": "NSE:NIFTY26DECFUT", "ltp": px, "vol_traded_today": vol,
                        "exch_feed_time": ts(9, 15 + i), "bid_price": px - 0.1, "ask_price": px + 0.1})
    rec._disconnect()
    rec._ticks.clear()
    rec._day = None
    monkeypatch.setattr(of, "_recorder", rec)
    client = create_app().test_client()
    assert "Order Flow" in client.get("/orderflow").get_data(as_text=True)
    assert 'href="/orderflow"' in client.get("/market").get_data(as_text=True)
    data = client.get("/api/orderflow?symbol=NSE:NIFTY26DECFUT&date=2026-12-14&tf=5").get_json()
    assert data["ticks"] == 3 and data["row"] == 5.0
    assert data["bars"][0]["delta"] == 300 - 40
    assert client.get("/api/orderflow?tf=7").status_code == 400


def test_recorder_switch_starts_stops_and_remembers_the_choice(tmp_path, monkeypatch):
    import market.order_flow as of
    from config import Config
    from dashboard.app import create_app

    rec = OrderFlowRecorder(lambda: "x:y", ["NIFTY"], data_dir=tmp_path)
    calls = []
    monkeypatch.setattr(rec, "start", lambda: calls.append("start"))
    monkeypatch.setattr(rec, "stop", lambda: calls.append("stop"))
    monkeypatch.setattr(of, "_recorder", rec)
    monkeypatch.setattr(of, "SETTINGS_FILE", tmp_path / "orderflow_settings.json")
    monkeypatch.setattr(Config, "ORDERFLOW_ENABLED", False)
    client = create_app().test_client()

    off = client.get("/api/orderflow").get_json()
    assert off["enabled"] is False and off["status"]["message"].startswith("Recorder off")
    on = client.post("/api/orderflow/recorder", json={"enabled": True}).get_json()
    assert on["enabled"] is True and on["status"]["state"] == "starting" and calls == ["start"]
    assert of.recorder_enabled(False) is True                       # saved: survives a restart
    assert client.get("/api/orderflow").get_json()["enabled"] is True
    assert client.post("/api/orderflow/recorder", json={"enabled": False}).get_json()["enabled"] is False
    assert calls == ["start", "stop"] and of.recorder_enabled(True) is False
    assert client.post("/api/orderflow/recorder", json={"enabled": "yes"}).status_code == 400
