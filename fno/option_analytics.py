"""Read-only option pricing and expiry-payoff analytics."""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Iterable, Optional

RISK_FREE_RATE = 0.065
SECONDS_PER_YEAR = 365.0 * 24 * 60 * 60

_STRATEGIES = {
    "long_call": ("Bullish", [("CE", "BUY", 1, 0)]),
    "bull_call_spread": ("Bullish", [("CE", "BUY", 1, 0), ("CE", "SELL", 1, 2)]),
    "bull_put_spread": ("Bullish", [("PE", "SELL", 1, 0), ("PE", "BUY", 1, -2)]),
    "put_credit_spread": ("Bullish", [("PE", "SELL", 1, 1), ("PE", "BUY", 1, -1)]),
    "synthetic_long": ("Bullish", [("CE", "BUY", 1, 0), ("PE", "SELL", 1, 0)]),
    "covered_call": ("Bullish", [("UNDERLYING", "BUY", 1, 0), ("CE", "SELL", 1, 0)]),
    "collar": ("Bullish", [("UNDERLYING", "BUY", 1, 0), ("PE", "BUY", 1, -1), ("CE", "SELL", 1, 1)]),
    "strap": ("Bullish", [("CE", "BUY", 2, 0), ("PE", "BUY", 1, 0)]),
    "jade_lizard": ("Bullish", [("PE", "SELL", 1, -2), ("CE", "SELL", 1, 1), ("CE", "BUY", 1, 3)]),
    "long_put": ("Bearish", [("PE", "BUY", 1, 0)]),
    "bear_put_spread": ("Bearish", [("PE", "BUY", 1, 0), ("PE", "SELL", 1, -2)]),
    "bear_call_spread": ("Bearish", [("CE", "SELL", 1, 0), ("CE", "BUY", 1, 2)]),
    "put_debit_spread": ("Bearish", [("PE", "BUY", 1, 1), ("PE", "SELL", 1, -1)]),
    "call_credit_spread": ("Bearish", [("CE", "SELL", 1, 2), ("CE", "BUY", 1, 4)]),
    "synthetic_short": ("Bearish", [("PE", "BUY", 1, 0), ("CE", "SELL", 1, 0)]),
    "protective_put": ("Bearish", [("UNDERLYING", "BUY", 1, 0), ("PE", "BUY", 1, 0)]),
    "strip": ("Bearish", [("CE", "BUY", 1, 0), ("PE", "BUY", 2, 0)]),
    "short_straddle": ("Neutral", [("CE", "SELL", 1, 0), ("PE", "SELL", 1, 0)]),
    "short_strangle": ("Neutral", [("CE", "SELL", 1, 2), ("PE", "SELL", 1, -2)]),
    "iron_condor": ("Neutral", [("PE", "BUY", 1, -4), ("PE", "SELL", 1, -2),
                                ("CE", "SELL", 1, 2), ("CE", "BUY", 1, 4)]),
    "iron_butterfly": ("Neutral", [("PE", "BUY", 1, -2), ("PE", "SELL", 1, 0),
                                   ("CE", "SELL", 1, 0), ("CE", "BUY", 1, 2)]),
    "butterfly": ("Neutral", [("CE", "BUY", 1, -2), ("CE", "SELL", 2, 0), ("CE", "BUY", 1, 2)]),
    "calendar_spread": ("Neutral", [("CE", "SELL", 1, 0, 0), ("CE", "BUY", 1, 0, 1)]),
    "double_diagonal": ("Neutral", [("PE", "SELL", 1, -1, 0), ("CE", "SELL", 1, 1, 0),
                                    ("PE", "BUY", 1, -2, 1), ("CE", "BUY", 1, 2, 1)]),
    "long_straddle": ("Volatility", [("CE", "BUY", 1, 0), ("PE", "BUY", 1, 0)]),
    "long_strangle": ("Volatility", [("CE", "BUY", 1, 2), ("PE", "BUY", 1, -2)]),
    "back_spread_call": ("Volatility", [("CE", "SELL", 1, 0), ("CE", "BUY", 2, 2)]),
    "back_spread_put": ("Volatility", [("PE", "SELL", 1, 0), ("PE", "BUY", 2, -2)]),
    "ratio_call_spread": ("Volatility", [("CE", "BUY", 1, 0), ("CE", "SELL", 2, 2)]),
    "ratio_put_spread": ("Volatility", [("PE", "BUY", 1, 0), ("PE", "SELL", 2, -2)]),
    "short_call": ("Volatility", [("CE", "SELL", 1, 0)]),
    "short_put": ("Volatility", [("PE", "SELL", 1, 0)]),
    "broken_wing_butterfly": ("Volatility", [("CE", "BUY", 1, 0), ("CE", "SELL", 2, 2), ("CE", "BUY", 1, 5)]),
    "christmas_tree": ("Volatility", [("CE", "BUY", 1, 0), ("CE", "SELL", 2, 1), ("CE", "BUY", 1, 3)]),
}

STRATEGY_TEMPLATES = [
    {"name": name, "category": spec[0], "legs": len(spec[1])}
    for name, spec in _STRATEGIES.items()
]


def _normal_cdf(value: float) -> float:
    return 0.5 * (1.0 + math.erf(value / math.sqrt(2.0)))


def _normal_pdf(value: float) -> float:
    return math.exp(-0.5 * value * value) / math.sqrt(2.0 * math.pi)


def option_price(spot: float, strike: float, years: float, volatility: float,
                 kind: str, rate: float = RISK_FREE_RATE) -> float:
    """Black-Scholes price; returns intrinsic value at expiry."""
    kind = kind.upper()
    if kind not in {"CE", "PE"} or spot <= 0 or strike <= 0 or years < 0 or volatility < 0:
        raise ValueError("Invalid option pricing inputs")
    if years == 0 or volatility == 0:
        return max(0.0, spot - strike) if kind == "CE" else max(0.0, strike - spot)
    root_t = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + volatility * volatility / 2) * years) / (volatility * root_t)
    d2 = d1 - volatility * root_t
    if kind == "CE":
        return spot * _normal_cdf(d1) - strike * math.exp(-rate * years) * _normal_cdf(d2)
    return strike * math.exp(-rate * years) * _normal_cdf(-d2) - spot * _normal_cdf(-d1)


def implied_volatility(price: float, spot: float, strike: float, years: float,
                       kind: str, rate: float = RISK_FREE_RATE) -> Optional[float]:
    """Solve annualized volatility by bisection; returns None outside no-arbitrage bounds."""
    kind = kind.upper()
    if kind not in {"CE", "PE"} or min(price, spot, strike) < 0 or spot == 0 or strike == 0 or years <= 0:
        return None
    discounted_strike = strike * math.exp(-rate * years)
    lower = max(0.0, spot - discounted_strike) if kind == "CE" else max(0.0, discounted_strike - spot)
    upper = spot if kind == "CE" else discounted_strike
    if price < lower - 1e-8 or price >= upper or price <= 0:
        return None
    low, high = 1e-6, 5.0
    for _ in range(100):
        middle = (low + high) / 2
        estimate = option_price(spot, strike, years, middle, kind, rate)
        if abs(estimate - price) < 1e-7:
            return middle
        if estimate < price:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def greeks(spot: float, strike: float, years: float, volatility: float,
           kind: str, rate: float = RISK_FREE_RATE) -> Optional[dict]:
    """Return delta, gamma, daily theta, vega per volatility point, and rho."""
    kind = kind.upper()
    if kind not in {"CE", "PE"} or min(spot, strike, volatility) <= 0 or years <= 0:
        return None
    root_t = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate + volatility * volatility / 2) * years) / (volatility * root_t)
    d2 = d1 - volatility * root_t
    pdf = _normal_pdf(d1)
    discount = math.exp(-rate * years)
    if kind == "CE":
        delta = _normal_cdf(d1)
        theta = (-spot * pdf * volatility / (2 * root_t) - rate * strike * discount * _normal_cdf(d2)) / 365
        rho = strike * years * discount * _normal_cdf(d2) / 100
    else:
        delta = _normal_cdf(d1) - 1
        theta = (-spot * pdf * volatility / (2 * root_t) + rate * strike * discount * _normal_cdf(-d2)) / 365
        rho = -strike * years * discount * _normal_cdf(-d2) / 100
    return {
        "delta": delta,
        "gamma": pdf / (spot * volatility * root_t),
        "theta_per_day": theta,
        "vega_per_vol_point": spot * pdf * root_t / 100,
        "rho_per_rate_point": rho,
    }


def annualized_historical_volatility(closes: Iterable[float], periods: int) -> Optional[float]:
    """Sample standard deviation of log returns, annualized over 252 sessions."""
    values = [float(value) for value in closes]
    if periods < 2 or len(values) < periods + 1:
        return None
    values = values[-(periods + 1):]
    if any(value <= 0 or not math.isfinite(value) for value in values):
        return None
    returns = [math.log(current / previous) for previous, current in zip(values, values[1:])]
    mean = sum(returns) / len(returns)
    variance = sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
    return math.sqrt(variance * 252)


def oi_directional_signal(chain: dict) -> dict:
    """Return a conservative, read-only CE/PE bias from spot, premium, and nearby OI changes."""
    spot = chain.get("spot") or {}
    source = chain.get("source", "fyers")
    atm = float(chain.get("atm") or 0)
    rows = chain.get("rows") or []
    atm_row = next((row for row in rows if float(row.get("strike") or 0) == atm), None)

    def number(value) -> Optional[float]:
        try:
            converted = float(value)
        except (TypeError, ValueError):
            return None
        return converted if math.isfinite(converted) else None

    strikes = sorted({float(row["strike"]) for row in rows if row.get("strike") is not None})
    intervals = [right - left for left, right in zip(strikes, strikes[1:]) if right > left]
    interval = min(intervals) if intervals else 0
    nearby = [
        row for row in rows
        if interval and abs(float(row["strike"]) - atm) <= interval * 2
    ]

    def oi_change(kind: str) -> Optional[float]:
        key = "ce" if kind == "CE" else "pe"
        values = [
            number((row.get(key) or {}).get("oi_chg_lakh")) for row in nearby
        ]
        available = [value for value in values if value is not None]
        return sum(available) if available else None

    call_oi_change = oi_change("CE")
    put_oi_change = oi_change("PE")
    call = (atm_row or {}).get("ce") or {}
    put = (atm_row or {}).get("pe") or {}
    spot_change_pct = number(spot.get("change_pct"))
    call_change_pct = number(call.get("ltp_chg_pct"))
    put_change_pct = number(put.get("ltp_chg_pct"))

    result = {
        "signal": "WAIT",
        "reason": "No aligned spot, ATM option-premium, and near-ATM OI confirmation.",
        "source": source,
        "oi_window": "ATM ±2 strikes",
        "spot_change_pct": spot_change_pct,
        "call_premium_change_pct": call_change_pct,
        "put_premium_change_pct": put_change_pct,
        "call_oi_change_lakh": call_oi_change,
        "put_oi_change_lakh": put_oi_change,
        "criteria": "Spot move ≥0.25%, ATM option premium ≥0.5%, and opposite-side OI addition/unwinding.",
    }

    if source == "nse_eod":
        result["reason"] = "EOD archive data is not live; wait for live Fyers data."
        return result
    required = (spot_change_pct, call_change_pct, put_change_pct, call_oi_change, put_oi_change)
    if any(value is None for value in required):
        result["reason"] = "Required spot, premium-change, or OI-change data is missing."
        return result
    if (
        spot_change_pct >= 0.25
        and call_change_pct >= 0.5
        and put_oi_change > 0
        and call_oi_change < 0
    ):
        result.update({
            "signal": "BUY_CE",
            "reason": "Spot and ATM call premium are rising; nearby put OI is building while call OI unwinds.",
        })
    elif (
        spot_change_pct <= -0.25
        and put_change_pct >= 0.5
        and call_oi_change > 0
        and put_oi_change < 0
    ):
        result.update({
            "signal": "BUY_PE",
            "reason": "Spot is falling and ATM put premium is rising; nearby call OI is building while put OI unwinds.",
        })
    return result


def _years_to_expiry(expiry_ts: str | int, now: Optional[datetime] = None) -> float:
    expiry = datetime.fromtimestamp(int(expiry_ts), timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(0.0, (expiry - now).total_seconds() / SECONDS_PER_YEAR)


def summarize_chain(chain: dict, expiry_ts: str | int, closes: Iterable[float],
                    rate: float = RISK_FREE_RATE) -> dict:
    """Compute model Greeks, volatility skew, and HV comparison from chain prices."""
    spot = float(chain["spot"]["ltp"])
    strike = float(chain["atm"])
    years = _years_to_expiry(expiry_ts)
    row = next((item for item in chain.get("rows", []) if float(item["strike"]) == strike), {})
    contracts = {}
    for kind, key in (("CE", "ce"), ("PE", "pe")):
        leg = row.get(key) or {}
        premium = float(leg.get("ltp") or 0)
        iv = implied_volatility(premium, spot, strike, years, kind, rate)
        contracts[kind] = {
            "premium": premium or None,
            "implied_volatility": iv,
            "implied_volatility_pct": iv * 100 if iv is not None else None,
            "greeks": greeks(spot, strike, years, iv, kind, rate) if iv is not None else None,
        }
    atm_ivs = [item["implied_volatility"] for item in contracts.values()
               if item["implied_volatility"] is not None]
    atm_iv = sum(atm_ivs) / len(atm_ivs) if atm_ivs else None
    iv_smile = []
    for chain_row in chain.get("rows", []):
        chain_strike = float(chain_row["strike"])
        implied = {}
        for kind, key in (("CE", "ce"), ("PE", "pe")):
            leg = chain_row.get(key) or {}
            premium = float(leg.get("ltp") or 0)
            implied[kind] = implied_volatility(
                premium, spot, chain_strike, years, kind, rate
            )
        call_iv, put_iv = implied["CE"], implied["PE"]
        iv_smile.append({
            "strike": chain_strike,
            "ce_iv_pct": call_iv * 100 if call_iv is not None else None,
            "pe_iv_pct": put_iv * 100 if put_iv is not None else None,
            "put_call_skew_pct_points": (
                (put_iv - call_iv) * 100
                if put_iv is not None and call_iv is not None else None
            ),
        })
    hv = {str(period): annualized_historical_volatility(closes, period) for period in (10, 20, 60)}
    return {
        "spot": spot,
        "atm": strike,
        "years_to_expiry": years,
        "risk_free_rate_pct": rate * 100,
        "contracts": contracts,
        "iv_smile": iv_smile,
        "atm_put_call_skew_pct_points": (
            (contracts["PE"]["implied_volatility"] - contracts["CE"]["implied_volatility"]) * 100
            if contracts["PE"]["implied_volatility"] is not None
            and contracts["CE"]["implied_volatility"] is not None else None
        ),
        "atm_iv_pct": atm_iv * 100 if atm_iv is not None else None,
        "expected_move_points": spot * atm_iv * math.sqrt(years) if atm_iv is not None else None,
        "expected_move_pct": atm_iv * math.sqrt(years) * 100 if atm_iv is not None else None,
        "historical_volatility_pct": {key: value * 100 if value is not None else None for key, value in hv.items()},
        "iv_hv20_ratio": atm_iv / hv["20"] if atm_iv is not None and hv["20"] else None,
    }


def strategy_payoff(chain: dict, name: str, units: int = 1, far_chain: Optional[dict] = None,
                    rate: float = RISK_FREE_RATE) -> dict:
    """Calculate per-unit expiry P&L for a named template; no orders are created."""
    if name not in _STRATEGIES:
        raise ValueError("Unknown strategy template")
    if not isinstance(units, int) or units < 1 or units > 10000:
        raise ValueError("units must be an integer from 1 to 10000")
    category, specs = _STRATEGIES[name]
    spot = float(chain["spot"]["ltp"])
    atm = float(chain["atm"])
    strikes = sorted({float(row["strike"]) for row in chain.get("rows", [])})
    steps = [b - a for a, b in zip(strikes, strikes[1:]) if b > a]
    if not steps:
        raise ValueError("Strike interval unavailable")
    interval = min(steps)
    legs = []
    near_expiry = int(chain.get("selected_expiry") or next(e["ts"] for e in chain["expiries"] if e["ts"]))
    far_expiry = None
    far_years = 0.0
    if any(len(spec) == 5 and spec[4] == 1 for spec in specs):
        if far_chain is None:
            raise ValueError("This template needs the next expiry chain, which is unavailable")
        far_expiry = int(far_chain.get("selected_expiry") or next(e["ts"] for e in far_chain["expiries"] if e["ts"]))
        far_years = max(0.0, (far_expiry - near_expiry) / SECONDS_PER_YEAR)

    for spec in specs:
        kind, action, quantity, offset = spec[:4]
        expiry_shift = spec[4] if len(spec) == 5 else 0
        strike = atm + offset * interval
        if kind == "UNDERLYING":
            premium = spot
        else:
            source_chain = far_chain if expiry_shift else chain
            row = (source_chain or {}).get("rows", [])
            matched = next((item for item in row if float(item["strike"]) == strike), None)
            option = (matched or {}).get("ce" if kind == "CE" else "pe") or {}
            premium = float(option.get("ltp") or 0)
            if not matched or premium <= 0:
                raise ValueError(f"Market premium unavailable for {kind} {strike:g}")
        legs.append({
            "type": kind, "action": action, "quantity": quantity * units,
            "strike": strike, "entry_premium": premium,
            "expiry": "next" if expiry_shift else "selected",
        })

    low, high = max(0.0, spot * 0.8), spot * 1.2
    scenarios = []
    for index in range(41):
        settlement = low + (high - low) * index / 40
        pnl = 0.0
        for leg in legs:
            sign = 1 if leg["action"] == "BUY" else -1
            qty = sign * leg["quantity"]
            if leg["type"] == "UNDERLYING":
                value = settlement - spot
            elif leg["expiry"] == "next":
                source = next(item for item in specs if item[0] == leg["type"]
                              and item[3] * interval + atm == leg["strike"] and
                              (item[4] if len(item) == 5 else 0) == 1)
                far_kind = source[0]
                iv = implied_volatility(leg["entry_premium"], spot, leg["strike"],
                                        _years_to_expiry(far_expiry), far_kind, rate) if far_expiry else None
                residual = max(far_years, 1 / 365 / 4)
                value = option_price(settlement, leg["strike"], residual, iv or 0.0, far_kind, rate)
            else:
                value = max(0.0, settlement - leg["strike"]) if leg["type"] == "CE" else \
                    max(0.0, leg["strike"] - settlement)
            pnl += qty * (value - leg["entry_premium"])
        scenarios.append({"underlying": round(settlement, 2), "pnl": round(pnl, 2)})

    breakevens = []
    for left, right in zip(scenarios, scenarios[1:]):
        a, b = left["pnl"], right["pnl"]
        if a == 0:
            breakevens.append(left["underlying"])
        elif a * b < 0:
            weight = abs(a) / (abs(a) + abs(b))
            breakevens.append(left["underlying"] + weight * (right["underlying"] - left["underlying"]))
    return {
        "name": name,
        "category": category,
        "units": units,
        "source": chain.get("source", "fyers"),
        "basis": "Estimated expiry P&L for selected units; lot size, fees, slippage and margin are excluded.",
        "legs": legs,
        "breakeven_points": [round(value, 2) for value in breakevens],
        "scenarios": scenarios,
    }
