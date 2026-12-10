"""Morning news portfolio, with a paper ledger independent of broker accounts."""
import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo

import yfinance as yf
import numpy as np
import pandas as pd

from article_sentiment import score_articles
from daily_news import discover_articles
from sentiment_scheduler import _is_us_market_holiday

EASTERN = ZoneInfo("America/New_York")
STARTING_CASH = 500
LIMIT = 5

SECTOR_ETFS = {
    "Technology": "XLK",
    "Financial Services": "XLF",
    "Healthcare": "XLV",
    "Energy": "XLE",
    "Consumer Cyclical": "XLY",
    "Consumer Defensive": "XLP",
    "Industrials": "XLI",
    "Basic Materials": "XLB",
    "Utilities": "XLU",
    "Real Estate": "XLRE",
    "Communication Services": "XLC"
}

def sector_trend(symbol, return_details=False):

    stock = yf.Ticker(symbol.upper())

    info = stock.info
    sector = info.get("sector")

    if not sector:
        raise ValueError(f"Sector unavailable for {symbol}")

    etf = SECTOR_ETFS.get(sector)

    if not etf:
        raise ValueError(f"No sector ETF mapped for {sector}")

    data = yf.download(
        [etf, "SPY"],
        period="6mo",
        interval="1d",
        auto_adjust=True,
        progress=False
    )["Close"].dropna()

    sector_prices = data[etf]
    market_prices = data["SPY"]

    ema20 = sector_prices.ewm(
        span=20, adjust=False
    ).mean()

    ema50 = sector_prices.ewm(
        span=50, adjust=False
    ).mean()

    ma_trend = (
        (ema20.iloc[-1] / ema50.iloc[-1]) - 1
    ) * 100

    momentum = (
        (sector_prices.iloc[-1] /
         sector_prices.iloc[-21]) - 1
    ) * 100

    sector_return = momentum

    market_return = (
        (market_prices.iloc[-1] /
         market_prices.iloc[-21]) - 1
    ) * 100

    relative_strength = sector_return - market_return

    def normalize_score(value, scale):
        return float(np.clip((value / scale) * 100, -100, 100))


    # Individual normalized scores
    ma_score = normalize_score(ma_trend, 5)
    momentum_score = normalize_score(momentum, 10)
    rs_score = normalize_score(relative_strength, 5)

    # Weighted composite score
    score = (
        ma_score * 0.40 +
        momentum_score * 0.30 +
        rs_score * 0.30
    )

    # Guarantee range of -100 to +100
    score = float(np.clip(score, -100, 100))

    score = round(score, 2)

    if return_details:
        if score >= 60:
            trend = "Strong Bullish"
        elif score >= 20:
            trend = "Bullish"
        elif score > -20:
            trend = "Neutral"
        elif score > -60:
            trend = "Bearish"
        else:
            trend = "Strong Bearish"

        return {
            "symbol": symbol.upper(),
            "sector": sector,
            "sector_etf": etf,
            "score": round(score, 2),
            "trend": trend,
            "ma_trend": round(ma_trend, 2),
            "momentum": round(momentum, 2),
            "relative_strength": round(relative_strength, 2)
        }

    return score

def session(day):
    # NYSE stays open on Dec 31 when Jan 1 falls on Saturday.
    holiday = _is_us_market_holiday(day) and (day.month, day.day) != (12, 31)
    if day.weekday() >= 5 or holiday:
        return None
    early = ((day.month, day.day) in {(7, 3), (12, 24)}
             or day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29)
    start = datetime.combine(day, wall_time(9, 30), EASTERN)
    return start, start.replace(hour=13 if early else 16, minute=0)

def earnings_and_financials_score(
    symbol: str,
    return_details: bool = False
):
    """
    Fundamental and earnings-only directional model.

    Target: Morning entry to same-day market close.
    Range: -100 to +100.

    Positive = bullish
    Negative = bearish

    No technical indicators or candlestick data required.
    """

    symbol = symbol.upper()
    ticker = yf.Ticker(symbol)

    def normalize(value, scale):

        try:
            value = float(value)

            if not np.isfinite(value):
                return 0.0

            return float(
                100 * np.tanh(value / scale)
            )

        except (TypeError, ValueError):
            return 0.0

    def safe_fetch(function, default):

        try:
            result = function()
            return default if result is None else result
        except Exception:
            return default

    def surprise(actual, estimate, floor=0.05):

        try:
            actual = float(actual)
            estimate = float(estimate)

            return (
                actual - estimate
            ) / max(abs(estimate), floor)

        except (TypeError, ValueError):
            return np.nan

    # ==========================================
    # 1. RETRIEVE COMPANY DATA
    # ==========================================

    info = safe_fetch(
        lambda: ticker.info,
        {}
    )

    earnings = safe_fetch(
        ticker.get_earnings_history,
        pd.DataFrame()
    )

    eps_trend = safe_fetch(
        ticker.get_eps_trend,
        pd.DataFrame()
    )

    quarterly_income = safe_fetch(
        lambda: ticker.quarterly_income_stmt,
        pd.DataFrame()
    )

    def metric(key):

        try:
            return float(info.get(key, np.nan))
        except (TypeError, ValueError):
            return np.nan

    # ==========================================
    # 2. LATEST EARNINGS SURPRISE
    # ==========================================

    latest_eps_score = 0.0
    historical_eps_score = 0.0
    latest_surprise = np.nan

    if (
        not earnings.empty
        and {"epsActual", "epsEstimate"}.issubset(
            earnings.columns
        )
    ):

        reports = earnings.dropna(
            subset=["epsActual", "epsEstimate"]
        ).sort_index(ascending=False).head(4)

        if not reports.empty:

            surprises = (
                reports["epsActual"]
                - reports["epsEstimate"]
            ) / reports["epsEstimate"].abs().clip(
                lower=0.05
            )

            surprises = surprises.clip(-2, 2)

            latest_surprise = float(
                surprises.iloc[0]
            )

            latest_eps_score = normalize(
                latest_surprise,
                0.15
            )

            # Estimate the age of the latest quarter.
            # The quarter date is not necessarily the
            # actual earnings publication timestamp.
            try:

                report_date = pd.Timestamp(
                    reports.index[0]
                )

                if report_date.tzinfo is None:
                    report_date = report_date.tz_localize(
                        "UTC"
                    )

                now = pd.Timestamp.now(tz="UTC")

                age_days = max(
                    0,
                    (now - report_date).total_seconds()
                    / 86400
                )

                freshness = np.exp(-age_days / 30)

                latest_eps_score *= freshness

            except Exception:
                latest_eps_score *= 0.25

            # Historical surprises excluding latest quarter.
            previous = surprises.iloc[1:]

            if not previous.empty:

                weights = np.array([
                    0.50, 0.30, 0.20
                ])[:len(previous)]

                average = np.average(
                    previous,
                    weights=weights
                )

                historical_eps_score = normalize(
                    average,
                    0.15
                )

    # ==========================================
    # 3. ANALYST EPS ESTIMATE REVISIONS
    # ==========================================

    revision_scores = []

    if not eps_trend.empty:

        periods = {
            "0q": 0.40,   # Current quarter
            "+1q": 0.30,  # Next quarter
            "0y": 0.20,   # Current year
            "+1y": 0.10   # Next year
        }

        revision_periods = {
            "7daysAgo": 0.60,
            "30daysAgo": 0.30,
            "90daysAgo": 0.10
        }

        for period, period_weight in periods.items():

            if period not in eps_trend.index:
                continue

            row = eps_trend.loc[period]

            current = row.get(
                "current", np.nan
            )

            for column, revision_weight in (
                revision_periods.items()
            ):

                previous = row.get(
                    column, np.nan
                )

                revision = surprise(
                    current,
                    previous
                )

                if np.isfinite(revision):

                    revision_scores.append((
                        normalize(revision, 0.10),
                        period_weight * revision_weight
                    ))

    if revision_scores:

        revision_score = (
            sum(s * w for s, w in revision_scores)
            / sum(w for _, w in revision_scores)
        )

    else:
        revision_score = 0.0

    # ==========================================
    # 4. REVENUE SURPRISE
    # ==========================================

    revenue_surprise_score = 0.0

    # Use actual versus estimated revenue only
    # if the data provider supplies both values.
    if (
        not earnings.empty
        and {
            "revenueActual",
            "revenueEstimate"
        }.issubset(earnings.columns)
    ):

        revenue_reports = earnings.dropna(
            subset=[
                "revenueActual",
                "revenueEstimate"
            ]
        ).sort_index(ascending=False)

        if not revenue_reports.empty:

            row = revenue_reports.iloc[0]

            revenue_surprise_score = normalize(
                surprise(
                    row["revenueActual"],
                    row["revenueEstimate"],
                    floor=1
                ),
                0.10
            )

    # ==========================================
    # 5. REVENUE GROWTH
    # ==========================================

    revenue_growth = metric("revenueGrowth")

    if not np.isfinite(revenue_growth):

        if (
            not quarterly_income.empty
            and "Total Revenue" in quarterly_income.index
        ):

            revenue = quarterly_income.loc[
                "Total Revenue"
            ].sort_index(ascending=False).dropna()

            if len(revenue) >= 5:

                revenue_growth = surprise(
                    revenue.iloc[0],
                    revenue.iloc[4],
                    floor=1
                )

    revenue_growth_score = normalize(
        revenue_growth,
        0.20
    )

    # ==========================================
    # 6. EARNINGS GROWTH
    # ==========================================

    earnings_growth_score = normalize(
        metric("earningsGrowth"),
        0.25
    )

    # ==========================================
    # 7. PROFITABILITY
    # ==========================================

    profit_margin_score = normalize(
        metric("profitMargins") - 0.10,
        0.15
    )

    roe_score = normalize(
        metric("returnOnEquity") - 0.10,
        0.15
    )

    # ==========================================
    # 8. FREE CASH FLOW YIELD
    # ==========================================

    market_cap = metric("marketCap")
    free_cash_flow = metric("freeCashflow")

    fcf_yield = (
        free_cash_flow / market_cap
        if market_cap > 0
        else np.nan
    )

    cash_flow_score = normalize(
        fcf_yield - 0.03,
        0.05
    )

    # ==========================================
    # 9. DEBT-TO-EQUITY RATIO
    # ==========================================

    debt_to_equity = metric("debtToEquity")

    debt_score = normalize(
        100 - debt_to_equity,
        100
    )

    # ==========================================
    # 10. FINAL DIRECTIONAL SCORE
    # ==========================================

    components = {
        "latest_eps_surprise": (
            latest_eps_score, 0.25
        ),
        "analyst_revisions": (
            revision_score, 0.20
        ),
        "historical_earnings": (
            historical_eps_score, 0.10
        ),
        "revenue_surprise": (
            revenue_surprise_score, 0.15
        ),
        "revenue_growth": (
            revenue_growth_score, 0.08
        ),
        "earnings_growth": (
            earnings_growth_score, 0.08
        ),
        "profit_margin": (
            profit_margin_score, 0.04
        ),
        "free_cash_flow": (
            cash_flow_score, 0.04
        ),
        "return_on_equity": (
            roe_score, 0.03
        ),
        "debt_to_equity": (
            debt_score, 0.03
        )
    }

    if not info and earnings.empty and eps_trend.empty:
        raise ValueError(
            f"No financial data available for {symbol}"
        )

    score = sum(
        value * weight
        for value, weight in components.values()
    )

    score = round(
        float(np.clip(score, -100, 100)),
        2
    )

    if return_details:

        return {
            "symbol": symbol,
            "score": score,
            "direction": (
                "BUY" if score > 0
                else "SELL" if score < 0
                else "FLAT"
            ),
            "components": {
                name: round(value, 2)
                for name, (value, weight)
                in components.items()
            }
        }

    return score

def research():
    articles, coverage = discover_articles()
    unique = {a["article_id"]: a for a in articles}
    scores = score_articles(list(unique.values()))
    groups = {}
    for article in articles:
        item = {k: article[k] for k in ("title", "url", "publisher", "published_at", "source")}
        item.update(scores[article["article_id"]])
        groups.setdefault(article["symbol"], []).append(item)
    ranks = []
    note_append = "Error Scoring "
    for symbol, items in groups.items():
        score = .3*(sum(i["score"] for i in items) / len(items))
        try:
            score += .45*earnings_and_financials_score(symbol)
        except:
            score += 0
            note_append += f"{symbol} "
        try:
            score += .25*sector_trend(symbol)
        except:
            score += 0
            note_append += f"{symbol} " if symbol not in note_append else ""

        if score:
            ranks.append(dict(symbol=symbol, score=score, articles=items,
                              side="Long" if score > 0 else "Short"))
    ranks.sort(key=lambda r: (-abs(r["score"]), -len(r["articles"]), r["symbol"]))
    # Reserve two slots on each side when both tails have enough candidates.
    selected = []

    #replace longs and shorts with just long due to tastytrade permissions
    #for side in ("Long", "Short"):
    #    selected.extend([r for r in ranks if r["side"] == side][:LIMIT // 2])
    #chosen = {r["symbol"] for r in selected}
    #selected.extend([r for r in ranks if r["symbol"] not in chosen][:LIMIT-len(selected)])
    selected.extend([r for r in ranks if r["side"] == "Long"][:LIMIT])
    selected_symbols = {r["symbol"] for r in selected}
    return [r for r in ranks if r["symbol"] in selected_symbols], f"Scored {len(unique)} headlines across {len(groups)} stocks. {coverage} " + note_append

class DailySimulator:
    def __init__(self, path):
        self.path = path
        self.retry = {}
        self.message = ""
        with closing(self.connect()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS daily_research (
                    day TEXT PRIMARY KEY, ready REAL, ranks TEXT, note TEXT);
                CREATE TABLE IF NOT EXISTS daily_positions (
                    day TEXT, symbol TEXT, shares REAL, entry REAL, opened REAL,
                    mark REAL, marked REAL, closed REAL, PRIMARY KEY(day,symbol));
                CREATE TABLE IF NOT EXISTS daily_equity (
                    minute INTEGER PRIMARY KEY, observed REAL NOT NULL, value REAL NOT NULL);
            """)
            if not db.execute("SELECT 1 FROM daily_equity LIMIT 1").fetchone():
                # Older ledgers retain entry times and final marks, but no intraday price path.
                equity = STARTING_CASH
                for row in db.execute("""SELECT MIN(opened), MAX(COALESCE(closed,marked)),
                        SUM(shares*(mark-entry)) FROM daily_positions GROUP BY day ORDER BY day"""):
                    self._save_equity(db, row[0], equity)
                    equity += row[2]
                    self._save_equity(db, row[1], equity)

    @staticmethod
    def _save_equity(db, stamp, value=None):
        if value is None:
            pnl = db.execute("SELECT COALESCE(SUM(shares*(mark-entry)),0) FROM daily_positions").fetchone()[0]
            value = STARTING_CASH + pnl
        db.execute("""INSERT INTO daily_equity VALUES(?,?,?) ON CONFLICT(minute) DO UPDATE
                      SET observed=excluded.observed, value=excluded.value
                      WHERE excluded.observed >= daily_equity.observed""", (int(stamp)//60, stamp, value))

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def quote(self, symbol, now):
        if self.retry.get(symbol, 0) > now:
            return None
        self.retry[symbol] = now + 15
        return self.fetch_quote(symbol)

    @staticmethod
    def fetch_quote(symbol):
        ticker = yf.Ticker(symbol)
        bars = ticker.history(period="1d", interval="1m", prepost=False, auto_adjust=False, timeout=6)
        if bars.empty:
            return None
        meta = ticker.history_metadata
        if meta.get("instrumentType") != "EQUITY" or meta.get("currency") != "USD":
            return None
        if meta.get("regularMarketTime") and meta.get("regularMarketPrice"):
            stamp = meta["regularMarketTime"]
            return (stamp.timestamp() if isinstance(stamp, datetime) else float(stamp),
                    float(meta["regularMarketPrice"]))
        return bars.index[-1].timestamp(), float(bars["Close"].iloc[-1])

    @staticmethod
    def close_price(symbol, day):
        start = datetime.fromisoformat(day).date()
        bars = yf.Ticker(symbol).history(start=start.isoformat(), end=(start+timedelta(days=1)).isoformat(),
                                         interval="1d", auto_adjust=False, prepost=False, timeout=6)
        if not bars.empty and bars.index[-1].date() == start:
            price = float(bars["Close"].iloc[-1])
            if math.isfinite(price) and price > 0:
                return price

    def step(self, clock=time.time):
        now = datetime.fromtimestamp(clock(), EASTERN)
        day = now.date().isoformat()
        bounds = session(now.date())
        with closing(self.connect()) as db, db:
            # A restart settles missed closes using the last saved in-session mark.
            for row in db.execute("SELECT * FROM daily_positions WHERE closed IS NULL").fetchall():
                end = session(datetime.fromisoformat(row["day"]).date())[1].timestamp()
                if now.timestamp() >= end:
                    marked, price = row["marked"], row["mark"]
                    try:
                        close_price = self.close_price(row["symbol"], row["day"])
                    except Exception:
                        close_price = None
                    if close_price is not None:
                        marked, price = end, close_price
                    with db:
                        db.execute("""UPDATE daily_positions SET closed=?, mark=?, marked=?
                            WHERE day=? AND symbol=? AND closed IS NULL""",
                                   (end, price, marked, row["day"], row["symbol"]))
                        self._save_equity(db, end)
            db.commit()
            if not bounds:
                return
            start, end = bounds
            deadline = start + timedelta(minutes=30)
            if now >= end or now < start - timedelta(minutes=30):
                return
            run = db.execute("SELECT * FROM daily_research WHERE day=?", (day,)).fetchone()
            if run is None and now < deadline:
                self.message = "Researching morning articles..."
                ranks, note = research()
                with db:
                    db.execute("INSERT OR IGNORE INTO daily_research VALUES(?,?,?,?)",
                               (day, clock(), json.dumps(ranks), note))
                    self._save_equity(db, clock())
                run = db.execute("SELECT * FROM daily_research WHERE day=?", (day,)).fetchone()
            self.message = ""
            if run is None or now < start:
                return
            ranks = json.loads(run["ranks"])
            prior = db.execute("SELECT COALESCE(SUM(shares*(mark-entry)),0) FROM daily_positions WHERE day<?", (day,)).fetchone()[0]
            budget = (STARTING_CASH + prior) / max(1,len(ranks))
            for r in ranks:
                symbol = r["symbol"]
                existing = db.execute("SELECT opened FROM daily_positions WHERE day=? AND symbol=?", (day,symbol)).fetchone()
                stamp_now = clock()
                if stamp_now >= end.timestamp() or (not existing and stamp_now >= deadline.timestamp()):
                    continue
                try:
                    tick = self.quote(symbol, stamp_now)
                except Exception as exc:
                    self.message = f"Quote unavailable for {symbol}. {exc}"
                    continue
                if not tick:
                    continue
                stamp, price = tick
                received = clock()
                if not (start.timestamp() <= stamp < end.timestamp() and stamp <= received
                        and math.isfinite(price) and price > 0 and received < end.timestamp()):
                    continue
                if not existing and received - stamp > 60:
                    self.message = f"Waiting for a fresh entry price for {symbol}."
                    continue
                with db:
                    shares = math.floor(budget / price * 1_000_000) / 1_000_000
                    if not existing and stamp >= run["ready"] and received < deadline.timestamp() and shares > 0:
                        db.execute("INSERT OR IGNORE INTO daily_positions VALUES(?,?,?,?,?,?,?,NULL)",
                                   (day,symbol,shares if r["score"] > 0 else -shares,price,stamp,price,stamp))
                    updated = db.execute("""UPDATE daily_positions SET mark=?,marked=?
                        WHERE day=? AND symbol=? AND closed IS NULL AND marked<?""", (price,stamp,day,symbol,stamp))
                    if updated.rowcount or not existing:
                        self._save_equity(db, received)

    def snapshot(self):
        now = datetime.now(EASTERN)
        today = now.date().isoformat()
        bounds = session(now.date())
        with closing(self.connect()) as db, db:
            db.execute("BEGIN")
            if bounds:
                run = db.execute("SELECT * FROM daily_research WHERE day=?", (today,)).fetchone()
            else:
                run = db.execute("SELECT * FROM daily_research ORDER BY day DESC LIMIT 1").fetchone()
            day = run["day"] if run else today
            positions = [dict(r) for r in db.execute("""SELECT *, shares*(mark-entry) AS pnl
                FROM daily_positions WHERE day=? ORDER BY symbol""", (day,))]
            total = db.execute("SELECT COALESCE(SUM(shares*(mark-entry)),0) FROM daily_positions").fetchone()[0]
            history = [dict(time=datetime.fromtimestamp(r[0], EASTERN).strftime("%Y-%m-%d %H:%M:%S"), value=r[1])
                       for r in db.execute("SELECT observed,value FROM daily_equity ORDER BY minute")]
        held = {r["symbol"] for r in positions}
        note = "Waiting for morning research." if bounds else "Market closed."
        if bounds and now >= bounds[0] + timedelta(minutes=30):
            note = "Morning entry window ended."
        return dict(day=day, positions=positions, equity=STARTING_CASH+total, equity_history=history,
                    research=[r for r in json.loads(run["ranks"]) if r["symbol"] in held] if run else [],
                    note=run["note"] if run else note,
                    message=self.message)
