"""Morning news portfolio, with a paper ledger independent of broker accounts."""
import json
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo

import yfinance as yf

from article_sentiment import score_articles
from daily_news import discover_articles
from sentiment_scheduler import _is_us_market_holiday

EASTERN = ZoneInfo("America/New_York")
STARTING_CASH = 500
LIMIT = 5


def session(day):
    # NYSE stays open on Dec 31 when Jan 1 falls on Saturday.
    holiday = _is_us_market_holiday(day) and (day.month, day.day) != (12, 31)
    if day.weekday() >= 5 or holiday:
        return None
    early = ((day.month, day.day) in {(7, 3), (12, 24)}
             or day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29)
    start = datetime.combine(day, wall_time(9, 30), EASTERN)
    return start, start.replace(hour=13 if early else 16, minute=0)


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
    for symbol, items in groups.items():
        score = sum(i["score"] for i in items) / len(items)
        if score:
            ranks.append(dict(symbol=symbol, score=score, articles=items,
                              side="Long" if score > 0 else "Short"))
    ranks.sort(key=lambda r: (-abs(r["score"]), -len(r["articles"]), r["symbol"]))
    # Reserve two slots on each side when both tails have enough candidates.
    selected = []
    for side in ("Long", "Short"):
        selected.extend([r for r in ranks if r["side"] == side][:LIMIT // 2])
    chosen = {r["symbol"] for r in selected}
    selected.extend([r for r in ranks if r["symbol"] not in chosen][:LIMIT-len(selected)])
    selected_symbols = {r["symbol"] for r in selected}
    return [r for r in ranks if r["symbol"] in selected_symbols], f"Scored {len(unique)} headlines across {len(groups)} stocks. {coverage}"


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
