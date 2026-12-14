from market.smart_money import compute, gather, score_cash, score_pcr, score_vix


def test_scores_and_missing_inputs_are_reweighted():
    assert score_cash(3412.23) == 84.1
    assert score_cash(-9000) == 0.0
    assert score_pcr(0.75) == 37.5
    assert score_vix(14.97) == 88.1

    full = compute({"fii_cash": {"score": 80}, "dii_cash": {"score": 40}, "pcr": {"score": 50},
                    "vix": {"score": 50}, "fii_futures": {"score": 50}, "breadth": {"score": 50}})
    assert full["score"] == 57.0 and full["label"] == "Neutral" and full["missing"] == []

    # Only FII cash (0.30) and PCR (0.15) available: rescaled over 0.45 < 0.5 -> not enough data.
    thin = compute({"fii_cash": {"score": 90}, "pcr": {"score": 90}})
    assert thin["score"] is None and set(thin["missing"]) == {"dii_cash", "vix", "fii_futures", "breadth"}

    partial = compute({"fii_cash": {"score": 90}, "dii_cash": {"score": 90}, "pcr": {"score": 90}})
    assert partial["score"] == 90.0 and partial["label"] == "Strong Bullish"


def test_gather_reads_live_payloads_and_survives_a_failing_source():
    ctx = {"fii_dii": [{"category": "FII", "net": 3412.23, "date": "09-Dec-2026"},
                       {"category": "DII", "net": -654.44, "date": "09-Dec-2026"}],
           "options": {"pcr": 0.75, "vix": 14.97}, "errors": {"fii_dii": "NSE unavailable (HTTP 503)"}}
    parts = {"latest": {"date": "2026-12-14", "participants": {"FII": {"fut_idx_long_pct": 26.25}}}}

    def broken():
        raise RuntimeError("down")

    out = gather(lambda: ctx, lambda: parts, broken)
    by = {p["key"]: p for p in out["parts"]}
    assert by["fii_cash"]["score"] == 84.1 and by["dii_cash"]["score"] == 43.5
    assert by["fii_futures"]["score"] == 26.2 and by["fii_futures"]["as_of"] == "2026-12-14"
    assert out["missing"] == ["breadth"]
    assert any("breadth" in e for e in out["errors"]) and any("HTTP 503" in e for e in out["errors"])
    assert out["score"] is not None
