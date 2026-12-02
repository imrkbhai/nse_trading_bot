"""Choose the NIFTY option contracts the FNO engine trades on a given day.

Expiry dates come from Fyers' option chain (``expiryData``) because NSE shifts
expiries around holidays, so a fixed weekday can't be assumed. Fyers symbols:
  weekly  NSE:NIFTY26N0923900CE   (YY + month code 1-9/O/N/D + DD)
  monthly NSE:NIFTY26NOV23900CE   (YY + MON)
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import List

_WEEKLY_MONTH_CODE = {10: "O", 11: "N", 12: "D"}
_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]
EXPIRY_DAY_OFFSET = 100   # on expiry day trade next expiry's ATM+100 CE / ATM-100 PE


@dataclass(frozen=True)
class Expiry:
    day: date
    ts: str
    monthly: bool


@dataclass(frozen=True)
class Contracts:
    ce: str
    pe: str
    atm: int
    expiry: date
    expiry_day: bool
    ce_strike: int = 0
    pe_strike: int = 0


def parse_expiries(chain_data: dict) -> List[Expiry]:
    out = [Expiry(datetime.strptime(e["date"], "%d-%m-%Y").date(), str(e["expiry"]), e.get("expiry_flag") == "M")
           for e in chain_data.get("expiryData") or []]
    return sorted(out, key=lambda e: e.day)


def option_symbol(expiry: Expiry, strike: int, kind: str, underlying: str = "NIFTY") -> str:
    yy = expiry.day.strftime("%y")
    if expiry.monthly:
        return f"NSE:{underlying}{yy}{_MONTHS[expiry.day.month - 1]}{strike}{kind}"
    month = _WEEKLY_MONTH_CODE.get(expiry.day.month, str(expiry.day.month))
    return f"NSE:{underlying}{yy}{month}{expiry.day.day:02d}{strike}{kind}"


def select_contracts(expiries: List[Expiry], day: date, spot: float, step: int = 50) -> Contracts:
    """ATM CE/PE of the day's expiry; on expiry day, next expiry's ATM+100 CE / ATM-100 PE."""
    if not expiries:
        raise ValueError("No expiries available from the option chain")
    atm = int(round(spot / step) * step)
    # Expired contracts drop out of Fyers' list, so a past Tuesday before the first live expiry
    # is assumed to have been an expiry day (NIFTY's regular weekly expiry weekday).
    expiry_day = any(e.day == day for e in expiries) or (day < expiries[0].day and day.weekday() == 1)
    later = [e for e in expiries if (e.day > day if expiry_day else e.day >= day)]
    if not later:
        raise ValueError(f"No live expiry on or after {day}")
    exp = later[0]
    ce_k, pe_k = (atm + EXPIRY_DAY_OFFSET, atm - EXPIRY_DAY_OFFSET) if expiry_day else (atm, atm)
    return Contracts(option_symbol(exp, ce_k, "CE"), option_symbol(exp, pe_k, "PE"), atm, exp.day, expiry_day,
                     ce_k, pe_k)
