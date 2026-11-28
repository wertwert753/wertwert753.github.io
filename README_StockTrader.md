# StockTrader

StockTrader uses Finnhub market data for its HalfTrend dashboard and Sandbox simulator. Production uses the same feed and connects to Tastytrade for account balances, positions, instrument eligibility, order checks, submissions, cancellations, and fills.

## Run

Install the requirements from the project directory.

```powershell
python -m pip install -r requirements.txt
```

Set `FINNHUB_API_KEY` in the environment or in `finnhub.env` beside `stocktrader.py`. To connect a Production brokerage account, set `TASTYTRADE_PROD_CLIENT_SECRET`, `TASTYTRADE_PROD_REFRESH_TOKEN`, and optionally `TASTYTRADE_PROD_CLIENT_ID` in the environment or `tastytrade.env`.

```powershell
python stocktrader.py
```

Open `http://127.0.0.1:8765` for full controls on the host computer. The service listens on all interfaces by default. Other devices on the trusted local network have view-only access. Set `STOCKTRADER_HOST` or `STOCKTRADER_PORT` to change the listener.

## Candles and coverage

The saved watchlist supports up to 50 unique symbols. On upgrade, StockTrader keeps the first 50 in the existing list order. A new installation starts with NVDA, AAPL, and MSFT. Edit **Watchlist** to change the list. The Finnhub stream has 50 slots shared by both modes. It requests confirmed Production holdings first, then open Sandbox holdings, then watchlist symbols in saved order. Each symbol uses one slot. The dashboard names any symbols awaiting a free slot, and they return to the feed automatically as slots open. Connect the Production account to discover its current holdings.

Both 5-second and 15-second OHLCV candles are collected continuously while the service runs. **Candlestick interval** selects the chart and strategy interval. Both intervals are available immediately after switching if the service has already collected trades. The chart shows up to 300 completed candles. Strategy signals start after at least ten completed candles and enough history for the chosen amplitude.

**Candle lookback** sets the window used by the chart and strategy. For 5-second candles, choose 1, 5, or 15 minutes. For 15-second candles, choose 5, 15, or 30 minutes or 1 hour. Both also offer the existing 7-day default. Short windows end at the most recent candle boundary. A window with no recorded trades is empty.

Buckets align to UTC trade timestamps. The earliest and latest reported trades determine the open and close, and volume sums the reported share sizes. The collector allows one second for late batches, skips partial buckets when it subscribes or reconnects, and leaves a gap when it observes no trades. Completed candles persist in `trading_dashboard.sqlite3`. Sub-minute history begins with local collection. The dashboard also supports 1-, 5-, 15-, 30-, and 60-minute candles and requests historical minute data from Finnhub when the selected interval and account entitlement allow it.

If Finnhub returns HTTP 403 for historical candles, StockTrader stops requesting minute history for the rest of the run. Both modes can display previously saved candles and collect new ones from the trade stream. A chart with no saved data starts after the first fully observed interval containing a trade. Restart StockTrader after changing the API key or its historical-data permissions to retry the download.

The dashboard displays connection status, symbols still awaiting trades, and provider errors. A sent subscription can remain quiet outside market hours. The app reconnects and resubscribes after a dropped connection. It refreshes the dashboard on a five-second target cadence.

## Operating modes

Sandbox runs a local virtual portfolio with configurable starting equity and allocation. Finnhub trade prices provide simulated fills and marks. The ledger persists across restarts. A reversal closes the opposing position. The simulator also supports manual closeout and a pre-close window beginning at 12:45 p.m. Pacific on weekdays.

Production market data starts before the broker connects. **Connect account** loads balances and holdings. New automated entries require the acknowledgement controls and the exact phrase `ENABLE LIVE TRADING`. Production uses a fresh Finnhub ask for buys and bid for sells when the key has bid/ask access. A recent streamed trade supplies the reference when a fresh bid/ask is unavailable. The maximum price gap, buying power, exposure caps, order cap, and daily loss checks still apply. Tastytrade dry-runs orders before submission. Closing a contrarian position and the existing pre-close logic can run while new entries are disabled.

StockTrader measures Production equity from broker balances and logs confirmed position changes from fills or reconciled holdings. Sandbox and Production position events appear in `stocktrader-positions.log` beside the database. To watch the log in PowerShell, run `Get-Content .\stocktrader-positions.log -Tail 20 -Wait`.

## Article sentiment

The Article Sentiment tab retrieves Finnhub company news for the same observed symbols. The local ProsusAI FinBERT model scores headlines and summaries, and stores confidence-weighted results in SQLite. The first inference downloads the model from Hugging Face. Sentiment measured in the last 24 hours can prioritize existing HalfTrend signals.

Scheduled analysis checks three recent articles per observed stock at 6 a.m. Pacific on U.S. market weekdays. From 7 a.m. through noon, it checks the latest article each hour and skips article IDs already analyzed that day. News analysis runs independently of the market feed and dashboard refresh.

[Finnhub trade WebSocket](https://finnhub.io/docs/api/websocket-trades) · [Stock candles](https://finnhub.io/docs/api/stock-candles) · [Company news](https://finnhub.io/docs/api/company-news) · [Plan limits](https://finnhub.io/pricing)
