from __future__ import annotations

SCHEMA = {
    "fii_dii_cash": """
        CREATE TABLE IF NOT EXISTS fii_dii_cash (
            trade_date DATE, category VARCHAR,
            buy_value DOUBLE, sell_value DOUBLE, net_value DOUBLE,
            PRIMARY KEY (trade_date, category)
        );""",
    "option_chain": """
        CREATE TABLE IF NOT EXISTS option_chain (
            trade_date DATE, symbol VARCHAR, expiry VARCHAR, strike DOUBLE,
            underlying DOUBLE,
            ce_oi BIGINT, ce_change_oi BIGINT, ce_volume BIGINT, ce_iv DOUBLE, ce_ltp DOUBLE,
            pe_oi BIGINT, pe_change_oi BIGINT, pe_volume BIGINT, pe_iv DOUBLE, pe_ltp DOUBLE,
            PRIMARY KEY (trade_date, symbol, expiry, strike)
        );""",
    "vix": """
        CREATE TABLE IF NOT EXISTS vix (
            trade_date DATE PRIMARY KEY,
            open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
            prev_close DOUBLE, change_pct DOUBLE
        );""",
    "stock_signals": """
        CREATE TABLE IF NOT EXISTS stock_signals (
            trade_date DATE, symbol VARCHAR, close DOUBLE, price_change_pct DOUBLE,
            open_interest BIGINT, oi_change_pct DOUBLE, volume BIGINT, delivery_pct DOUBLE,
            signal VARCHAR, strength DOUBLE, confidence DOUBLE,
            PRIMARY KEY (trade_date, symbol)
        );""",
    "daily_summary": """
        CREATE TABLE IF NOT EXISTS daily_summary (
            trade_date DATE, symbol VARCHAR, spot DOUBLE, total_pcr DOUBLE, max_pain DOUBLE,
            fii_score DOUBLE, dii_score DOUBLE, smart_money_score DOUBLE,
            smart_money_label VARCHAR, market_bias VARCHAR,
            prob_bullish DOUBLE, prob_neutral DOUBLE, prob_bearish DOUBLE,
            confidence VARCHAR, vix DOUBLE, expected_high DOUBLE, expected_low DOUBLE,
            next_day_return_pct DOUBLE,
            PRIMARY KEY (trade_date, symbol)
        );""",
}
