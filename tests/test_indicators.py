import numpy as np
import pandas as pd

from indicators import technical


def _bars():
    return (pd.Series([10.0, 12.0, 11.0]), pd.Series([8.0, 9.0, 7.0]), pd.Series([9.0, 11.0, 8.0]))


def test_true_range_and_atr_follow_wilder_convention():
    high, low, close = _bars()
    # Bar 0 has no previous close: TR = H-L = 2. Bar 1: max(3, |12-9|, |9-9|) = 3. Bar 2: max(4, 0, 4) = 4.
    assert technical.true_range(high, low, close).tolist() == [2.0, 3.0, 4.0]
    # Wilder smoothing with period 2 (alpha 0.5): 2 -> 2.5 -> 3.25.
    assert technical.atr(high, low, close, 2).tolist() == [2.0, 2.5, 3.25]
    assert technical.atr_mean(high, low, close, 2) == 3.5
    assert technical.atr_mean(high.iloc[:1], low.iloc[:1], close.iloc[:1], 14) == 2.0


def test_vwap_waits_for_volume():
    high, low, close = _bars()
    out = technical.vwap(high, low, close, pd.Series([0.0, 10.0, 30.0]))
    assert np.isnan(out.iloc[0])
    assert out.iloc[1] == 32 / 3
    assert out.iloc[2] == (32 / 3 * 10 + 26 / 3 * 30) / 40
