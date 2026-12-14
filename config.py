"""Central configuration — loaded once at startup."""
import os
from dotenv import load_dotenv

load_dotenv()


class Config:
    # Fyers (stray spaces or quotes break the login hash and API calls)
    FYERS_CLIENT_ID: str = os.getenv("FYERS_CLIENT_ID", "").strip().strip("\"'")
    FYERS_SECRET_KEY: str = os.getenv("FYERS_SECRET_KEY", "").strip().strip("\"'")
    FYERS_ACCESS_TOKEN: str = os.getenv("FYERS_ACCESS_TOKEN", "").strip().strip("\"'")
    FYERS_REDIRECT_URI: str = os.getenv("FYERS_REDIRECT_URI", "https://trade.fyers.in/api-login/redirect-uri/index.html").strip().strip("\"'")

    # Telegram
    TELEGRAM_BOT_TOKEN: str = os.getenv("TELEGRAM_BOT_TOKEN", "")
    TELEGRAM_CHAT_ID: str = os.getenv("TELEGRAM_CHAT_ID", "")

    # Scanner (the equity scanner costs ~3 Fyers requests per stock per cycle, so it is off by default)
    EQUITY_SCANNER_ENABLED: bool = os.getenv("EQUITY_SCANNER_ENABLED", "false").lower() == "true"
    SCAN_INTERVAL_MINUTES: int = int(os.getenv("SCAN_INTERVAL_MINUTES", "5"))
    MAX_SYMBOLS: int = int(os.getenv("MAX_SYMBOLS", "20"))

    # Signal thresholds
    MIN_CONFIDENCE_SCORE: float = float(os.getenv("MIN_CONFIDENCE_SCORE", "65.0"))
    RSI_OVERSOLD: float = float(os.getenv("RSI_OVERSOLD", "35.0"))
    RSI_OVERBOUGHT: float = float(os.getenv("RSI_OVERBOUGHT", "65.0"))
    VOLUME_SPIKE_MULTIPLIER: float = float(os.getenv("VOLUME_SPIKE_MULTIPLIER", "2.0"))

    # Trade
    AUTO_TRADE_ENABLED: bool = os.getenv("AUTO_TRADE_ENABLED", "false").lower() == "true"
    MAX_TRADE_AMOUNT: float = float(os.getenv("MAX_TRADE_AMOUNT", "10000"))
    ATR_SL_MULTIPLIER: float = float(os.getenv("ATR_SL_MULTIPLIER", "1.5"))
    ATR_TARGET_MULTIPLIER: float = float(os.getenv("ATR_TARGET_MULTIPLIER", "3.0"))

    # Web dashboard — 127.0.0.1 keeps it on this computer. To use it from other
    # devices set WEB_HOST=0.0.0.0 AND a DASHBOARD_TOKEN (open once with ?token=...).
    WEB_HOST: str = os.getenv("WEB_HOST", "127.0.0.1")
    WEB_PORT: int = int(os.getenv("WEB_PORT", "5000"))
    DASHBOARD_TOKEN: str = os.getenv("DASHBOARD_TOKEN", "").strip()

    # TradingView alert webhook: POST /api/webhook/tradingview?token=<secret>
    # (disabled while empty)
    TRADINGVIEW_WEBHOOK_SECRET: str = os.getenv("TRADINGVIEW_WEBHOOK_SECRET", "").strip()

    # Signal history + outcome tracking (SQLite)
    SIGNAL_DB_PATH: str = os.getenv("SIGNAL_DB_PATH", "db/trading.db")
    OUTCOME_TRACK_MINUTES: int = int(os.getenv("OUTCOME_TRACK_MINUTES", "5"))

    # Risk panel (performance page)
    RISK_CAPITAL: float = float(os.getenv("RISK_CAPITAL", "100000"))
    RISK_PER_TRADE_PCT: float = float(os.getenv("RISK_PER_TRADE_PCT", "1.0"))
    DAILY_MAX_LOSS_R: float = float(os.getenv("DAILY_MAX_LOSS_R", "3.0"))

    # Paper trading (simulated fills from the signals; never places orders). Uses the risk settings above.
    PAPER_ENABLED: bool = os.getenv("PAPER_ENABLED", "true").lower() == "true"
    MAX_OPEN_TRADES: int = int(os.getenv("MAX_OPEN_TRADES", "3"))
    PAPER_MAX_TRADES_DAY: int = int(os.getenv("PAPER_MAX_TRADES_DAY", "10"))   # 0 = no cap
    PAPER_MAX_LEVERAGE: float = float(os.getenv("PAPER_MAX_LEVERAGE", "1.0"))   # position value <= capital x this
    PAPER_LOT_SIZE: int = int(os.getenv("PAPER_LOT_SIZE", os.getenv("GAP_LOT_SIZE", "65")))
    PAPER_BROKERAGE: float = float(os.getenv("PAPER_BROKERAGE", "20"))   # INR per order, 2 orders per trade
    PAPER_SLIPPAGE_PCT: float = float(os.getenv("PAPER_SLIPPAGE_PCT", "0.05"))   # per side
    PAPER_ONE_PER_SYMBOL: bool = os.getenv("PAPER_ONE_PER_SYMBOL", "true").lower() == "true"
    PAPER_COOLDOWN_MIN: int = int(os.getenv("PAPER_COOLDOWN_MIN", "30"))   # pause on a symbol after a stop-out
    PAPER_MAX_ORDERS_HOUR: int = int(os.getenv("PAPER_MAX_ORDERS_HOUR", "6"))   # 0 = no cap
    # Reject signals the analyst committee scores below this (0-100). 0 = the score is shown but never blocks.
    PAPER_COMMITTEE_MIN_SCORE: float = float(os.getenv("PAPER_COMMITTEE_MIN_SCORE", "0"))

    # Regime filter for equity / Pine-strategy signals: off | tag | block
    #   tag   = add the regime to the reasons and cut confidence by 10 when counter-trend
    #   block = drop signals in range-bound or counter-trend conditions
    REGIME_FILTER: str = os.getenv("REGIME_FILTER", "tag").strip().lower()
    REGIME_ADX_TREND: float = float(os.getenv("REGIME_ADX_TREND", "22"))
    REGIME_ADX_RANGE: float = float(os.getenv("REGIME_ADX_RANGE", "18"))
    REGIME_VIX_HIGH: float = float(os.getenv("REGIME_VIX_HIGH", "20"))

    # Python ports of the Pine indicators run by the equity scanner (comma list): orb
# (vwap_ema and pdh were archived to tools/ after losing money in the backtest)
    PINE_STRATEGIES: str = os.getenv("PINE_STRATEGIES", "").strip()
    PINE_RR: float = float(os.getenv("PINE_RR", "2.0"))
    PINE_ORB_MINUTES: int = int(os.getenv("PINE_ORB_MINUTES", "15"))
    # PDH breakout (strategy "pdh"): sized from RISK_CAPITAL x RISK_PER_TRADE_PCT
    PDH_TRAIL: str = os.getenv("PDH_TRAIL", "vwap").strip().lower()          # vwap | time (hold to 15:00)
    PDH_MAX_LEVERAGE: float = float(os.getenv("PDH_MAX_LEVERAGE", "1.0"))   # notional cap = capital x this

    # Telegram reminder when the Fyers token expires within this many hours
    TOKEN_WARN_HOURS: float = float(os.getenv("TOKEN_WARN_HOURS", "12"))

    # Live market dashboards
    MARKET_REFRESH_SECONDS: float = float(os.getenv("MARKET_REFRESH_SECONDS", "30"))
    GLOBAL_REFRESH_SECONDS: float = float(os.getenv("GLOBAL_REFRESH_SECONDS", "10"))

    # Optional OpenBB data enrichment; Fyers remains authoritative for NSE and orders.
    OPENBB_ENABLED: bool = os.getenv("OPENBB_ENABLED", "false").strip().lower() == "true"
    # Order flow prototype: records index-futures ticks from the Fyers live feed (no REST requests). Off by default.
    ORDERFLOW_ENABLED: bool = os.getenv("ORDERFLOW_ENABLED", "false").strip().lower() == "true"
    ORDERFLOW_UNDERLYINGS: str = os.getenv("ORDERFLOW_UNDERLYINGS", "NIFTY,BANKNIFTY")

    # ── FNO Options (fno_main.py) ──────────────────────────────────────────
    # Fyers symbol format: NSE:NIFTY7JUL24000CE  /  NSE:NIFTY50-INDEX
    FNO_CE_SYMBOL:   str = os.getenv("FNO_CE_SYMBOL",   "")
    FNO_PE_SYMBOL:   str = os.getenv("FNO_PE_SYMBOL",   "")
    FNO_SPOT_SYMBOL: str = os.getenv("FNO_SPOT_SYMBOL", "NSE:NIFTY50-INDEX")
    # On expiry day, CE = ATM+100 and PE = ATM-100 from NEXT expiry
    # Format: DMON  e.g. "7JUL", "14JUL"  — update each week
    FNO_NEXT_EXPIRY_STR: str = os.getenv("FNO_NEXT_EXPIRY_STR", "")

    # Target calculation mode: Points | Percentage | ATR
    FNO_TARGET_TYPE:  str   = os.getenv("FNO_TARGET_TYPE",  "Points")
    FNO_TARGET1_PTS:  float = float(os.getenv("FNO_TARGET1_PTS",  "30"))
    FNO_TARGET2_PTS:  float = float(os.getenv("FNO_TARGET2_PTS",  "50"))
    FNO_TARGET1_PCT:  float = float(os.getenv("FNO_TARGET1_PCT",  "50"))
    FNO_TARGET2_PCT:  float = float(os.getenv("FNO_TARGET2_PCT",  "100"))
    FNO_ATR_MULT_T1:  float = float(os.getenv("FNO_ATR_MULT_T1",  "1.0"))
    FNO_ATR_MULT_T2:  float = float(os.getenv("FNO_ATR_MULT_T2",  "2.0"))
    # Premium stop = entry - FNO_SL_PTS; at T1 book FNO_T1_BOOK_PCT % and keep the original SL
    FNO_SL_PTS:       float = float(os.getenv("FNO_SL_PTS",       "20"))
    FNO_T1_BOOK_PCT:  float = float(os.getenv("FNO_T1_BOOK_PCT",  "50"))
    # cross = setup must newly form; pending = once per setup, even if it formed while the other side was open;
    # hold = any candle the setup holds (re-entry right after an exit). FNO_MAX_TRADES_DAY 0 = no cap.
    FNO_ENTRY_MODE:   str   = os.getenv("FNO_ENTRY_MODE", "hold")
    FNO_MAX_TRADES_DAY: int = int(os.getenv("FNO_MAX_TRADES_DAY", "2"))

    # Straddle
    FNO_STRADDLE_ENTRY_HOUR: int   = int(os.getenv("FNO_STRADDLE_ENTRY_HOUR", "9"))
    FNO_STRADDLE_ENTRY_MIN:  int   = int(os.getenv("FNO_STRADDLE_ENTRY_MIN",  "20"))
    FNO_STRADDLE_SL_PCT:     float = float(os.getenv("FNO_STRADDLE_SL_PCT",  "15.0"))

    # Gap strategy (paper only): limit buy at P - 0.7*G - 20 after 09:15, exit by 09:20
    GAP_MIN_POINTS:     float = float(os.getenv("GAP_MIN_POINTS",     "30"))
    GAP_TARGET_PCT:     float = float(os.getenv("GAP_TARGET_PCT",     "20"))
    GAP_SL_PCT:         float = float(os.getenv("GAP_SL_PCT",         "15"))
    GAP_DROP_WARN_PCT:  float = float(os.getenv("GAP_DROP_WARN_PCT",  "25"))
    GAP_LOT_SIZE:       int   = int(os.getenv("GAP_LOT_SIZE",         "65"))
    GAP_MAX_CAPITAL:    float = float(os.getenv("GAP_MAX_CAPITAL",    "50000"))
    GAP_MAX_DAILY_LOSS: float = float(os.getenv("GAP_MAX_DAILY_LOSS", "5000"))

    # Kronos AI forecast card on Forex (CPU, about a minute per forecast; model downloads once from Hugging Face). Off by default.
    KRONOS_ENABLED:  bool = os.getenv("KRONOS_ENABLED", "false").lower() == "true"
    KRONOS_PRED_LEN: int  = int(os.getenv("KRONOS_PRED_LEN", "12"))
    KRONOS_SAMPLES:  int  = int(os.getenv("KRONOS_SAMPLES",  "16"))

    def validate(self):
        missing = []
        if not self.FYERS_CLIENT_ID:
            missing.append("FYERS_CLIENT_ID")
        if not self.FYERS_ACCESS_TOKEN:
            missing.append("FYERS_ACCESS_TOKEN")
        if missing:
            raise EnvironmentError(f"Missing env variables: {', '.join(missing)}")
