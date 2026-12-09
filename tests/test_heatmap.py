from types import SimpleNamespace

from dashboard.app import create_app
from market.heatmap import BASKETS, HeatmapService, build_heatmap, parse_members, tv_ticker

CSV = ('Company Name,Industry,Symbol,Series,ISIN Code\n'
       'Bajaj Auto Ltd.,Automobile,BAJAJ-AUTO,EQ,INE917I01010\n'
       'Mahindra & Mahindra Ltd.,Automobile,M&M,EQ,INE101A01026\n'
       '"Foo, Bar Ltd.",Automobile,FOO,EQ,INE000000000\n')


def test_parse_members_and_tradingview_tickers():
    rows = parse_members(CSV)
    assert [r["symbol"] for r in rows] == ["BAJAJ-AUTO", "M&M", "FOO"]
    assert rows[2]["name"] == "Foo, Bar Ltd."
    assert tv_ticker("BAJAJ-AUTO") == "NSE:BAJAJ_AUTO" and tv_ticker("M&M") == "NSE:M&M"


def test_build_heatmap_counts_breadth_and_falls_back_to_member_average():
    members = {"nifty50": [{"symbol": "A", "name": "A Ltd"}, {"symbol": "B", "name": "B Ltd"}],
               "auto": [{"symbol": "A", "name": "A Ltd"}, {"symbol": "C", "name": "C Ltd"}]}
    quotes = {"NSE:A": {"close": 100, "change": 2.0}, "NSE:B": {"close": 50, "change": -1.0},
              "NSE:C": {"close": 10, "change": 1.0}}
    index = {"NSE:NIFTY50-INDEX": {"ltp": 25000.0, "change_pct": 0.4}}
    tiles = {t["key"]: t for t in build_heatmap(members, quotes, index)}
    n50 = tiles["nifty50"]
    assert (n50["ltp"], n50["change_pct"], n50["advances"], n50["declines"]) == (25000.0, 0.4, 1, 1)
    assert [s["symbol"] for s in n50["stocks"]] == ["A", "B"]          # sorted by % change
    auto = tiles["auto"]
    assert auto["source"] == "members" and auto["ltp"] is None and auto["change_pct"] == 1.5
    assert "it" not in tiles                                            # no members -> no tile


def test_service_downloads_members_once_and_caches_quotes():
    downloads, scans = [], []

    def get(url, **kw):
        downloads.append(url)
        return SimpleNamespace(text=CSV, raise_for_status=lambda: None)

    def fetch(tickers):
        scans.append(tickers)
        return {t: {"close": 10, "change": 0.5} for t in tickers}

    svc = HeatmapService(lambda: {}, lambda: True, get=get, fetch_quotes=fetch, cache_file=None)
    first = svc.snapshot()
    assert first["status"] == "ok" and first["market_open"] is True
    assert len(first["tiles"]) == len(BASKETS) and len(downloads) == len(BASKETS)
    assert svc.snapshot() is first and len(scans) == 1                 # served from the 15 s cache
    assert len(scans[0]) == 3                                            # each stock asked for once


def test_service_keeps_last_map_when_refresh_fails(monkeypatch):
    calls = {"n": 0}

    def fetch(tickers):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("down")
        return {t: {"close": 10, "change": 0.5} for t in tickers}

    get = lambda url, **kw: SimpleNamespace(text=CSV, raise_for_status=lambda: None)
    svc = HeatmapService(lambda: {}, lambda: False, get=get, fetch_quotes=fetch, cache_file=None)
    assert svc.snapshot()["status"] == "ok"
    monkeypatch.setattr("market.heatmap.QUOTES_TTL", 0)
    stale = svc.snapshot()
    assert stale["status"] == "stale" and stale["tiles"]


def test_heatmap_routes():
    heat = SimpleNamespace(snapshot=lambda: {"status": "ok", "tiles": [], "market_open": False})
    india = SimpleNamespace(snapshot=lambda: {}, quotes=lambda: {})
    client = create_app(india_market=india, heatmap=heat).test_client()
    assert client.get("/api/market/heatmap").get_json()["status"] == "ok"
    page = client.get("/heatmap")
    assert page.status_code == 200 and b"NSE Heatmap" in page.data
    assert b'class="gn-menu-item gn-active" role="menuitem" href="/heatmap"' in page.data  # Trade menu item
    assert b'role="menuitem" href="/heatmap"' in client.get("/fii-dii").data  # in the shared header's Trade menu
    assert b'id="heatmapBtn" title="Open the NSE sector heatmap"' in client.get("/market").data
