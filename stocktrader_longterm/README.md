# StockTrader Long-Term

A standalone Python program for ranking global companies, replaying an equity strategy, and maintaining a local paper portfolio. All market inputs come from the selected data directory. Execution consists of simulated fills recorded in SQLite or CSV. The standard library supplies every runtime dependency.

## First run

From the stocktrader repository root, use Python 3.11 or newer. This command prints the highest-ranked companies, the five component scores, and the signal as of the latest supplied close.

```powershell
python -m stocktrader_longterm rank --limit 10
```

The bundled dataset contains **34 companies and two benchmark proxies**, with synthetic weekday observations starting in 2019. Backtests default to today's date and use the last available session on or before it. Reports include both the requested end and the final session used. All sample prices, releases, headlines and assessments are illustrative. The first 252 price changes supply the trend warm-up. Real-market performance requires historical inputs of your own.

```powershell
python -m stocktrader_longterm rank --as-of 2023-06-30 --limit 5 --json
python -m stocktrader_longterm backtest --start 2020-01-02
python -m stocktrader_longterm paper --start 2024-01-02 --through 2024-06-28
python -m stocktrader_longterm paper --through 2024-12-31
python -m stocktrader_longterm status
python -m stocktrader_longterm journal --limit 10
python -m unittest discover -s stocktrader_longterm/tests -v
```

On this Windows workstation, the default Python 3.11 installation is missing the standard-library module `difflib`, which `unittest` imports. The installed Python 3.14 passes the suite with the following command.

```powershell
& "$env:ProgramFiles\Python314\python.exe" -m unittest discover -s stocktrader_longterm/tests -v
```

A backtest prints the report location and writes to a new directory under `stocktrader_longterm/output/`. Use `--out PATH` on the backtest command to pick a new destination. A paper account defaults to `output/paper.sqlite3` in this package. Pass the same `--account PATH` to `paper`, `status`, and `journal` to use another account. The package can also run from any directory containing a copy of `stocktrader_longterm/`. The existing intraday dashboard has its own entry point.

## How a signal becomes a position

1. At each close, screen companies with effective universe membership, published size and liquidity data, and a fresh closing quote. The defaults admit market capitalization of at least USD 10 billion and average daily dollar volume of at least USD 25 million. Rank the companies with sufficient inputs.
2. At every trading close, select up to 25 holdings. A qualifying incumbent younger than six months has retention priority. After that, rank determines its place. The holding threshold is lower than the entry threshold to reduce turnover. Exit a position that reaches 60 months or falls below the daily thesis-exit score at the next available open. A daily review can remove a weaker holding sooner.
3. Set equal starting weights, normally 4% each. Bound each new allocation by the 5% stock cap, 25% sector cap, available capital and whole-share rounding. A sector can receive a partial final weight. Unused capital stays in cash. These are allocation-time limits. Prices can move weights between rebalances.
4. Execute at the following benchmark session's opening quotes, processing sells first. Defaults charge 5 basis points of slippage and a 2-basis-point fee per side. One basis point is 0.01%. Missing entry opens skip that purchase. A pending full exit retries on later sessions. Daily equity uses the latest known close and identifies any carried-forward marks.
5. Missing or stale required evidence makes a company unrated. An unrated holding is frozen for ordinary rebalancing. A confirmed exit, an effective universe removal, or the maximum holding horizon still takes priority.

The horizon targets, portfolio limits, and review cadence follow the recovered model description. The factor weights, numeric scaling ranges, size and liquidity floors, score cutoffs, and cost assumptions below are implementation defaults. Copy `config.json` to experiment with settings.

## Scoring

The global benchmark also sets the portfolio's defensive allocation. After 252 sessions, a close 20% or more below the trailing 252-session high and below the 200-session average triggers stock exits at the next available open. After the exits fill, the target is 90% SGOV (short-term US Treasury ETF) and 10% cash, subject to fees and whole shares. This portfolio-level rule overrides ordinary equity holding periods and stock/sector caps. Equity selection resumes when the benchmark closes within 10% of its trailing high and at or above the 200-session average. Rankings still show each company's factor score during defensive periods.

The benchmark can also trigger a defensive rotation before a 20% drawdown. After 252 daily returns, a close below the 200-session average triggers the rotation when all three forecasts cross their thresholds. The next-session GARCH volatility must reach 20% annualized, the estimated 20-session downside must reach 6%, and the probability of a stressed next session must reach 65%. Recovery follows the existing price rule.

The backtest records all three forecasts as decimals in `equity.csv`. The downside estimate uses the fifth percentile of 512 simulated returns, each built from four five-session blocks sampled from the trailing year. The GARCH coefficients, two-state Gaussian regime parameters, and trading thresholds are fixed modeling assumptions.

In the dashboard, open **Research** beside **Long-Term** and enter a stock ticker. For symbols outside the configured universe, Research uses Yahoo Finance data to estimate five factors. Trend follows the configured price model. Fundamentals uses reported EPS surprise and year-over-year growth when available. Macro uses the US 10-year versus 13-week Treasury yield spread. News uses dated headline sentiment weighted by age. Leadership uses one-year performance relative to the benchmark in each instrument’s quote currency. The external research composite uses the configured factor weights when all positively weighted factors have data. The displayed inputs identify these research proxies. The production strategy uses the configured dataset and its existing eligibility screens. Exchange-qualified tickers use Yahoo Finance notation. Select a date to see its five-factor score, weights, and signal at the most recent session on or before that date. The risk table applies the same forecast parameters to the stock and the benchmark and shows the last quote date for each. Missing required factors produce an unrated stock, and each risk estimate appears when its price history is sufficient. The benchmark forecasts drive portfolio defense. Stock forecasts provide context for the score.

Successful stock searches in the dashboard Research tab enroll new symbols in the long-term trading universe. Membership begins on the search date, including when you research a historical date. Rankings lists research additions even when the dataset ends before that date. The trading model uses the configured dataset's quotes, dated factors, and eligibility screens to evaluate enrolled stocks. The two configured benchmarks and the defensive bond ETF keep their dedicated roles.

Supply SGOV bars in `prices.csv`. The bundled ETF quotes are fictional and the simulator does not credit cash distributions. A missing ETF quote postpones the purchase. Audit the transitions in `decisions.csv` and `trades.csv`; the summary includes the number of defensive ETF fills.

Each pillar has a 0–100 scale. The composite is the sum of score × configured weight. Live decisions use full precision. Displayed scores are rounded.

| Pillar | Weight | Inputs |
| --- | ---: | --- |
| Trend | 25% | Close versus the 200-session average, 50- versus 200-session average, 126- and 252-session returns |
| Fundamentals | 30% | Growth in revenue, EPS and FCF (30% of the pillar), margin and ROIC (25%), forward P/E (15%), earnings surprise and guidance (20%), debt, capital spending intensity and dilution (10%) |
| Macro | 15% | GDP growth, inflation distance from 2%, policy rate change, yield spread, change in unemployment and PMI. Uses the most recent eligible regional release, with a global fallback |
| News | 10% | Signed event sentiment weighted by credibility, significance, company relevance, long-term impact, independent confirmation and time decay |
| Leadership | 20% | Industry position, moat, pricing power, execution and economic significance (50%), 252-session relative strength versus the global benchmark (30%), capitalization and liquidity (10% each) |

The rankings also show the latest daily HalfTrend BUY or SELL through the selected close and the date of that reversal. By default, HalfTrend accounts for one fifth of the trend score once a reversal exists. BUY scores 100 and SELL scores 0. Before the first reversal, the other four technicals supply the full trend score. With the default 25% trend weight, switching from SELL to BUY adds five points to the overall ranking, all else equal. Set the optional config key `halftrend_share_of_trend` from 0 to 1 to adjust the blend. Backtest decisions.csv records the reversal and its date alongside the combined score. Supply optional `high` and `low` columns together in `prices.csv` for daily candle ranges. For open/close-only data, including the sample, HalfTrend uses the close to approximate both values.

The default bands are STRONG_BUY from 80, BUY from 62, HOLD from 52, REDUCE from 40, and SELL below 40. A REDUCE signal makes an existing holding ineligible at the next scheduled review. A SELL signal schedules the daily thesis exit. The rank report lists all active candidates and identifies insufficient data and failed size/liquidity screens. A signal describes model eligibility. Allocation can still be zero.

News accepts an analyst- or model-supplied polarity from −100 to +100. An empty score invokes a small, offline English headline lexicon with basic negation. One neutral prior tempers thin coverage. Stories sharing a company and event ID contribute only their strongest available account. Rumors receive 15% of normal weight. News has a 21-day half-life and a 90-day window by default. JSON rankings show the signed aggregate, unique event count and dates of the inputs used. The built-in headline scorer is deterministic and uses no external AI service.

## Using historical data

Copy the sample directory, replace its inputs, update the dataset name, and point the program to it. Global options precede the command.

```powershell
python -m stocktrader_longterm --data .\my_data --config .\my_config.json rank --as-of 2024-04-30
python -m stocktrader_longterm --data .\my_data --config .\my_config.json backtest --start 2022-01-03 --end 2022-12-30
```

Use ISO dates (`YYYY-MM-DD`), UTF-8, decimal fractions for ratios and growth rates, and plain numbers without thousands separators. Keep the sample headers when supplying empty news or report files.

| Input | Contract |
| --- | --- |
| `dataset.json` | Identify the dataset version, one account currency and a shared execution session. |
| `universe.csv` | Symbol, name, sector, country, inclusive effective start, optional inclusive end. Use one listing per company. Retain former members and their price histories. Add global businesses through listings that share the execution clock, such as US-quoted ADRs. |
| `prices.csv` | One positive open and close per symbol/session, in account currency and on a consistent share basis. Include both benchmarks. The primary benchmark defines the session calendar and the comparison benchmark must cover it. |
| `fundamentals.csv` | One dated quarterly snapshot. `period_end` is the quarter end. `available_on` is the first signal close that could use the filing. Supply year-over-year growth, margins, ROIC, forward P/E, earnings surprise, guidance from −1 to +1, debt/equity, capex/sales and growth in share count. A zero or negative P/E receives the minimum valuation score. |
| `macro.csv` | Dated release by country code or `GLOBAL`. Supply annual real GDP growth and inflation, 12-month policy-rate and unemployment-rate changes in percentage-point fractions, long minus short yield spread and manufacturing PMI. A move from 4% to 5% is entered as 0.01. |
| `leadership.csv` | Dated 0–100 assessments for market position, moat, pricing power, execution and strategic importance. Supply historical market capitalization in USD and trailing 20-session average dollar volume in USD. |
| `news.csv` | Dated company events with stable `event_id`, headline, optional signed sentiment, rumor flag (0 or 1), and five evidence-quality inputs in [0, 1]. An event can have several sources. Reuse the event ID when an underlying story is syndicated. |

For releases after the market close, set `available_on` to the next eligible session. Preserve historical vintages. Each replay uses only the values public by that close. A revision to an older quarter cannot displace a newer quarter. Default freshness limits are 180 days for quarterly data, 95 days for macro and 370 days for leadership. Supply at least 253 price bars through the first intended signal close. A weekend rank request uses the preceding available session within the dataset.

Use synchronized listings and price histories in one currency. For foreign local listings, prepare appropriately aligned and currency-converted series upstream. For this engine, shares and prices must stay on the same split-adjusted basis throughout the replay. The engine does not book corporate actions, dividends, taxes, cash interest, forced liquidation proceeds or FX conversions. A removed security needs a later executable price for a paper exit. In its absence the report carries and flags the last mark. Benchmark results use the supplied close series, so keep price-return conventions consistent across securities and benchmarks.

## Reading the outputs

| Output | Contents |
| --- | --- |
| `summary.json` | Strategy and two benchmark returns, CAGR, annualized volatility, maximum drawdown, Sharpe and Sortino. Also reports trading costs, fill count and stale-mark sessions. The 2008, 2020 and 2022 windows appear when observations overlap those calendar years, with actual start and end dates. The bundled sample covers the latter two windows. |
| `equity.csv` | Daily closing equity, cash, holdings count, carried marks and raw benchmark levels. Divide a benchmark level by its starting level for a cumulative comparison. |
| `trades.csv` | Signal and fill dates, symbol, action (OPEN, ADD, REDUCE, CLOSE), whole shares, reference open, fill price, fee, slippage cost, realized P&L and reason. Sales use average cost including entry fees. |
| `decisions.csv` | Daily candidate reviews, next-open target weights, component scores, signal, exit reasons and skipped or deferred executions. |
| `ending_account.json`, `config.json` | Final positions, outstanding decisions and the exact model settings used for that replay. |
| Paper account | SQLite keeps account state and the `equity`, `trades` and `decisions` tables in one transaction. Repeating a completed date adds zero sessions and zero fills. `status` shows holding age through the opening date, shares and cost basis. `journal` shows the latest fills first. |

Returns include simulated execution costs. Annualized ratios use 252 sessions, daily returns, a zero risk-free rate and a zero downside target. Drawdown measures peak-to-trough loss on daily closing equity. Undefined ratios appear as JSON null. Positions still held on the last date are marked to market. The program does not force an extra sale on the terminal date.

Advance a paper account by appending new observations and running `paper --through` again. Keep previously processed history and the same dataset identity and model configuration. Use a fresh account to replay corrections or test different settings. For a reproducible historical comparison, retain the exact input dataset alongside the generated configuration.

To regenerate the synthetic inputs in a new directory, run `python -m stocktrader_longterm.make_sample demo_copy`.

