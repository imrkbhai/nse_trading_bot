"""NSE stock universe management — filtering and prioritisation."""
from __future__ import annotations

import logging
from typing import List

logger = logging.getLogger(__name__)

# Nifty 500 symbols (commonly traded, liquid stocks) — expanded at runtime
# from Zerodha's instrument dump filtered by last-day volume/turnover.
# The list below is the hard-coded seed for fallback / offline mode.
NIFTY500_SEED: List[str] = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR",
    "BAJFINANCE", "KOTAKBANK", "BHARTIARTL", "ITC", "LT", "AXISBANK",
    "ASIANPAINT", "MARUTI", "SUNPHARMA", "TITAN", "WIPRO", "ULTRACEMCO",
    "HCLTECH", "ONGC", "POWERGRID", "NTPC", "TATAMOTORS", "TATASTEEL",
    "JSWSTEEL", "SBIN", "INDUSINDBK", "ADANIENT", "ADANIPORTS", "BAJAJFINSV",
    "NESTLEIND", "TECHM", "DRREDDY", "CIPLA", "DIVISLAB", "HINDALCO",
    "GRASIM", "COALINDIA", "BPCL", "IOC", "EICHERMOT", "HEROMOTOCO",
    "BRITANNIA", "UPL", "PIDILITIND", "DMART", "BAJAJ-AUTO", "HAVELLS",
    "SIEMENS", "GODREJCP", "MUTHOOTFIN", "LUPIN", "TORNTPHARM", "BERGEPAINT",
    "COLPAL", "MARICO", "DABUR", "IPCALAB", "BANDHANBNK", "FEDERALBNK",
    "IDFCFIRSTB", "RBLBANK", "CANBK", "PNB", "BANKBARODA", "UNIONBANK",
    "SAIL", "NMDC", "VEDL", "NATIONALUM", "HINDPETRO", "MRPL",
    "AUROPHARMA", "BIOCON", "ALKEM", "CADILAHC", "GLENMARK", "NATCOPHARM",
    "ESCORTS", "BHEL", "BEL", "HAL", "IRCTC", "RAILTEL",
    "TATAPOWER", "ADANIGREEN", "ADANITRANS", "TORNTPOWER", "CESC", "TATACOMM",
    "MPHASIS", "LTTS", "PERSISTENT", "COFORGE", "MINDTREE", "HEXAWARE",
    "NAUKRI", "JUSTDIAL", "INDIAMART", "ZOMATO", "PAYTM", "POLICYBZR",
    "DEEPAKNTR", "AARTIIND", "VINATI", "NAVINFLUOR", "ALKYLAMINE", "CLEAN",
    "CHOLAFIN", "MANAPPURAM", "M&MFIN", "IIFL", "PNBHOUSING", "CANFINHOME",
    "MOTHERSON", "BALKRISIND", "MRF", "APOLLOTYRE", "CEATLTD", "EXIDEIND",
    "VOLTAS", "BLUESTARCO", "WHIRLPOOL", "Dixon", "AMBER", "POLYCAB",
    "KEI", "FINOLEX", "VGUARD", "CROMPTON", "IFBIND", "ORIENTELEC",
    "ASTRAL", "SUPREMEIND", "APLAPOLLO", "JINDALSAW", "RATNAMANI", "WELCORP",
    "SHREECEM", "RAMCOCEM", "JKCEMENT", "HEIDELBERG", "BIRLASOFT", "RINFRA",
    "OBEROIRLTY", "DLF", "GODREJPROP", "BRIGADE", "SOBHA", "PRESTIGE",
    "INDHOTEL", "LEMONTRE", "MAHINDCIE", "AIAENG", "GRINDWELL", "TIMKEN",
    "SCHAEFFLER", "SKFINDIA", "CUMMINSIND", "THERMAX", "ABB", "SIEMENS",
]


class StockUniverse:
    def __init__(self, config):
        self.config = config
        self._all_symbols: List[str] = []
        self._filtered: List[str] = []

    def set_symbols(self, symbols: List[str]):
        """Called after Zerodha instruments are loaded."""
        self._all_symbols = symbols

    def get_filtered_symbols(self, max_count: int = 500) -> List[str]:
        """
        Returns a prioritised list of symbols to scan.
        Priority: symbols in NIFTY500_SEED that are also in the broker feed,
        then fill up with remaining symbols up to max_count.
        """
        seed_set = set(NIFTY500_SEED)
        broker_set = set(self._all_symbols)

        # Priority 1: seed symbols available in broker feed
        priority = [s for s in NIFTY500_SEED if s in broker_set]

        # Priority 2: remaining broker symbols not in seed
        rest = [s for s in self._all_symbols if s not in seed_set]

        combined = priority + rest
        self._filtered = combined[:max_count]
        logger.info(
            f"Universe: {len(priority)} seed + {len(rest)} others → {len(self._filtered)} selected"
        )
        return self._filtered
