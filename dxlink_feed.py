"""tastytrade DXLink candle subscriptions for the intraday dashboard."""
import asyncio
import json
import math
import sqlite3
import threading
import time
from contextlib import closing

import pandas as pd
from websockets.asyncio.client import connect

from market_data import COLUMNS, INTERVAL_SECONDS


FIELDS = ["eventType", "eventSymbol", "eventFlags", "time", "open", "high", "low", "close", "volume"]


class DXLinkFeed:
    def __init__(self, path, environment, client_factory):
        self.path = path
        self.environment = environment
        self.client_factory = client_factory
        self.lock = threading.RLock()
        self.symbols = ()
        self.seconds, self.days = 300, 7
        self.connected = False
        self.error = ""
        self.level = ""
        self.seen = set()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS dxlink_candles (
                environment TEXT, symbol TEXT, seconds INTEGER, start INTEGER,
                open REAL, high REAL, low REAL, close REAL, volume REAL,
                PRIMARY KEY(environment,symbol,seconds,start)) WITHOUT ROWID""")

    def configure(self, symbols, interval, days):
        with self.lock:
            self.symbols = tuple(dict.fromkeys(symbols))
            self.seconds, self.days = INTERVAL_SECONDS[interval], days
            self.seen.intersection_update(self.symbols)

    def config(self):
        with self.lock:
            return self.symbols, self.seconds, self.days

    def status(self):
        with self.lock:
            return dict(candle_provider="DXLink", connected=self.connected, entitlement=self.level,
                        requested=len(self.symbols), seen=len(self.seen), waiting=sorted(set(self.symbols)-self.seen),
                        error=self.error, history_error="", local_minute_history=False)

    def frames(self, symbols, seconds, days, now):
        _, selected, _ = self.config()
        base = 60 if selected < 60 <= seconds else selected
        if seconds % base:
            return {}
        end = int(now) // seconds * seconds if seconds != base else int(now) - seconds + 1
        start = math.ceil(now - days*86400)
        result = {}
        with closing(sqlite3.connect(self.path)) as db:
            for symbol in symbols:
                rows = db.execute("""SELECT start,open,high,low,close,volume FROM dxlink_candles
                    WHERE environment=? AND symbol=? AND seconds=? AND start>=? AND start<?
                    ORDER BY start DESC LIMIT ?""", (self.environment, symbol, base, start, end,
                    451 * (seconds // base) if seconds < 60 else -1)).fetchall()
                if not rows:
                    continue
                frame = pd.DataFrame.from_records(rows[::-1], columns=["start", *COLUMNS])
                frame.index = pd.to_datetime(frame.pop("start"), unit="s", utc=True)
                if seconds != base:
                    frame = frame.resample(f"{seconds}s", origin="epoch").agg(
                        dict(Open="first", High="max", Low="min", Close="last", Volume="sum")).dropna()
                result[symbol] = frame.tail(450) if seconds < 60 else frame
        return result

    def prices(self, now):
        symbols, seconds, days = self.config()
        return {s: float(frame.Close.iloc[-1]) for s, frame in self.frames(symbols, seconds, days, now).items()
                if not frame.empty}

    def order_price(self, symbol, side):
        _, seconds, days = self.config()
        frame = self.frames([symbol], seconds, days, time.time()).get(symbol)
        return (float(frame.Close.iloc[-1]) if frame is not None and not frame.empty else 0), "DXLink candle close"

    def credentials(self):
        info = self.client_factory(self.environment).quote_stream()["data"]
        if not info["dxlink-url"].startswith("wss://") or not info["token"]:
            raise ValueError("Invalid quote stream credentials")
        return info

    def _store(self, values, fields, subscriptions, pending=None):
        updates, seen = [], set()
        pending = {} if pending is None else pending
        width = len(fields)
        if not width or len(values) % width:
            raise ValueError("Invalid DXLink candle packet")
        for offset in range(0, len(values), width):
            event = dict(zip(fields, values[offset:offset+width]))
            key = subscriptions.get(event["eventSymbol"])
            if key is None:
                continue
            symbol, seconds = key
            stamp = int(event["time"]) // 1000
            row_key = (self.environment, symbol, seconds, stamp)
            flags = int(event["eventFlags"])
            if flags & 4:  # SNAPSHOT_BEGIN
                pending[key] = []
            target = pending.get(key, updates)
            if flags & 2:  # REMOVE_EVENT
                target.append((row_key, None))
            else:
                try:
                    bar = tuple(float(event[field.lower()]) for field in COLUMNS)
                except (TypeError, ValueError):
                    bar = ()
                if bar and all(math.isfinite(x) and x > 0 for x in bar[:4]) and math.isfinite(bar[4]) and bar[4] >= 0:
                    target.append((row_key, bar))
            if flags & (8 | 16) and key in pending:  # SNAPSHOT_END or SNAPSHOT_SNIP
                updates.extend(pending.pop(key))
        if updates:
            with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
                for key, bar in updates:
                    if bar is None:
                        db.execute("DELETE FROM dxlink_candles WHERE environment=? AND symbol=? AND seconds=? AND start=?", key)
                    else:
                        db.execute("INSERT OR REPLACE INTO dxlink_candles VALUES(?,?,?,?,?,?,?,?,?)", (*key, *bar))
                        seen.add(key[1])
            with self.lock:
                self.seen.update(seen.intersection(self.symbols))

    async def _stream(self, ws, token, config):
        async def send(kind, channel, **fields):
            await ws.send(json.dumps(dict(type=kind, channel=channel, **fields)))

        await send("SETUP", 0, version="0.1-DXF-JS/0.3.0", keepaliveTimeout=60, acceptKeepaliveTimeout=60)
        symbols, selected, days = config
        subscriptions = {}
        pending = {}
        fields = FIELDS
        started = last_received = last_ping = time.monotonic()
        auth_sent = False
        while config == self.config():
            now = time.monotonic()
            if now - last_received > 60 or (not self.connected and now-started > 30):
                raise TimeoutError("DXLink handshake or heartbeat timed out")
            if now - last_ping >= 25:
                await send("KEEPALIVE", 0)
                last_ping = now
            try:
                raw = await asyncio.wait_for(ws.recv(), 1)
            except asyncio.TimeoutError:
                continue
            last_received = time.monotonic()
            msg = json.loads(raw)
            kind = msg["type"]
            if kind == "AUTH_STATE":
                if msg["state"] == "AUTHORIZED":
                    await send("CHANNEL_REQUEST", 1, service="FEED", parameters={"contract": "AUTO"})
                elif not auth_sent:
                    await send("AUTH", 0, token=token)
                    auth_sent = True
                else:
                    raise PermissionError("DXLink authentication rejected")
            elif kind == "CHANNEL_OPENED":
                await send("FEED_SETUP", 1, acceptDataFormat="COMPACT", acceptAggregationPeriod=0.5,
                           acceptEventFields={"Candle": FIELDS})
            elif kind == "FEED_CONFIG":
                fields = msg.get("eventFields", {}).get("Candle", FIELDS)
                if not set(FIELDS).issubset(fields):
                    raise ValueError("Missing DXLink candle fields")
                additions = []
                for seconds in ([selected, 60] if selected < 60 else [selected]):
                    unit = f"{seconds}s" if seconds < 60 else f"{seconds//60}m"
                    if seconds == 3600:
                        unit = "1h"
                    window = min(days*86400, 7200) if seconds < 60 else max(7, days)*86400
                    start = int((time.time()-window)*1000)
                    for symbol in symbols:
                        name = symbol + "{=" + (unit[1:] if unit.startswith("1") and len(unit)==2 else unit) + "}"
                        subscriptions[name] = (symbol, seconds)
                        subscriptions[symbol + "{=" + unit + "}"] = (symbol, seconds)
                        additions.append(dict(type="Candle", symbol=name, fromTime=start))
                await send("FEED_SUBSCRIPTION", 1, reset=True, add=additions)
                with self.lock:
                    self.connected, self.error = True, ""
            elif kind == "FEED_DATA":
                data = msg["data"]
                for label, values in zip(data[::2], data[1::2]):
                    if label == "Candle":
                        await asyncio.to_thread(self._store, values, fields, subscriptions, pending)
            elif kind in {"ERROR", "CHANNEL_CLOSED"}:
                raise ConnectionError("DXLink feed channel closed")

    async def run(self):
        delay = 1
        while True:
            config = self.config()
            if not config[0]:
                await asyncio.sleep(1)
                continue
            started = time.monotonic()
            try:
                info = await asyncio.to_thread(self.credentials)
                if config != self.config():
                    continue
                with self.lock:
                    self.level = info.get("level", "")
                    self.seen.clear()
                async with connect(info["dxlink-url"], open_timeout=10, close_timeout=2) as ws:
                    await self._stream(ws, info["token"], config)
                delay = 1
            except Exception as exc:
                with self.lock:
                    self.connected = False
                    self.error = f"DXLink {self.environment} connection failed ({type(exc).__name__}). Check tastytrade credentials and market-data access."
                if time.monotonic()-started > 60:
                    delay = 1
                for _ in range(delay):
                    if config != self.config():
                        break
                    await asyncio.sleep(1)
                delay = min(60, delay*2)
            finally:
                with self.lock:
                    self.connected = False
