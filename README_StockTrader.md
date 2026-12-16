# StockTrader

Under Trading configuration, Market data source defaults to tastytrade DXLink. The intraday dashboard streams candles for the watchlist and holdings using credentials for the configured trading environment. Sandbox uses TASTYTRADE_CLIENT_SECRET and TASTYTRADE_REFRESH_TOKEN. Production uses the TASTYTRADE_PROD_ equivalents. Finnhub and yfinance remain selectable. yfinance supports minute-based intervals.

## Run

Install the requirements from the project directory.

```powershell
python -m pip install -r requirements.txt
```

Set `FINNHUB_API_KEY` in the environment or in `finnhub.env` beside `app.py`. To connect a Production brokerage account, set `TASTYTRADE_PROD_CLIENT_SECRET`, `TASTYTRADE_PROD_REFRESH_TOKEN`, and optionally `TASTYTRADE_PROD_CLIENT_ID` in the environment or `tastytrade.env`.

```powershell
python app.py
```

Sign in with the same dashboard password from any device. Set `STOCKTRADER_PASSWORD` in the service environment or in a private `dashboard.env` next to `app.py`. Running `python app.py` prompts for a password when none is configured. Use HTTPS for remote access. Sessions expire after 12 hours or a server restart.

## Long-term investing

The **Long-Term** tab opens the five-factor investment model. **Rankings** scores the global universe at a selected close. **Paper portfolio** creates or advances the same simulated account used by the long-term CLI and displays its holdings and recent fills. **Backtest** compares a date range with both configured benchmarks. Running a backtest leaves the paper account untouched. The bundled dataset is synthetic, and the tab displays its name and last available date.

In either dashboard environment, local and remote users can run backtests and inspect rankings and the paper portfolio. Signed-in users can also advance the paper account. To use your own dated inputs, set `STOCKTRADER_LONGTERM_DATA`, `STOCKTRADER_LONGTERM_CONFIG`, or `STOCKTRADER_LONGTERM_ACCOUNT` before starting StockTrader. By default the account is `stocktrader_longterm/output/paper.sqlite3`. The [long-term model guide](stocktrader_longterm/README.md) describes the input formats and scoring rules.

### Separate strategy funds

Long-Term checks the global benchmark after each close for a severe downturn. Once 252 sessions are available, a close at least 20% below the trailing 252-session high and below the 200-session moving average triggers a full exit from long-term stocks. The model targets 90% of its dedicated capital in SGOV, the iShares 0–3 Month Treasury Bond ETF, with the balance in cash. It returns to equities when the close is within 10% of the trailing high and at or above the moving average. These are strategy defaults.

In **Long-Term → Production**, choose **Preview next bond rotation order**. Confirm each proposed stock sale, then refresh balances after fills. The same control previews the SGOV purchase when exits clear, and its sale on recovery. Production uses the existing Tastytrade dry run, confirmation and long-term allocation limits. Include actual SGOV open and close prices in the live dataset. Paper and backtest trades use the next available open. Missing ETF quotes leave sale proceeds in cash.

| Mode | Capital and execution |
| --- | --- |
| Long-Term → Paper portfolio | Uses the long-term configuration's `initial_cash` and its own paper SQLite ledger. Paper fills and capital changes in intraday Sandbox are independent. |
| Long-Term → Production | Connects to Tastytrade independently of the intraday environment. Starts with a 0% allocation. After signing in, verify the displayed account number, enter a percentage below 100%, and save it. |
| Intraday → Production | Uses the remaining capital in that brokerage account. Long-term holdings and outstanding orders are excluded from intraday sizing, signal exits, and end-of-day closeout. |

The percentage applies to broker net liquidation equity. For example, a 20% allocation on a $10,000 cash account funds long-term trading with $2,000 and leaves $8,000 for intraday. Increases require available broker cash. Long-term buys must fit both the current percentage ceiling and the strategy's own remaining cash after working buys and estimated fees. Gains and losses accrue to the strategy. Saving the same percentage after a loss does not replenish it from intraday. Lowering the cap stops excess purchases immediately. To release capital tied up in shares, preview the model's reductions, submit the desired sales, then save the lower allocation again after fills settle.

The live tab uses reviewed model orders, one symbol at a time. Supply actual USD historical inputs using `STOCKTRADER_LONGTERM_DATA` and set `"live_eligible": true` in that dataset's `dataset.json`. Keep the data current through the most recent completed session. The bundled synthetic sample is for rankings, paper trading and backtests. Choose a symbol and preview its target adjustment. The preview shows the account, action, estimated quantity, reference close, estimated fees and order value. Eligible entries use a dollar amount when the allocation is below one share. Review the preview and submit within two minutes. Tastytrade reports the execution price and filled quantity.

The application persists strategy funding, order identifiers, fills and reservations per brokerage account in the dashboard database. A symbol with an existing intraday or outside holding cannot be acquired by Long-Term. Refresh balances to reconcile partial fills, cancellations and completed sales. An uncertain submission stays reserved until the broker record can be identified. Missing marks or mismatched holdings suspend new exposure. Keep the dashboard database when moving the application. Broker-level dividends, corporate actions and externally initiated trades may require reconciliation. The percentage is enforced by this application within the shared brokerage account.

## Candles and coverage

The saved watchlist supports up to 50 unique symbols. On upgrade, StockTrader keeps the first 50 in the existing list order. A new installation starts with NVDA, AAPL, and MSFT. Edit **Watchlist** to change the list. The Finnhub stream has 50 slots shared by both modes. It requests confirmed Production holdings first, then open Sandbox holdings, then watchlist symbols in saved order. Each symbol uses one slot. The dashboard names any symbols awaiting a free slot, and they return to the feed automatically as slots open. Connect the Production account to discover its current holdings.

1-second, 5-second, and 15-second OHLCV candles are collected continuously while the service runs. **Candlestick interval** selects the chart and strategy interval. All three intervals are available immediately after switching if the service has already collected trades. The chart shows up to 300 completed candles. Strategy signals start after at least ten completed candles and enough history for the chosen amplitude.

**Candle lookback** sets the window used by the chart and strategy. For 1-second candles, choose 1 or 5 minutes. For 5-second candles, choose 1, 5, or 15 minutes. For 15-second candles, choose 5, 15, or 30 minutes or 1 hour. All three also offer the existing 7-day default. Short windows end at the most recent candle boundary. A window with no recorded trades is empty.

Buckets align to UTC trade timestamps. The earliest and latest reported trades determine the open and close, and volume sums the reported share sizes. The collector allows one second for late batches, skips partial buckets when it subscribes or reconnects, and leaves a gap when it observes no trades. Completed candles persist in `trading_dashboard.sqlite3`. Sub-minute history begins with local collection. The dashboard also supports 1-, 5-, 15-, 30-, and 60-minute candles and requests historical minute data from Finnhub when the selected interval and account entitlement allow it.

If Finnhub returns HTTP 403 for historical candles, StockTrader stops requesting minute history for the rest of the run. Both modes can display previously saved candles and collect new ones from the trade stream. A chart with no saved data starts after the first fully observed interval containing a trade. Restart StockTrader after changing the API key or its historical-data permissions to retry the download.

The dashboard displays connection status, symbols still awaiting trades, and provider errors. A sent subscription can remain quiet outside market hours. The app reconnects and resubscribes after a dropped connection. It refreshes the dashboard on a five-second target cadence.

## Operating modes

Sandbox runs a local virtual portfolio with configurable starting equity and allocation. Finnhub trade prices provide simulated fills and marks. The ledger persists across restarts. A reversal closes the opposing position. The simulator also supports manual closeout and a pre-close window beginning at 12:45 p.m. Pacific on weekdays.

The dashboard opens on the Production account view. The Dashboard view selector only changes the account being displayed. The Trading mode selector controls automation. Automation starts with the server. Intraday starts in Production by default and can submit live orders. Set `STOCKTRADER_ENVIRONMENT=Sandbox` to start the intraday simulator. Production modules automatically connect with the configured tastytrade credentials. Daily Trader uses its saved dollar reserve, and a positive reserve enables live entries. Long-Term connects automatically and submits reviewed orders from its configured allocation.

StockTrader measures Production equity from broker balances and logs confirmed position changes from fills or reconciled holdings. Sandbox and Production position events appear in `stocktrader-positions.log` beside the database. To watch the log in PowerShell, run `Get-Content .\stocktrader-positions.log -Tail 20 -Wait`.

### Intraday reversal priority

The selected interval supplies the BUY or SELL reversal. StockTrader checks the latest completed HalfTrend reversal on each of the next three larger supported intervals for the same symbol. For a 1s selection, those intervals are 5s, 15s, and 1m. Only same-day reversals in the selected direction count. Four matching intervals give priority 4, three give 3, two give 2, and the selected reversal alone gives 1. HOLD has priority 0. Near the top of the interval list, only available larger intervals can contribute. The dashboard lists the matching intervals. Sandbox and Production use this ordering for entries, with news sentiment breaking ties.

## Article sentiment

The Article Sentiment tab retrieves Finnhub company news for the same observed symbols. The local ProsusAI FinBERT model scores headlines and summaries, and stores confidence-weighted results in SQLite. The first inference downloads the model from Hugging Face. Sentiment measured in the last 24 hours can prioritize existing HalfTrend signals.

Scheduled analysis checks three recent articles per observed stock at 6 a.m. Pacific on U.S. market weekdays. From 7 a.m. through noon, it checks the latest article each hour and skips article IDs already analyzed that day. News analysis runs independently of the market feed and dashboard refresh.

[Finnhub trade WebSocket](https://finnhub.io/docs/api/websocket-trades) · [Stock candles](https://finnhub.io/docs/api/stock-candles) · [Company news](https://finnhub.io/docs/api/company-news) · [Plan limits](https://finnhub.io/pricing)
