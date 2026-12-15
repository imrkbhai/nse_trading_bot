# Fyers NSE Signal Bot

A Python signal-scanning app for NSE cash equities and NIFTY options using Fyers market data. The combined `main.py` runner publishes signals to the local dashboard and optional Telegram notifications; it does not place live or paper orders.

## Architecture

- `data/fyers_client.py` wraps Fyers history, quote, and option-chain data using normal TLS certificate verification. If your environment uses a private CA, configure `REQUESTS_CA_BUNDLE`; do not disable certificate checks.
- `signals/signal_engine.py` evaluates the existing equity strategy.
- `fno/options_engine.py` evaluates the NIFTY options strategy.
- `scanner.py` and `fno/fno_scanner.py` fetch data and publish signals.
- `bot_runner.py` coordinates both scanners in one cycle and surfaces scanner failures.
- `market/india_market.py` and `market/global_market.py` poll live quotes in the background for the dashboard pages.
- `market/chart_data.py` serves candles, symbol search and market calendars to the Pine Script chart page; `dashboard/pine_store.py` stores your `.pine` scripts.
- `market/holidays.py` + `market/nse_holidays.json` is the NSE trading calendar (weekends, exchange holidays, pre-open/open/closed).
- `storage/signal_store.py` keeps every signal in SQLite (`db/trading.db`); `performance/tracker.py` resolves outcomes and `performance/stats.py` computes win rate, expectancy and drawdown.
- `alerts/tradingview_webhook.py` turns TradingView alerts into dashboard signals.
- `alerts/ai_agent_lens.py` validates versioned AI Lens packets; `storage/ai_agent_lens_store.py` stores them separately from trade signals.
- `strategies/pine_port.py` ports the Pine indicators in `pine/` (VWAP EMA rejection, ORB breakout, volume-profile value area); `strategies/regime.py` is the ADX/EMA/VIX regime filter.
- `dashboard/ai_research.py` adapts Fyers history to the optional, vendored AI Trading Strategy Agents pipeline.
- `market/context.py` builds the market context (PCR, max pain, OI walls, FII/DII, NIFTY regime, CPR pivots).
- `data/openbb_provider.py` optionally enriches the market context with OpenBB FRED/Nasdaq data and exposes SEC annual income statements.
- `main.py` validates the Fyers session and runs the market-hours scheduler, outcome tracker and dashboard.

The third reference repository (`arshadakl/intraday-trading-bot`) informed the separation between broker/data access, strategy evaluation, scanning, and orchestration. Its Angel One integration and 3-minute breakout rules are not used here. The equity strategy remains this project's existing multi-filter strategy (VWAP, EMA pullback, IFVG/order blocks, liquidity sweep, and volume); RSI is reported as context, not an entry trigger. The FNO CE entry requires CE premium above its VWAP and EMA 20 plus NIFTY above spot VWAP and EMA 20; PE entry retains its existing VWAP rule. Non-gating smart-money context (confirmed BOS/CHoCH, FVG, and liquidity sweeps) is shown in live status and replay signal reasons. It uses closed candles only and does not change entry qualification. AI-Trader is tracked as a reference only; this project does not connect to its remote publishing or copy-trading service.

`tradesdontlie/tradingview-mcp` is a local TradingView chart-analysis bridge, not a Fyers execution or market-data adapter. `marketcalls/openbulland` was unavailable at the provided GitHub URL (404) during analysis.

## Setup

1. Use Python 3.10 or later.
2. Install dependencies: `python -m pip install -r requirements.txt`
3. Copy `.env.example` to `.env` and fill in the Fyers client ID, secret, and current access token. Keep `.env` private.
4. Start the combined bot: `python main.py`
5. Open `http://127.0.0.1:5000`.

The existing AI strategy research API needs its own dependencies: `python -m pip install -r requirements-research.txt`. TradingAgents is a separate optional research feature and requires Node.js 22 or later; see its setup below. The AI Lens page remains removed, while the AI Research tab runs the separately licensed TradingAgents CLI.

Fyers access tokens are typically renewed each trading day. `auth_fyers.py` can refresh the token interactively. The NIFTY options scanner attempts to discover ATM contracts from Fyers' option chain; configured CE/PE symbols are only fallbacks.

**Automatic token renewal.** A normal login also saves a 15-day `FYERS_REFRESH_TOKEN` to `.env`. Add your Fyers trading PIN as `FYERS_PIN` and the bot renews the daily access token itself (at startup and hourly from 06:05 IST), updating every running Fyers client without a restart. If renewal fails, or the refresh token is within 48 hours of expiring, you get one Telegram alert; run `python auth_fyers.py` to log in again. `python main.py --no-prompt` never waits for input: it exits with a Telegram alert if the token can't be renewed.

**Paper trading and risk limits.** With `PAPER_ENABLED=true` (default) every tracked signal becomes a simulated trade sized from `RISK_CAPITAL` x `RISK_PER_TRADE_PCT` (whole lots for NIFTY options, `PAPER_LOT_SIZE`). A signal is rejected, with the reason recorded, when its stop is missing or too wide for the risk budget, `MAX_OPEN_TRADES` or `PAPER_MAX_TRADES_DAY` is reached, or realised losses plus open risk would pass `DAILY_MAX_LOSS_R`. Rules in the style of StockSharp's risk manager also apply: one open trade per symbol (`PAPER_ONE_PER_SYMBOL`), a pause after a stop-out (`PAPER_COOLDOWN_MIN`) and an order-frequency cap (`PAPER_MAX_ORDERS_HOUR`). Brokerage (`PAPER_BROKERAGE` per order) and slippage (`PAPER_SLIPPAGE_PCT` per side) are deducted. Results, plus Sharpe / Sortino / Calmar / max drawdown of the paper account (as Zipline reports for a strategy), are on the Performance page and at `/api/paper`; no orders are ever placed.

**Analyst committee** (`signals/committee.py`, `/api/signals/<id>/committee`): a rule-based bull/bear debate in the spirit of TradingAgents. Seven narrow analysts (signal quality, market tilt, NIFTY regime, volatility, reward:risk, timing, and the strategy's own last 30 trades) vote on a signal and produce a 0-100 score with a TAKE / WATCH / SKIP verdict and the bull and bear points. It needs no LLM. Every paper trade shows its verdict; set `PAPER_COMMITTEE_MIN_SCORE` (e.g. 50) to make it reject low scorers.

**Robustness check** (Performance page, `/api/performance/validation`): bootstrap confidence on expectancy, a Monte Carlo of trade order (drawdown spread, chance of finishing negative), expectancy across consecutive time slices, per-trade VaR / expected shortfall and the deepest drawdowns, all in R. It says "insufficient" until there are 30 closed trades. Methods are modelled on [HKUDS/Vibe-Trading](https://github.com/HKUDS/Vibe-Trading) (MIT); the code in `performance/validation.py` is our own.

**Vibe-Trading research agent (optional, separate install).** It lives in its own venv at `~/vibe-trading` so its dependencies never touch the bot. Run it through `.\vibe_trading.ps1 <vibe-trading args>`, which uses a local Ollama model (default `qwen2.5:7b`, override with `$env:VIBE_MODEL`) or Gemini (`$env:VIBE_PROVIDER = "gemini"` with `GEMINI_API_KEY` in your user environment) and trusts the Windows certificate store for HTTPS. `.\vibe_trading.ps1 alpha list` needs no model. The agent features (`run -p "..."`, `serve`) need a model that can use tools reliably; a 1.7B model cannot.

**NSE BOT** (`/terminal`, the header tab formerly called Terminal; `/` now redirects here): our own keyboard-first, multi-chart workspace, modelled on the workflow of [LuxAlgo Vela](https://github.com/LuxAlgo/Vela) (Apache-2.0) but written from scratch on a plain canvas with no third-party chart code. Its charts and symbol picker are limited to NSE instruments using Fyers. One, two or four charts, each with its own symbol and timeframe; start typing for symbol search, type digits for a timeframe, `?` lists every shortcut. Candles / Heikin Ashi / bars / line / area; VWAP, EMA, SMA, Bollinger, Supertrend, volume, RSI and MACD; horizontal-line, trend-line and rectangle drawings; crosshair sync; PNG export; IST/UTC time zones; older history loads as you scroll left. It also draws what the bot is doing: signal arrows, and the entry, stop and target of open paper trades, plus the shared watchlist, signals and paper-position tabs. Layout, symbols, indicators and drawings persist in the browser. The former Signals home page (signal list, Kronos card and market-context strip) was removed.

The shared **Watchlist** is stored in the project's SQLite database and is shown in the Charts side panel. Add or remove supported NSE/BSE, FX/metals, and Binance symbols there; changes sync to the shared list. The NSE BOT page shows saved symbols as links to Charts. (The old standalone `/watchlist` page was removed; the list itself is unchanged.)

**Custom indicators in the terminal.** `ƒx Indicators → + New custom indicator…` opens a JavaScript editor (the code is the body of `async (api) => { … return { plots, signals, boxes, candleColors } }`; the API reference is in the dialog). Indicators can draw lines (optionally colour-per-bar), BUY/SELL labels, boxes (including histograms that extend past the last bar) and recolour candles, can fetch higher-timeframe bars with `await api.htf('15')`, and re-run on every new bar. Two are installed on first use as editable examples: **EMA + VWAP RKY** and **VWAP Volume Profile** (a port of BigBeluga's Pine indicator; credit to its author). Pine Script itself still runs only on `/pine-chart`. Candle requests are paced to respect Fyers' 5 requests/second limit, and the chart server now retries briefly on a rate-limit reply instead of pausing the symbol.

**Pine Script in the terminal.** Every script in `pine_scripts/` (the same manifest Charts uses, so scripts saved there appear automatically) is listed under `ƒx Indicators → Pine Script` and runs **unmodified** through PineTS (AGPL-3.0, the pinned build `/pine-chart` already loads from the CDN) in a Web Worker, so the page stays responsive. Plots, `plotshape`/`plotchar` markers, `bgcolor`, `barcolor`, and `line` / `label` / `box` drawings are rendered. A script re-runs when a new bar appears, not on every tick. Light scripts take under 3 s; the two RKY Intraday Toolkits take roughly 40-60 s (marked "slow"). Limits: the last 800 bars are sent, higher-timeframe `request.security` data is aggregated from those bars rather than fetched (so long-period higher-timeframe averages can differ slightly from TradingView), tables are not drawn, and only overlay scripts are supported.

**Logs** rotate at `LOG_MAX_MB` (default 5) with `LOG_BACKUPS` old copies. `scanner.log` and `fno_scanner.log` stay in the project folder; the Fyers SDK logs now go to `logs/`.

## Live dashboards

With `python main.py` running, every page shares one navigation bar with a live status strip: NSE market phase (holiday-aware, with the next holiday in the tooltip), Fyers token status, last scan time, open tracked trades and an IST clock.

- **Market Lab** — `http://127.0.0.1:5000/market-lab/` (Research ▾ → Market Lab) is the original open-source [Market Lab](https://github.com/heysanjeevv/market-lab) dashboard (MIT), unmodified: Smart Money (every F&O stock and NIFTY/BANKNIFTY/SENSEX with structure, zones and liquidity, plus Replay of saved sessions), Sector Map, charts with company research notes, and Swing Lab. The vendored copy in `third_party/market-lab/` matches the upstream commit in `third_party/market-lab/UPSTREAM_COMMIT`; to update it, copy a newer upstream checkout over that folder. The bot starts it on demand the first time you open the page, as a helper process on `127.0.0.1:MARKETLAB_PORT` (default 8810, log in `logs/market_lab.log`), and serves its pages and API through the dashboard under the shared header. It is available only on this computer. Its data sources are Yahoo Finance and the NSE website (free, delayed), or your own Angel One SmartAPI keys for real-time ticks (market data only). Those keys are entered on the page and saved by the app in `third_party/market-lab/data/settings.json`, which Git ignores. Swing Lab needs its 5-year history once: `Set-Location .\third_party\market-lab; python -m lab.setup`. If the bot is force-stopped, the helper can keep running; the next bot reuses it. The original MIT license is at [`third_party/market-lab/LICENSE`](third_party/market-lab/LICENSE).
- **Data Lab** — `http://127.0.0.1:5000/data-lab` (Research ▾ → Data Lab) has six tabs. The first five are our own Fyers-backed workspace: Smart Money, Sector Map, Charts, Company Notes and Swing Lab. The sixth, **NSE history & breadth** (`/data-lab?tab=nse`), holds the NSE snapshot, EOD history, EOD2 breadth and pattern-scan panels described below; it starts loading only when opened. **Company Notes** (`/api/market-lab/research`) gets its reports from the Market Lab helper.
- **NSE history & breadth (Data Lab tab)** — retrieves NSE equity snapshots and historical EOD prices, or reads a symbol's local EOD2 daily CSV. The quote card uses NSE's equity endpoint and, when that endpoint is blocked, clearly labels the NSE pre-open snapshot fallback and its timestamp; that fallback is not an intraday quote. Historical EOD prices and delivery fields come through the pinned `jugaad-data` package. Data Lab also displays EOD2's precomputed breadth tracker (% above 50/200-day averages, cumulative net 52-week highs, advance/decline line and McClellan oscillator), and can scan local daily candles for double tops/bottoms, head-and-shoulders and triangle candidates. The full EOD2 data archive is optional and is downloaded only after pressing **Download EOD2 data**; it is validated and installed locally under `data/eod2_data/` (ignored by Git). NSE and EOD2 availability/publication times vary; these read-only research views are not recommendations.
- **Related repository analysis** — [jugaad-data](https://github.com/jugaad-py/jugaad-data) is a Python library for historical/live NSE stock and index data, F&O history, plus RBI rates and AMFI NAV; this project already uses it for historical EOD prices and delivery fields in Data Lab. It is not the Market Context FII/DII source; that comes directly from NSE's report feed. [stock-nse-india](https://github.com/hi-imcodeman/stock-nse-india) is an unofficial MIT-licensed TypeScript/NPM client with REST, GraphQL and MCP access to NSE quotes, history, indices, pre-open data and reports. Data Lab uses its documented quote/pre-open fallback behavior as a reference, implemented as a small read-only Python adapter rather than adding a Node server or copying the package. BennyThadikaran's [NseIndiaApi](https://github.com/BennyThadikaran/NseIndiaApi) provides overlapping NSE quote, history, derivatives and filing access. [stock-pattern](https://github.com/BennyThadikaran/stock-pattern) offers CSV-based chart and harmonic scans; the Data Lab implements a smaller, original daily-candle pattern scanner. [eod2](https://github.com/BennyThadikaran/eod2) supplies the local history and breadth dataset already read by Data Lab. [BhavDesk](https://github.com/BennyThadikaran/BhavDesk) manages that dataset; its validate-before-replace and recoverable-update workflow informed the independent EOD2 installer. The four BennyThadikaran repositories declare GPL-3.0; this project does not vendor their source or add their packages as dependencies.
- **FII/DII** — `http://127.0.0.1:5000/fii-dii` is a dedicated read-only page with two parts. **F&O positions by participant** reads NSE's official daily participant-wise open interest file (`nsearchives.nseindia.com/content/nsccl/fao_participant_oi_DDMMYYYY.csv`, published after the close) for FII, DII, Pro and Client: index futures long/short, net and long %, stock futures net, and index call/put long/short with net and day-on-day changes. It shows summary cards, an all-participants table, 10/20/40-session history charts and a table per participant, plus CSV export (`/api/market/fii-dii/participants?days=N`, 1–60). Published sessions are cached in memory; today's file is retried every 10 minutes until NSE publishes it. **Cash market (provisional)** shows NSE's FII/FPI and DII buy/sell/net in ₹ crore from NSE's trading-activity feed; the adapter warms its NSE session from All Reports, uses bounded retries, caches successful data for 30 minutes and retries failures after 5 minutes. Every successful download is saved to `db/fii_dii_cash.json` (up to 60 report days). At startup and then every 15 minutes, the bot compares the saved report's date with the latest session NSE should have published (today's from 18:00 IST on a trading day, otherwise the previous trading day's). If the saved report is current it does nothing; if it is older it downloads the new one, and keeps retrying every 15 minutes until that works (the bot log says which report it has and why a download failed). When NSE can't be reached (on the office network nseindia.com returns 503), the page shows the last saved report with its report date and download time, plus the NSE error; the Report data table lists every saved day. Provider errors remain visible; this is not client portfolio data or a live order feed.
- **AI Research** — `http://127.0.0.1:5000/ai-research` uses the Apache-2.0 [TradingAgents](https://github.com/TauricResearch/TradingAgents) CLI for sourced company, earnings, valuation, market/macro, quantitative/technical, portfolio/risk, thesis-challenge, or full-team analysis. The dashboard starts a bounded, read-only CLI run and displays its cited answer and sources; it never creates signals or places orders. Build the vendored version once from the repository root with `Set-Location .\\third_party\\tradingagents; npm ci; npm run build`. Configure `TRADINGAGENTS_MODEL` and the selected provider key in private `.env`; use `TAURIC_API_KEY` for Tauric company data such as filings, statements, and news. Data access depends on the selected provider. Requests may be sent to configured model/data services, so do not include passwords, API keys, or brokerage identifiers. TradingAgents keeps its own session history and follows its configured sync setting; dashboard run results are kept in memory only.
- **India market** — `http://127.0.0.1:5000/market`: NSE website JSON endpoints are the primary source for index levels and NIFTY 50 constituents, refreshed at most every 30 seconds; NSE's public site may throttle or block requests. If those calls fail, Fyers is used only as a clearly labeled fallback, and its normal token errors remain visible. FNO and Terminal continue to use Fyers as before. The page shows index cards, NIFTY 50 breadth and top gainers/losers; clicking an index or stock opens it in Charts, and buttons open the sector Heatmap and NSE All Reports. A **Global cues** card (`/api/market/global-cues`, from TradingView's scanner, cached for 60 seconds) shows GIFT Nifty with its gap to the last NIFTY close, S&P 500, Nasdaq, Dow, Nikkei, Hang Seng, the US 10Y yield (in bps), dollar index, VIX, Brent, gold and USD/INR. Each cue is tagged supportive or adverse for Indian equities, and a Risk-on / Mixed / Risk-off tally sums them, with GIFT Nifty counting twice and moves under 0.15% counting as flat. It is context, not a signal. A **Smart Money Index** card (`/api/market/smart-money`, [`market/smart_money.py`](market/smart_money.py)) blends six inputs the bot already collects into one 0–100 score (50 = neutral): FII cash net 30%, DII cash net 20% (±₹5,000 cr maps to 0/100), NIFTY PCR 15%, India VIX 10%, FII index-futures long % from participant OI 15% and NIFTY 50 advances share 10%. ≥75 is Strong Bullish, ≥60 Bullish, ≤40 Bearish, ≤25 Strong Bearish. Each input shows its own score and as-of date; unavailable inputs are left out and the remaining weights rescaled (below half the total weight it shows "Not enough data"). The weights are a rule of thumb, not fitted to outcomes. Daily NSE historical OHLC and delivery values are in Data Lab via `jugaad-data`, with optional local EOD2 history. This website integration is not the documented `cm-market` MCP connector or a licensed real-time feed.
- **FNO** — `http://127.0.0.1:5000/fno`: the NIFTY option chain and a read-only **BUY CE / BUY PE / WAIT** OI bias. The heuristic requires a spot move of at least 0.25%, the ATM option premium moving at least 0.5% in the same direction, and aligned net OI changes within ATM ±2 strikes; missing, conflicting, or end-of-day-only data produces WAIT. OI cannot identify whether buyers or writers initiated contracts, so this is context—not an order instruction. Fyers is primary; any NSE archive fallback is labeled as end-of-day/non-live data.
- **Performance** — `http://127.0.0.1:5000/performance`; see below.

### Market context panel

The Signals page shows a compact market-context strip, refreshed every minute and every 5 minutes for the scanner (the Market page links to NSE All Reports instead of showing the panel):

- **Options** (Fyers NIFTY option chain): PCR, max pain, put wall / call wall (highest OI near ATM = support / resistance), CE/PE OI change, India VIX.
- **FII / DII** provisional cash-market buy, sell and net (₹ crore) from NSE's FII/FPI & DII trading-activity feed linked from [NSE All Reports](https://www.nseindia.in/all-reports). The expanded panel shows the date and category for each returned row. Persistent provider failures remain visible; the service retries after 5 minutes.
- **NIFTY**: regime (ADX/EMA, see below) and prior-day CPR (pivot, BC–TC, R1/S1, R2/S2) from the existing market data, plus the opening gap from NSE's NIFTY 50 index quote. When the market is closed, the gap is for the latest NSE session; hover to see its timestamp and reference prices.
- A plain-language **bias** (-3..+3) combining PCR, FII flow and regime. It is context, not a signal.

### Optional OpenBB data

OpenBB augments—not replaces—the existing data sources. It is disabled by default and does not affect signal qualification, trade sizing, risk checks, or broker execution. Fyers remains the source for strategy and market-page prices and option chains; the NSE quote snapshot in Data Lab is informational and does not feed trading decisions. TradingView remains the global quote and technical-rating source.

To enable the supported OpenBB surfaces:

1. Install the optional providers in the same Python environment: `python -m pip install -r requirements-openbb.txt`.
2. Set `OPENBB_ENABLED=true` and a private `FRED_API_KEY` in `.env`. FRED credentials are only needed for the FRED macro series; never put the key in chat or source control.
3. Restart the app. The shared Market context panel will show the US 10-year yield, CPI index, unemployment rate and Nasdaq Composite when available. Values are informational, cached and explicitly sourced through OpenBB.
4. Request annual US company income statements at `/api/openbb/company/<ticker>/financials` (for example, `/api/openbb/company/AAPL/financials`). SEC data is retrieved on demand and cached; invalid symbols and provider failures return explicit errors.

OpenBB V5 does not replace the project's Fyers-backed NSE options/order flow or TradingView's broad forex, commodity and crypto coverage. Provider availability, credentials and rate limits vary; if an OpenBB source fails, existing market services continue to work and the context panel reports the error.

### Signal details

Click any row on the Signals or Performance page to open a drawer with the session's 5-minute candles, entry/target/stop/exit lines and markers, planned R:R, the reasons, and for FNO trades the T1/T2/SL events.
- **Forex · Gold · Crypto** — `http://127.0.0.1:5000/forex` (or `python forex_main.py` on port 5003): XAUUSD and ETH/USDT live cards with day range and 15m/1h TradingView technical ratings, a TradingView chart, 13 forex pairs including USD/EUR/GBP vs INR, DXY, silver and BTC, forex session clocks, and the forex scanner's signals. Quotes come from TradingView's public scanner every `GLOBAL_REFRESH_SECONDS` (default 10s), backing off automatically if TradingView rate-limits.

The forex page uses TradingView's public, unofficial scanner endpoint and embedded chart widget; availability and limits are controlled by TradingView. Technical ratings are indicator summaries, not trade recommendations.

## Charts with Pine Script indicators

The dashboard's **Charts** tab (`/chart`; the old `/pine-chart` and `/wickline` URLs redirect here) is built on [LuxAlgo Vela](https://github.com/LuxAlgo/Vela) 0.11.2 (Apache-2.0) with Vela UI 0.4.7 and the Vela-PineTS engine, loaded pinned and unmodified from jsDelivr. It supports NSE/BSE stocks and indices through Fyers, forex, metals and the global indices/commodities the Forex page links to through the project's Yahoo-backed FX provider (several are delayed and labelled so), and crypto through Binance. It runs your own **Pine Script v5/v6** indicators and strategies.

- **Toolbar:** symbol search across Fyers, FX, Yahoo and Binance (e.g. `NIFTY`, `RELIANCE`, `EURUSD`, `XAUUSD`, `ETHUSDT`), **compare symbols** (the `+` beside the symbol), timeframes, chart types (candles, bars, line, line with markers, step line, area, baseline, columns, Heikin Ashi), built-in indicators, drawing tools, layouts up to 4×4 with sync, alerts, data window, object tree, screenshot, full screen and chart settings (including the bar-close countdown and log/percent scales). Click **Bar Replay**, then a historical candle, to rewind and use play/pause, next-bar stepping and playback speed; **Exit replay** restores the full chart and live updates. Your layout, indicators and drawings are saved in the browser.
- **Pine Editor** (`{ } Pine Editor` button, docked at the bottom):
  - Paste or write a script, then **Add to chart** (`Ctrl+Enter`). Errors appear in the editor console, and nothing is added if the script fails.
  - Scripts are saved as `.pine` files in [`pine_scripts/`](pine_scripts) (`Ctrl+S`), named from the file-name box or the `indicator("…")` title. Saved scripts appear under **Indicators → My scripts** and stay on the chart after a reload.
  - `Ctrl+Enter` on a script that's already on the chart updates it in place.
  - Unsaved edits survive page reloads.
- **Starter scripts:** EMA Cross + VWAP, Supertrend Signals, Opening Range and ICT 5 Entry Models (bullish FVG, BPR, IFVG, Breaker Block and Unicorn retests).
- **AI Agent Lens:** the MIT-licensed `ai-agent-lens.pine` indicator is installed in `pine_scripts/` and appears in the chart's Pine Script picker. It calculates candle patterns, trend, momentum, strength, volatility, structure, levels, confluence scores and an ATR-based risk map.
- **Open from other pages:** `/chart?symbol=NSE:RELIANCE&tf=15` opens Charts on the requested symbol and timeframe.
- **Default overlays:** every chart starts with VWAP and EMA 20 plotted; they are available in the chart's indicator list.

How it works and its limits:

- Scripts run in your browser through [PineTS](https://github.com/LuxAlgo/PineTS) (LuxAlgo's open-source Pine runtime) on the [Vela](https://github.com/LuxAlgo/Vela) chart library. These are independent projects, not TradingView. Most of Pine v5/v6 works, but some functions may be missing or behave differently, so compare important indicators against TradingView before relying on them.
- The libraries are loaded from the jsdelivr CDN at pinned versions, so the page needs internet access. Vela is Apache-2.0 and shows a small attribution watermark that must stay visible. PineTS and its Vela add-on are AGPL-3.0, which is fine for personal use; offering this dashboard to others as a service brings AGPL obligations.
- **Gold and silver:** `XAUUSD`/`XAGUSD` use Binance perpetual candles adjusted against public spot references when available, with Yahoo futures as fallback. This is not a direct OANDA feed. Other FX symbols and DXY use Yahoo; crypto uses Binance.
- NSE candles come from your Fyers session and need a valid token.
- The market-open badge for NSE uses weekday 09:15–15:30 IST hours and the holiday list in `market/nse_holidays.json`.
- Pine scripts can only be saved or deleted from the computer running the bot, because scripts execute in the browser of anyone who opens the page.

### Paper trading and trade journal

The Charts tab has a **simulated** paper-trading desk, modelled on the Vela terminal. Nothing is ever sent to Fyers or any broker.

- **Ticket:** the floating *Paper Trading · Simulated* ticket on the chart places market Buy/Sell orders for the chart's symbol and shows the open position with a Close button. You can drag it or collapse it, and its position is remembered.
- **Position line:** an open position is drawn on its chart as a dashed line at the average price, labelled `Long/Short · qty @ price · P&L · ×`. Clicking × closes the position at market.
- **Paper trading panel:** the Vela topbar button opens account totals, open positions with mark-to-market P&L, recent fills and *Reset account*. Starting capital defaults to `RISK_CAPITAL`.
- **Trade journal panel:** lists closed round trips with P&L, win rate and average win/loss. Each trade can get a journal note (setup, emotion, rating, notes, lesson and tags), and you can edit or delete notes or add standalone ones.
- **Fill prices:** fills use the server's last price (Fyers for NSE/BSE, the FX provider otherwise). If the server can't price the symbol, the chart's last price is used and the fill is marked `*`.
- **Currencies:** ₹ totals cover NSE/BSE only. P&L for other symbols is in their own quote currency and is not converted.
- **Storage:** data lives in the bot's SQLite database. Reset clears fills but keeps journal notes, unlinking them from trades. Writes are accepted only from the computer running the bot.

## Pine strategies in Python and the regime filter

`strategies/pine_port.py` re-implements the TradingView scripts with Pine's own formulas (Wilder ATR/ADX, daily-anchored VWAP, EMA), so the bot and your charts agree:

- `orb` — **Opening Range Breakout**: first close beyond the `PINE_ORB_MINUTES` range, one per side per day, with the EMA trend. Stop = range midpoint (at least 0.5 ATR away). The Pine version uses higher-timeframe EMAs; the port approximates them with EMA20 vs EMA60 on the chart.
- Signals note whether price is above, below or inside the **prior day's value area** (volume-profile POC/VAH/VAL, as in the footprint indicator).

Enable it in the equity scanner with `PINE_STRATEGIES=orb` (requires `EQUITY_SCANNER_ENABLED=true`). It runs on closed 5-minute bars only. **VWAP EMA Early Rejection** (`pine/ema_orb_rky.pine`) and the **PDH/PDL breakout** lost money in the 1-year 5-minute backtest, so they were archived as research code in `tools/vwap_ema_rejection.py` and `tools/pdh_breakout.py`; the scanner logs and ignores them if they are still listed in `PINE_STRATEGIES`.

**Regime filter** (`REGIME_FILTER`): every equity/Pine signal is checked against the symbol's regime — ADX(14) ≥ `REGIME_ADX_TREND` = trending, < `REGIME_ADX_RANGE` = range-bound, EMA20 vs EMA50 for direction, India VIX ≥ `REGIME_VIX_HIGH` = high volatility.
- `tag` (default): adds the regime to the reasons and cuts confidence by 10 for counter-trend or range-bound signals.
- `block`: drops those signals. `off`: no filter.

## AI Agent Lens and AI research integrations

The user-provided MIT and Apache-2.0 repositories are preserved with their original licenses under [`third_party/`](third_party/):

- **AI Agent Lens** — select the Pine indicator on `/chart` for local chart calculations. PineTS is not TradingView, so table rendering and some Pine v6 features may differ. For TradingView webhook alerts, set `TRADINGVIEW_WEBHOOK_SECRET` privately and point the alert to `/api/webhook/tradingview?token=<secret>` on a public HTTPS endpoint. The versioned `ai-agent-lens/v1` packets are validated, deduplicated by symbol/timeframe/event/candle time, and stored separately from signals; packet history remains available through `/api/ai-lens/packets`. These packets do not notify Telegram, create signals, or place orders. The AI Lens dashboard page was removed.
- **TradingAgents** — the vendored TypeScript CLI and its Apache-2.0 license are in [`third_party/tradingagents/`](third_party/tradingagents/). Its optional dashboard tab orchestrates the upstream equity, macro, quant, and risk specialists and skills. Node.js 22+ is required. Build once with `Set-Location .\\third_party\\tradingagents; npm ci; npm run build`; if npm reports a Windows certificate-chain error, try `$env:NODE_OPTIONS='--use-system-ca'` rather than disabling TLS verification. Set `TRADINGAGENTS_MODEL` and the matching provider key in `.env`, or configure the CLI in a terminal. `TAURIC_API_KEY` provides Tauric data access; other model providers can be used, but availability of financial data still depends on the selected source. The UI runs the CLI in one-shot JSON mode, preserves upstream citations, times out after five minutes, and allows one active run at a time. It does not feed signals, risk checks, or orders.
- **Research this stock:** every Intraday Picks setup card (🔎 Research, with its side, entry, stop and target), every Top-10 candidate row, and the Charts top bar (🔎 Research, including an open paper position) link to `/ai-research?symbol=…&focus=…`, which pre-fills the brief. Nothing runs until you press *Run research*.
- **NSE F&O positioning skill:** the *NSE F&O positioning* research focus, also opened by the FII/DII page's *Ask AI Research* button, uses the dashboard's own TradingAgents skill [`tradingagents_skills/nse-fno-positioning/SKILL.md`](tradingagents_skills/nse-fno-positioning/SKILL.md). Before each run the bot copies it to `~/.tauric/tradingagents/skills/nse-fno-positioning/` and writes `references/latest.md` with the latest saved FII/DII cash report, 10 sessions of participant-wise F&O open interest and the global cues. Each section is dated, and a source that fails is written as "Unavailable" rather than guessed. A failure here never stops the research run.
- **AI Screener** — `http://127.0.0.1:5000/screener` (Research ▾ → AI Screener) turns a plain-English request such as "NIFTY 500 stocks above their 200-day average, RSI under 40, volume up 2x today" into filters and runs them on live NSE data from TradingView's scanner. [`market/screener.py`](market/screener.py) handles it.
  - **Translation:** set `SCREENER_LLM_MODEL` (plus `SCREENER_LLM_BASE_URL` and `SCREENER_LLM_API_KEY`) for any OpenAI-compatible model: OpenAI, Gemini, DeepSeek, OpenRouter, or a local Ollama with no key. Otherwise, or if the model fails, a built-in parser reads common phrases.
  - **Supported terms:** universe; moving averages; RSI and oversold/overbought; relative volume; near or within X% of the 52-week high or low; today, week or month change; price; P/E; market cap in crore; ADX; MACD vs signal; gaps; top gainers or losers; top N.
  - **Safety:** the model only produces a small JSON spec, checked against a whitelist of 19 universes (NIFTY 50 to Smallcap 250, sector indices, all NSE), 25 fields and 6 operators before any request is built. The page shows the interpreted filters and lets you edit the JSON and re-run.
  - **Results:** a watchlist with chart and 🔎 Research links; research only, no orders. Screening requests are POSTs, accepted only from this computer or with the dashboard token.
- **Bull vs bear debate (Intraday Picks)** — each setup card on `/picks` has a **⚖ Debate** button. [`market/pick_debate.py`](market/pick_debate.py) sends the pick's own figures to the same `SCREENER_LLM_*` model: side, score, entry, stop, target, trend, distance from MA5, volume pace, and the picker's reasons and risks. It adds the global cues tally and the stock's Qlib percentile when available. The server reads the pick from its own snapshot, so the browser can't alter the figures.
  - **Reply:** a 3–5 point bull case and bear case, a take/wait/skip verdict with confidence, a short summary and what would prove the setup wrong. The JSON reply is validated, a malformed one is shown as an error, and the model is told not to invent news or levels.
  - **Caching and access:** results are cached for 15 minutes per setup; the route accepts requests only from this computer or with the dashboard token.
  - **Without a model:** the button explains how to configure one instead of guessing. Research only; no orders.
- **Batch Research** — the **Batch (list of stocks)** tab of AI Research (`/ai-research?mode=batch`; the old `/research-batch` URL redirects there) runs AI Research (TradingAgents) on the top N Qlib ranks, today's 80+ Intraday Picks (with each setup's side, entry, stop and target) or a list you type, up to 20 stocks.
  - **Running:** [`market/batch_research.py`](market/batch_research.py) submits one stock at a time through the same runner as the AI Research tab, so a manual run makes the batch wait. *Stop after current stock* cancels a batch.
  - **Saving:** each report is saved to `db/research_batches/<batch>/<SYMBOL>.json` (git-ignored), with progress in `index.json`. A batch interrupted by a restart is marked "interrupted".
  - **Page:** lists past batches, each stock's status and its report with sources. Reports and batch controls are available only on this computer or with the dashboard token.
  - **Errors:** a failed stock shows TradingAgents' own reason, for example a provider quota error. Research only; no signals or orders.
- **Order Flow (prototype)** — `http://127.0.0.1:5000/orderflow` (Trade ▾ → Order Flow) shows footprint bars (sell × buy volume at each price row, diagonal 3× imbalances, POC, per-bar delta) and a session cumulative delta for the nearest NIFTY and BANKNIFTY futures.
  - **Recording:** [`market/order_flow.py`](market/order_flow.py) subscribes to the Fyers live feed (full-mode `SymbolUpdate`) from 09:10 to 15:35 IST on trading days. It picks contracts from Fyers' public F&O master and appends snapshots to `data/orderflow/<symbol>_<date>.jsonl` (git-ignored), reloaded after a restart. It uses a WebSocket, not the 5,000/day REST requests. **Recorder ON/OFF button** on the page starts or stops recording immediately (no restart); the choice is saved in `db/orderflow_settings.json` and applied the next time the bot starts. Until you use the button, `ORDERFLOW_ENABLED` (default off) decides. `ORDERFLOW_UNDERLYINGS` changes the indices.
  - **Method:** traded volume is the rise in `vol_traded_today` between snapshots. It counts as buying when the price prints at or above the prevailing ask, selling at or below the bid, and otherwise by the tick rule.
  - **Limits:** Fyers sends snapshots, not every exchange trade, so trades between updates are combined and delta is an approximation. There is no history before recording starts. Market data only; nothing is traded.
- **Qlib Ranking (prototype)** — `http://127.0.0.1:5000/qlib` (Research ▾ → Qlib Ranking) shows a research ranking built with [Microsoft Qlib](https://github.com/microsoft/qlib) (MIT): Alpha158 factors plus LightGBM, predicting the return from the next close to the close after it.
  - **Setup:** Qlib's dependencies conflict with the bot's pandas 3 and numpy 2.5, so it runs in its own environment: `uv venv .venv-qlib --python 3.12` then `uv pip install --native-tls --python .venv-qlib\Scripts\python.exe -r requirements-qlib.txt`. On the office network `--native-tls` makes uv trust the Windows certificate store. If unpacking fails with "insufficient system resources", set `UV_CONCURRENT_INSTALLS=1`.
  - **Training:** [`research/qlib_rank.py`](research/qlib_rank.py) runs in that environment, from the page's *Retrain* button (local only) or `.venv-qlib\Scripts\python.exe research\qlib_rank.py`. It picks the 200 most liquid NSE EQ stocks from the local EOD2 data (Data Lab), converts them to Qlib's format in `data/qlib_nse/`, and trains on 2016–2022 with 2023 for validation. It then tests on 2024 onwards, which the model never saw. It reports daily IC/RankIC and two equal-weight top-20 portfolios from the same scores, each before and after 0.1% per side: Qlib's TopkDropout (hold 20, replace at most 2 a day, the page's headline) and a daily re-pick. Both are compared with the equal-weight universe. Finally it retrains on the latest data, ranks the last session, and writes `db/qlib_rank.json`. A run takes several minutes.
  - **Display:** the bot never imports Qlib; it only reads that file. Intraday Picks cards show the stock's Qlib percentile when it is ranked.
  - **Limits:** the universe is today's most liquid stocks, so the backtest has survivorship bias; EOD2 has no VWAP, so the typical price stands in. This is research only, not a trade signal, and never places orders.
- **AI Trading Strategy Agents** — install `requirements-research.txt` to use the retained research API. It fetches Fyers candles, runs market analysis, the strategy-agent swarm and its DSL validation, backtests, evolution and robustness gate, then saves reports under `.atsa/`. Completed runs are also stored separately in `.atsa/research_history.sqlite3`; the `/api/ai-research/` endpoints remain available for starting runs and retrieving saved results and reports. This technical strategy research pipeline is separate from the TradingAgents sourced financial research tab. The runner defaults to the deterministic `offline` provider; selecting a remote or local model provider is an explicit API action. Configure credentials or local endpoints outside chat and source control. At least 250 candles are required for each symbol. Research results remain analysis-only, separate from signal history, and are never submitted as orders.
- **Full upstream research features** — the original package, CLI, DSL, source adapters (synthetic, CSV, Yahoo and Binance), API, TUI, examples, tests and documentation remain available in `third_party/ai-trading-strategy-agents/`. After installation, run `atsa demo` for the offline demo or use `atsa --help`. Its optional FastAPI dashboard can be installed with `python -m pip install -e "third_party/ai-trading-strategy-agents[dashboard]"`.

## Signal history and performance

`main.py` stores every signal in SQLite (`SIGNAL_DB_PATH`, default `db/trading.db`) and imports the old `signal_history/*.json` files once at startup.

- **Outcome tracking** — every `OUTCOME_TRACK_MINUTES` during the session and once at 15:40 IST:
  - Equity and TradingView signals are replayed on 5-minute candles after the entry: stop or target, whichever comes first (a bar touching both counts as a stop). Anything still open at the session close is marked `EXPIRED` at the last close.
  - FNO trades are closed by the options engine's own T1/T2/SL events (`TARGET`, `PARTIAL` = T1 then stop at entry, `STOP`); any still open after the close expire at the option's last price.
  - Each closed trade gets P&L in points and in **R** (P&L ÷ initial risk). Old FNO rows that stored the spot ORB low as the stop have no R.
- **Performance page** (`/performance`) — filter by range, source and symbol; win rate, expectancy (avg R), profit factor, total R, max drawdown, losing streak, a cumulative-R equity curve, and breakdowns by source, outcome, confidence band, hour and symbol.
- **Risk panel** — today's realised R against `DAILY_MAX_LOSS_R` (turns red when the limit is hit) and a position-size calculator using `RISK_CAPITAL` and `RISK_PER_TRADE_PCT` (with a NIFTY lot button).
- **Export** — `/api/signals/export.csv?range=30d&source=fno` (also on the Signals, FNO and Performance pages). `/api/signals/history` returns the same data as JSON.

Outcomes are simulations from candle data, not fills: they ignore slippage, brokerage and taxes.

## TradingView alerts (webhook)

Set `TRADINGVIEW_WEBHOOK_SECRET` and point a TradingView alert's webhook URL to `https://<public-url>/api/webhook/tradingview?token=<secret>`. TradingView can only reach a public HTTPS address, so you need a tunnel (for example Cloudflare Tunnel or ngrok) to your PC.

The same authenticated endpoint also accepts `ai-agent-lens/v1` JSON packets from the AI Agent Lens indicator. Those packets are stored in the separate AI Lens history and are not converted into trade signals. TradingView alerts/webhooks require an eligible TradingView plan; the local chart page alone does not deliver TradingView webhook calls.

Recommended alert message (JSON):

```json
{"symbol": "{{exchange}}:{{ticker}}", "side": "BUY", "price": {{close}}, "target": 0, "stop": 0, "strategy": "VWAP EMA Rejection", "tf": "{{interval}}"}
```

Plain-text messages such as the `alertcondition()` texts in `pine/*.pine` (`"... BUY | {{ticker}} | Price: {{close}} | TF: {{interval}}"`, `"{{ticker}} ORB breakout UP at {{close}}"`) are parsed on a best-effort basis. Alerts appear on the Signals page tagged `tradingview`, go to Telegram if configured, and are tracked like equity signals (with target/stop if you send them, otherwise expired at the close).

## Fyers token reminder

The status bar shows how long the Fyers access token has left (read from the token itself). While `main.py` runs it checks hourly (07:00–21:00 IST, weekdays) and sends one Telegram message per token when it expires within `TOKEN_WARN_HOURS`, has expired, or is rejected by Fyers — so you can run `python auth_fyers.py` before the open.

## Development

```
pip install -r requirements-dev.txt
ruff check .
pytest
```

`.github/workflows/ci.yml` runs the same lint and tests on every push and pull request. `ruff.toml` enables correctness rules (syntax errors, undefined names, unused/duplicate definitions, mutable defaults), not style rules.

Dashboard code layout: `dashboard/app.py` builds the Flask app (access guard, shared services and helpers) and calls `register(app, ctx)` in each module of `dashboard/routes/` — `market`, `fno`, `forex`, `charts`, `research`, `paper` and `signals`. Shared helpers reach a route module through `ctx`; add a new route to the module for its area.

`nifty-institutional-intelligence/` (an early Streamlit/DuckDB prototype) was removed from this repo; its one new idea lives on as the Smart Money Index card. A copy of its source is kept outside the repo in `C:\Users\e108248\archive\nifty-institutional-intelligence`.

Technical indicators (EMA, Wilder RMA/ATR, RSI, VWAP, volume ratio) live in one place, `indicators/technical.py`. The signal engine, Pine port, Market Lab swing scanner, F&O options engine and forex engine all use it, so a fix there applies everywhere.

## Research tools (`tools/`)

One-off research and maintenance scripts that the bot never runs. Start them from any folder as `python tools/<script>.py`; `tools/_bootstrap.py` makes the project root importable and the working directory.

| Script | What it does |
|---|---|
| `picker_backtest.py` | Backtests the Intraday Picks score (`compare`, `intraday`, `swing`) on Fyers history |
| `fno_backtest.py` | Day-by-day replay of the F&O options engine over recent sessions |
| `fno_replay_today.py` | Replays F&O signals for today or given `--date`s |
| `fno_strategy_research.py` | Intraday strategy research on NIFTY options, liquid stocks and gold (TradingView data) |
| `kronos_eval.py` | Walk-forward check of the Kronos forecast on NIFTY 5-minute candles. The Kronos card on the Forex page is off by default (`KRONOS_ENABLED=true` turns it on; CPU-heavy) |
| `backtest.py` | Old signal-engine replay; starts its own dashboard on port 5000, so stop the bot first |
| `find_symbols.py` | One-off Fyers option-symbol lookup |

`research/qlib_rank.py` (Qlib training, run in `.venv-qlib`) stays in its own folder. Archived strategies also live here as research code: `intraday_backtest.py` (PDH long, PDL short and VWAP-EMA on Fyers 5-minute data; `python tools/intraday_backtest.py --days 365`), `pdh_breakout.py` and `vwap_ema_rejection.py`.

## Market holidays

`market/nse_holidays.json` lists NSE trading holidays (2026 is included). The scanner, live-market polling, chart calendars and status strip skip these days. Add the next year's dates to the file when NSE publishes them — no restart needed.

## Security

- The dashboard listens on `127.0.0.1` by default (`WEB_HOST`). The standalone `forex_main.py` and `fno_main.py` follow `WEB_HOST` too.
- To use it from other devices, set `WEB_HOST=0.0.0.0` **and** `DASHBOARD_TOKEN`, then open `http://<pc-ip>:5000/?token=<token>` once per device (a cookie remembers it). Without a token, other devices can only view pages; scans, demo signals and Pine edits are refused.
- Pine scripts can only be saved or deleted from the computer running the bot.

## Safety and limitations

- `main.py` forces `AUTO_TRADE_ENABLED` off in memory, regardless of `.env`. The bot only emits signals; it does not submit orders.
- Signals, stop levels, and targets are informational—not investment advice or a promise of performance. Validate rules with historical data and a separate paper-trading process before making trading decisions.
- Confirm option expiry, symbol availability, market holidays, and Fyers API permissions in the broker's current data. The option scanner can skip a cycle when contracts or market data are unavailable.
- The `fno_main.py` entry point remains available for running only the options scanner; it also only generates signals.

Wickline (the separate Node.js charting sidecar on `127.0.0.1:5173`) has been removed along with its `wickline-main/` folder; the bot no longer starts it, and every chart link opens the Vela Charts page above.
