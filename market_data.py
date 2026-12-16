"""Finnhub trade streaming and completed OHLCV candles for the dashboard."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import math
import os
import sqlite3
import threading
import time
from urllib.parse import urlencode

import os
import requests
import pandas as pd
import yfinance as yf
import requests
from websockets.asyncio.client import connect

import os
import time
import sqlite3
import requests
import threading
import logging

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = {"1s": 1, "5s": 5, "15s": 15, "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600}
COLUMNS = ["Open", "High", "Low", "Close", "Volume"]
# Give batched / out-of-order trades a moment to arrive before publishing a bar.
LATENESS_MS = 1000
MAX_TRADE_AGE = 30

most_active_penny_stocks = [
    "BTQ",
    "GEMI",
    "TDIC",
    "CAPR",
    "RAYA",
    "SEAT",
    "AREC",
    "PMVP",
    "ALGS",
    "RXT",
    "ENVX",
    "SPRY",
    "DPRO",
    "RCAT",
    "POET",
    "ASPI",
    "CCCC",
    "DDD"
]

most_active_stocks = [
    "NVDA",
    "INTC",
    "TSLA",
    "AMD",
    "AAPL",
    "AMZN",
    "PLTR",
    "F",
    "SOFI",
    "PLUG",
    "GRAB",
    "NIO",
    "NU",
    "NOK",
    "AAL",
    "RIG",
    "IREN",
    "WULF",
    "CIFR",
    "CRWV",
    "SMCI",
    "SNAP",
    "T",
    "ONDS",
    "OPEN",
    "BBD",
    "ABEV",
    "BAC",
    "MARA",
    "RIOT",
    "CLSK",
    "BITF",
    "SOUN",
    "BBAI",
    "ACHR",
    "JOBY",
    "RIVN",
    "LCID",
    "HOOD",
    "COIN",
    "META",
    "MSFT",
    "GOOGL",
    "MU",
    "SNDK",
    "AVGO",
    "VALE",
    "PFE",
    "UBER",
    "HIMS"
]

watchlist = [
    "BTQ",
    "GEMI",
    "TDIC",
    "CAPR",
    "RAYA",
    "AREC",
    "PMVP",
    "ALGS",
    "RXT",
    "ENVX",
    "SPRY",
    "DPRO",
    "RCAT",
    "POET",
    "ASPI",
    "CCCC",
    "DDD",
    "LCID",
    "BTDR",
    "IBRX",
    "SOUN",
    "QS",
    "WOOF",
    "NXDR",
    "SABR",
    "GT",
    "UAA",
    "MBLY",
    "FLO",
    "BBAI",
    "ACHR",
    "JOBY",
    "LIDR",
    "STLA",
    "LAES",
    "ANNX",
    "AMC",
    "HCAI",
    "NXL",
    "CANG",
    "AUUD",
    "ATER",
    "YSXT",
    "ESYN",
    "KOS",
    "NUAI",
    "LUMN",
    "USAR",
    "AUR",
    "CLSK",
    "MARA",
    "GRAB"
]

class FinnhubError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def finnhub_get(endpoint, **params):
    key = os.environ.get("FINNHUB_API_KEY")
    if not key:
        raise FinnhubError("Set FINNHUB_API_KEY in finnhub.env or the environment.")
    try:
        response = requests.get("https://finnhub.io/api/v1/" + endpoint, params=params,
                                headers={"X-Finnhub-Token": key}, timeout=(None, None))
        if not response.ok:
            raise FinnhubError(f"Finnhub {endpoint} returned HTTP {response.status_code}.", response.status_code)
        data = response.json()
    except (requests.RequestException, ValueError) as exc:
        raise FinnhubError(f"Could not read Finnhub {endpoint} ({type(exc).__name__}).") from None
    if isinstance(data, dict) and data.get("error"):
        raise FinnhubError(str(data["error"]).replace(key, "[redacted]")[:200])
    return data


@dataclass
class Candle:
    first_ms: int
    last_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float

    def add(self, stamp, price, size):
        if stamp < self.first_ms:
            self.first_ms, self.open = stamp, price
        if stamp >= self.last_ms:
            self.last_ms, self.close = stamp, price
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.volume += size


class YahooFeed:
    """Batch intraday OHLCV reads. Cached bars retain their exchange timestamps."""
    def __init__(self):
        self.symbols = ()
        self.interval = 300
        self.cache = {}
        self.seen = set()
        self.error = ""

    def configure(self, symbols, interval, days):
        self.symbols = tuple(symbols)
        self.interval = INTERVAL_SECONDS[interval]

    def _bars(self, symbols, seconds, days, now):
        names = tuple(sorted(symbols))
        if not names or seconds < 60:
            return {}, ""
        # A request from the previous bar cannot include this bar's price.
        key = names, seconds, days, int(now // seconds)
        clock = time.monotonic()
        self.cache = {k: v for k, v in self.cache.items() if clock - v[0] < 20}
        if key in self.cache:
            return self.cache[key][1:]
        result, error = {}, ""
        try:
            data = yf.download(list(names), start=pd.Timestamp(now - days * 86400, unit="s", tz="UTC"),
                               end=pd.Timestamp(now, unit="s", tz="UTC"), interval=f"{seconds // 60}m",
                               group_by="ticker", auto_adjust=False, ignore_tz=False,
                               progress=False, threads=4, timeout=10)
            for name in names:
                if data.empty or (not isinstance(data.columns, pd.MultiIndex) and len(names) != 1):
                    continue
                if isinstance(data.columns, pd.MultiIndex) and name not in data.columns.levels[0]:
                    continue
                frame = data[name] if isinstance(data.columns, pd.MultiIndex) else data
                frame = frame[COLUMNS].dropna().sort_index()
                if not frame.empty and frame.index.tz is not None:
                    result[name] = frame.tz_convert("UTC")
            if not result:
                error = "yfinance returned no intraday candles."
        except Exception as exc:
            error = f"yfinance data unavailable: {exc}"
        self.cache[key] = clock, result, error
        return result, error

    def frames(self, symbols, seconds, days, now):
        bars, error = self._bars(symbols, seconds, days, now)
        if seconds == self.interval:
            self.seen, self.error = set(bars), error
        cutoff = pd.Timestamp(now - seconds, unit="s", tz="UTC")
        return {s: frame.loc[:cutoff] for s, frame in bars.items() if frame.index[0] <= cutoff}

    def prices(self, now):
        bars, _ = self._bars(self.symbols, 60, 1, now)
        as_of = time.time()
        return {symbol: price for symbol, frame in bars.items()
                if (price := self._minute_price(frame, as_of)[0]) > 0}

    @staticmethod
    def _minute_price(frame, now):
        stamp = frame.index[-1]
        price = float(frame.Close.iloc[-1])
        if not 0 <= now - stamp.timestamp() < 60:
            return 0, f"Latest yfinance minute bar starts at {stamp.isoformat()}."
        if not math.isfinite(price) or price <= 0:
            return 0, "The latest yfinance close is invalid."
        return price, "yfinance minute close"

    def order_price(self, symbol, side):
        bars, error = self._bars(self.symbols, 60, 1, time.time())
        if symbol not in bars:
            return 0, error or f"yfinance returned no usable minute bars for {symbol}."
        return self._minute_price(bars[symbol], time.time())

    def status(self):
        return dict(candle_provider="yfinance", connected=bool(self.seen), requested=len(self.symbols),
                    seen=len(self.seen), waiting=sorted(set(self.symbols) - self.seen), error=self.error,
                    history_error="", local_minute_history=False)


class FinnhubFeed:
    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.symbols = ()
        self.history = None
        self.history_error = ""
        self.minute_history_denied = False
        self.quote_retry_at = 0.0
        self.connected = False
        self.error = ""
        self.latest = {}
        # Only the socket worker mutates these three collections/values.
        self.subscribed_at = {}
        self.pending = {}
        self.sealed_ms = 0
        with sqlite3.connect(db_path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS finnhub_candles (
                symbol TEXT, seconds INTEGER, start INTEGER, open REAL, high REAL, low REAL,
                close REAL, volume REAL, PRIMARY KEY(symbol,seconds,start)) WITHOUT ROWID""")

    def configure(self, symbols, interval, days):
        with self.lock:
            self.symbols = tuple(dict.fromkeys(symbols))
            seconds = INTERVAL_SECONDS[interval]
            self.history = (seconds, days) if seconds >= 60 else None
            if not self.history:
                self.history_error = ""

    def status(self):
        with self.lock:
            return {"candle_provider": "Finnhub", "connected": self.connected, "requested": len(self.symbols),
                    "seen": len(self.latest), "waiting": [s for s in self.symbols if s not in self.latest],
                    "error": self.error, "history_error": self.history_error if self.history else "",
                    "local_minute_history": self.history is not None and self.minute_history_denied}

    def prices(self, now):
        with self.lock:
            return {s: price for s, (stamp, price) in self.latest.items()
                    if self.connected and 0 <= now - stamp / 1000 <= MAX_TRADE_AGE}

    def order_price(self, symbol, side):
        """Prefer the executable side of a fresh Finnhub quote when entitled."""
        if time.monotonic() >= self.quote_retry_at:
            try:
                quote = finnhub_get("stock/bidask", symbol=symbol)
                bid, ask = float(quote["b"]), float(quote["a"])
                age = time.time() - int(quote["t"]) / 1000
                if 0 < bid <= ask and math.isfinite(ask) and 0 <= age <= MAX_TRADE_AGE:
                    return (ask if side == "BUY" else bid), "Finnhub bid/ask"
            except FinnhubError as exc:
                self.quote_retry_at = time.monotonic() + (600 if exc.status in (401, 403) else 60)
            except (TypeError, ValueError, OverflowError, KeyError):
                pass
        return self.prices(time.time()).get(symbol, 0), "Finnhub last trade"

    def frames(self, symbols, seconds, days, now):
        # Keep the strategy window bounded for fast bars. The full collected
        # history is stored separately from the dashboard's 300-candle viewport.
        limit = 450 if seconds < 60 else -1
        end = int(now)
        if seconds < 60:
            end -= end % seconds
        start = end - round(days * 86400)
        result = {}
        with sqlite3.connect(self.db_path) as db:
            for symbol in symbols:
                rows = db.execute("""SELECT start,open,high,low,close,volume FROM finnhub_candles
                    WHERE symbol=? AND seconds=? AND start BETWEEN ? AND ?
                    ORDER BY start DESC LIMIT ?""",
                    (symbol, seconds, start, end - seconds, limit)).fetchall()
                if rows:
                    frame = pd.DataFrame.from_records(rows[::-1], columns=["start", *COLUMNS])
                    frame.index = pd.to_datetime(frame.pop("start"), unit="s", utc=True)
                    result[symbol] = frame
        return result

    def ingest(self, message, now_ms):
        if message.get("type") == "error":
            error = str(message.get("msg") or message.get("message") or "Stream subscription failed.")
            key = os.environ.get("FINNHUB_API_KEY")
            with self.lock:
                self.error = error.replace(key, "[redacted]")[:240] if key else error[:240]
        if message.get("type") != "trade":
            return
        for trade in message.get("data") or ():
            try:
                symbol, stamp = trade["s"], int(trade["t"])
                price, size = float(trade["p"]), float(trade["v"])
            except (KeyError, ValueError, TypeError, OverflowError):
                continue
            since = self.subscribed_at.get(symbol)
            if (since is None or stamp < since or stamp > now_ms + 1000
                    or not math.isfinite(price) or price <= 0 or not math.isfinite(size) or size <= 0):
                continue
            with self.lock:
                if stamp >= self.latest.get(symbol, (0, 0))[0]:
                    self.latest[symbol] = (stamp, price)
            for seconds in INTERVAL_SECONDS.values():
                start = stamp // (seconds * 1000) * seconds
                if start * 1000 < since or (start + seconds) * 1000 <= self.sealed_ms:
                    continue
                key = (symbol, seconds, start)
                bar = self.pending.get(key)
                if bar is None:
                    self.pending[key] = Candle(stamp, stamp, price, price, price, price, size)
                else:
                    bar.add(stamp, price, size)

    def _store(self, rows):
        with sqlite3.connect(self.db_path, timeout=10) as db:
            db.executemany("INSERT OR IGNORE INTO finnhub_candles VALUES(?,?,?,?,?,?,?,?)", rows)

    def flush(self, now_ms):
        cutoff = now_ms - LATENESS_MS
        ready = [k for k in self.pending if (k[2] + k[1]) * 1000 <= cutoff]
        if ready:
            rows = []
            for key in ready:
                b = self.pending[key]
                rows.append((*key, b.open, b.high, b.low, b.close, b.volume))
            self._store(rows)
            for key in ready:
                del self.pending[key]
        self.sealed_ms = max(self.sealed_ms, cutoff)

    async def _flush_async(self, now_ms):
        # SQLite can briefly wait for an account or history transaction. Keep
        # that wait off the web server's event loop. Finish the write on shutdown
        # before the receiver touches the same bucket buffer again.
        write = asyncio.create_task(asyncio.to_thread(self.flush, now_ms))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            raise

    async def _stream(self, ws):
        next_flush = 0
        previous_targets = ()
        while True:
            with self.lock:
                targets = self.symbols
                rejected = bool(self.error)
            if previous_targets and targets != previous_targets and rejected:
                # Retry the complete list in priority order when newly available
                # slots or a changed watchlist may resolve a rejection.
                raise FinnhubError("Refreshing Finnhub subscriptions after a watchlist change.")
            previous_targets = targets
            removed = self.subscribed_at.keys() - set(targets)
            for symbol in removed:
                await ws.send(json.dumps({"type": "unsubscribe", "symbol": symbol}))
                del self.subscribed_at[symbol]
            if removed:
                self.pending = {k: b for k, b in self.pending.items() if k[0] not in removed}
                with self.lock:
                    for symbol in removed:
                        self.latest.pop(symbol, None)
            for symbol in targets:
                if symbol not in self.subscribed_at:
                    await ws.send(json.dumps({"type": "subscribe", "symbol": symbol}))
                    self.subscribed_at[symbol] = time.time_ns() // 1_000_000
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=0.5)
            except asyncio.TimeoutError:
                pass
            else:
                self.ingest(json.loads(raw), time.time_ns() // 1_000_000)
            if time.monotonic() >= next_flush:
                # The socket task owns the candle buffers until this call returns.
                await self._flush_async(time.time_ns() // 1_000_000)
                next_flush = time.monotonic() + 0.5

    async def run(self):
        delay = 1
        while True:
            if not self.symbols:
                await asyncio.sleep(1)
                continue
            key = os.environ.get("FINNHUB_API_KEY")
            try:
                if not key:
                    raise FinnhubError("Set FINNHUB_API_KEY in finnhub.env or the environment.")
                url = "wss://ws.finnhub.io?" + urlencode({"token": key})
                async with connect(url, open_timeout=10, close_timeout=2, ping_interval=20) as ws:
                    with self.lock:
                        self.connected, self.error = True, ""
                    opened = time.monotonic()
                    try:
                        await self._stream(ws)
                    finally:
                        if time.monotonic() - opened >= 30:
                            delay = 1
            except Exception as exc:
                code = getattr(getattr(exc, "response", None), "status_code", None)
                message = str(exc) if isinstance(exc, FinnhubError) else f"Finnhub stream disconnected ({code or type(exc).__name__})."
                with self.lock:
                    self.error = message
            finally:
                with self.lock:
                    self.connected = False
                    self.latest.clear()
                self.subscribed_at.clear()
                # Keep completed rows available for retry after a transient
                # database lock. Discard buckets interrupted by the disconnect.
                now_ms = time.time_ns() // 1_000_000
                self.pending = {k: b for k, b in self.pending.items()
                                if (k[2] + k[1]) * 1000 <= now_ms - LATENESS_MS}
                try:
                    await self._flush_async(now_ms)
                except sqlite3.Error as exc:
                    with self.lock:
                        self.error = f"Could not persist Finnhub candles ({exc})."
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    def _backfill(self, symbol, seconds, days, now):
        data = finnhub_get("stock/candle", symbol=symbol, resolution=str(seconds // 60),
                           **{"from": now - round(days * 86400), "to": now - 1})
        if data.get("s") == "no_data":
            return
        if data.get("s") != "ok":
            raise FinnhubError("Finnhub returned an invalid candle response.")
        self._store((symbol, seconds, t, o, h, l, c, v)
                    for t, o, h, l, c, v in zip(*(data[k] for k in "tohlcv"), strict=True)
                    if t + seconds <= now)

    async def backfill_minutes(self):
        # Historical minute data is entitlement-dependent. Keep REST requests
        # out of both the real-time receiver and the trading refresh.
        completed = {}
        while True:
            with self.lock:
                history, symbols = self.history, self.symbols
            now = int(time.time())
            if history and os.environ.get("FINNHUB_API_KEY"):
                for symbol in symbols:
                    key = (symbol, *history)
                    if completed.get(key, 0) > now:
                        continue
                    try:
                        await asyncio.to_thread(self._backfill, *key, now)
                    except Exception as exc:
                        if isinstance(exc, FinnhubError) and exc.status == 403:
                            # The independent trade receiver already saves all minute intervals.
                            # Stop this optional worker until the app restarts.
                            with self.lock:
                                self.minute_history_denied = True
                                self.history_error = ""
                            return
                        with self.lock:
                            self.history_error = f"Minute history: {exc}"
                        completed[key] = now + 120
                        if isinstance(exc, FinnhubError) and exc.status in (401, 429):
                            await asyncio.sleep(60)
                    else:
                        completed[key] = now + 3600
                        with self.lock:
                            self.history_error = ""
                    break
            await asyncio.sleep(1.2)
