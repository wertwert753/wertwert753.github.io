"""Trading and portfolio service used by the lightweight StockTrader web UI."""
from __future__ import annotations

from datetime import datetime, time as wall_time, timezone
import math
from pathlib import Path
import sqlite3
import threading
from zoneinfo import ZoneInfo

import pandas as pd

from market_data import FinnhubFeed, YahooFeed, INTERVAL_SECONDS
from dxlink_feed import DXLinkFeed
from capital_book import CapitalBook, symbols as order_symbols, body as order_body, amount
from observed_universe import load_observed_symbols, save_observed_symbols
from position_log import PositionLog, record_position
from sentiment_store import load_sentiment_snapshot, sentiment_priority
from strategy import crossover_signals, get_last_signal
from market_data import most_active_penny_stocks, most_active_stocks, watchlist
from tastytrade_client_orders import ClosingOnly, PRODUCTION_URL, SANDBOX_URL, TastytradeAPIError, TastytradeClient, allocation_quantity

PT, ET = ZoneInfo("America/Los_Angeles"), ZoneInfo("America/New_York")
WATCHLIST_LIMIT = 50
TERMINAL_ORDER_STATES = {"filled", "cancelled", "canceled", "rejected", "expired", "removed", "partially removed", "replaced"}


def lookback_days(period):
    units_per_day = {"m": 1440, "h": 24, "d": 1}
    return int(period[:-1]) / units_per_day[period[-1]]


def number(obj, *keys, default=0.0):
    for key in keys:
        try:
            value = obj.get(key) if isinstance(obj, dict) else None
            if value is not None and math.isfinite(float(value)):
                return float(value)
        except (ValueError, TypeError):
            continue
    return default


def payload(response):
    return response.get("data", response) if isinstance(response, dict) else response


def is_current_entry_signal(signal_time, now_et):
    """Match the originating candle to today's exchange date. Naive candles are Eastern."""
    try:
        stamp = datetime.fromisoformat(signal_time)
    except (ValueError, TypeError):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=ET)
    stamp = stamp.astimezone(ET)
    return stamp.date() == now_et.date() and stamp <= now_et


def reversal_priority(row):
    return (row.get("priority", 0), row.get("sentiment_priority", 0),
            (row.get("sentiment") or {}).get("confidence", 0))


def rank_reversals(feed, signals, cfg, now):
    interval = cfg["interval"]
    active = {}
    for symbol, row in signals.items():
        aligned = [interval] if row["signal"] in ("BUY", "SELL") else []
        row["priority"] = len(aligned)
        row["aligned_intervals"] = aligned
        if aligned:
            active[symbol] = row
    if not active:
        return
    intervals = sorted(INTERVAL_SECONDS, key=INTERVAL_SECONDS.get)
    start = intervals.index(interval) + 1
    for larger in intervals[start:start + 3]:
        seconds = INTERVAL_SECONDS[larger]
        for symbol, frame in feed.frames(active, seconds, 7, now.timestamp()).items():
            index = frame.index if frame.index.tz is not None else frame.index.tz_localize(ET)
            completed = frame.loc[index + pd.Timedelta(seconds=seconds) <= now]
            if len(completed) < max(10, int(cfg["amplitude"]) + 1):
                continue
            result = crossover_signals(completed, amplitude=int(cfg["amplitude"]),
                                       channel_deviation=float(cfg["channel_deviation"]))
            side, loc = get_last_signal(result)
            row = active[symbol]
            if side == row["signal"] and is_current_entry_signal(str(result.index[loc]), now):
                row["aligned_intervals"].append(larger)
                row["priority"] += 1


class TradingService:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.capital = CapitalBook(self.db_path)
        self.longterm_client = None
        self.longterm_account = ""
        self.lock = threading.RLock()
        self.client = None
        self.environment = "Sandbox"
        self.account_number = ""
        self.accounts = []
        self.auto_enabled = False
        self.last_error = ""
        self.market_prices = {}
        self.settings = {
            "environment": "Sandbox", "data_provider": "DXLink", "interval": "5m", "period": "7d",
            "amplitude": 2, "channel_deviation": 2.0, "initial_capital": 500.0,
            "sim_allocation_pct": 5, "allocation_pct": 5,
            "max_portfolio_pct": 50, "max_order_notional": 100.0,
            "max_gap_pct": 0.5, "daily_loss_pct": 2.0, "stop_loss": .01,
            "symbols": [], "periods": {"1s": ["1m", "5m", "7d"], "5s": ["1m", "5m", "15m", "7d"],
                       "15s": ["5m", "15m", "30m", "1h", "7d"], "1m": ["4d", "7d"], "5m": ["7d", "30d", "60d"],
                       "15m": ["7d", "30d", "60d"], "30m": ["7d", "30d", "60d"],
                       "60m": ["7d", "30d", "60d"]},
        }
        self.snapshot = {"environment": "Sandbox", "signals": [], "positions": [],
                         "simulator": {}, "equity": [], "events": [], "bars": {},
                         "updated_at": None, "warnings": [], "connected": False,
                         "automation": False}
        self.last_opening_scan_day = None
        self.init_db()
        self.finnhub_feed = FinnhubFeed(self.db_path)
        self.yahoo_feed = YahooFeed()
        self.dxlink_feeds = {env: DXLinkFeed(self.db_path, env, self.broker_client)
                             for env in ("Sandbox", "Production")}
        self.feed = self.dxlink_feeds["Sandbox"]
        markers = watchlist
        self.default_watchlist = self._load_watchlist(
            "default", load_observed_symbols(self.db_path) or markers)
        self.settings["symbols"] = self._load_watchlist("watchlist", self.default_watchlist)
        self.production_holdings = self._load_symbols("production_holdings")
        self.observed_symbols = None
        self.position_log = PositionLog(self.db_path)
        self.update_subscriptions()
        self.snapshot.update(watchlist=self.settings["symbols"], interval=self.settings["interval"], period=self.settings["period"],
                             market_data=self.feed.status())

    def init_db(self):
        with sqlite3.connect(self.db_path) as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS feed_symbol_lists(list_name TEXT,symbol TEXT,position INTEGER,PRIMARY KEY(list_name,symbol));
            CREATE TABLE IF NOT EXISTS baseline(account_key TEXT PRIMARY KEY,nlv REAL NOT NULL,started_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS equity(id INTEGER PRIMARY KEY,account_key TEXT NOT NULL,timestamp TEXT NOT NULL,net_liquidating_value REAL NOT NULL,cash REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS signal_events(account_key TEXT NOT NULL,symbol TEXT NOT NULL,signal_time TEXT NOT NULL,side TEXT NOT NULL,status TEXT NOT NULL,details TEXT NOT NULL,external_id TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(account_key,symbol,signal_time,side));
            CREATE TABLE IF NOT EXISTS sandbox_sim_positions(account_key TEXT NOT NULL,symbol TEXT NOT NULL,quantity REAL NOT NULL,average_price REAL NOT NULL,last_price REAL NOT NULL,opened_at TEXT NOT NULL,PRIMARY KEY(account_key,symbol));
            CREATE TABLE IF NOT EXISTS sandbox_sim_trades(id INTEGER PRIMARY KEY,account_key TEXT NOT NULL,trading_day TEXT NOT NULL,symbol TEXT NOT NULL,signal_time TEXT NOT NULL,signal TEXT NOT NULL,action TEXT NOT NULL,quantity REAL NOT NULL,price REAL NOT NULL,realized_pnl REAL NOT NULL,created_at TEXT NOT NULL,UNIQUE(account_key,symbol,signal_time,signal));
            CREATE TABLE IF NOT EXISTS sandbox_sim_equity(id INTEGER PRIMARY KEY,account_key TEXT NOT NULL,timestamp TEXT NOT NULL,equity REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS sandbox_sim_equity_adjustments(id INTEGER PRIMARY KEY,account_key TEXT NOT NULL,timestamp TEXT NOT NULL,amount REAL NOT NULL);
            """)
            db.execute("BEGIN IMMEDIATE")
            if "stop_price" not in {row[1] for row in db.execute("PRAGMA table_info(sandbox_sim_positions)")}:
                db.execute("ALTER TABLE sandbox_sim_positions ADD COLUMN stop_price REAL")

    def _load_symbols(self, name):
        with sqlite3.connect(self.db_path) as db:
            return [r[0] for r in db.execute(
                "SELECT symbol FROM feed_symbol_lists WHERE list_name=? ORDER BY position", (name,))]

    def _save_symbols(self, name, symbols):
        with sqlite3.connect(self.db_path) as db:
            db.execute("DELETE FROM feed_symbol_lists WHERE list_name=?", (name,))
            db.executemany("INSERT INTO feed_symbol_lists VALUES(?,?,?)",
                           ((name, symbol, i) for i, symbol in enumerate(symbols)))

    def _load_watchlist(self, name, fallback):
        saved = self._load_symbols(name)
        symbols = (saved or fallback)[:WATCHLIST_LIMIT]
        if saved != symbols:
            self._save_symbols(name, symbols)
        return symbols

    def update_subscriptions(self):
        with self.lock:
            sandbox = [p["symbol"] for p in self._sim_positions(self.settings)]
            ordered = list(dict.fromkeys(self.production_holdings + sandbox + self.settings["symbols"]))
            symbols = ordered[:WATCHLIST_LIMIT]
            self.deferred_symbols = ordered[WATCHLIST_LIMIT:]
            if symbols != self.observed_symbols:
                save_observed_symbols(self.db_path, symbols)
                self.observed_symbols = symbols
            self.feed.configure(symbols, self.settings["interval"], lookback_days(self.settings["period"]))
            return symbols

    def configure(self, values):
        with self.lock:
            provider = values.get("data_provider", self.settings["data_provider"])
            if provider not in {"DXLink", "Finnhub", "yfinance"}:
                raise ValueError("Choose DXLink, Finnhub or yfinance.")
            if provider == "yfinance" and values.get("interval", self.settings["interval"]) in {"1s", "5s", "15s"}:
                values = dict(values, interval="1m")
            if "stop_loss" in values:
                distance = float(values["stop_loss"])
                if not math.isfinite(distance) or distance < 0.01:
                    raise ValueError("Stop loss must be at least $0.01 per share.")
                values = dict(values, stop_loss=distance)
            if values.get("environment", self.settings["environment"]) not in {"Production", "Sandbox"}:
                raise ValueError("Unknown trading environment.")
            if "environment" in values and values["environment"] != self.settings["environment"]:
                self.auto_enabled = False
            if values.get("interval", self.settings["interval"]) not in INTERVAL_SECONDS:
                raise ValueError("Unknown candlestick interval.")
            if "symbols" in values:
                symbols = values["symbols"]
                if not isinstance(symbols, list) or not all(isinstance(s, str) for s in symbols):
                    raise ValueError("The watchlist must be a list of stock symbols.")
                symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s.strip())) or list(self.default_watchlist)
                if any(len(s) > 30 or not s.replace("-", "").replace(".", "").isalnum() for s in symbols):
                    raise ValueError("Invalid stock symbol in the watchlist.")
                if len(symbols) > WATCHLIST_LIMIT:
                    raise ValueError(f"The watchlist supports up to {WATCHLIST_LIMIT} unique symbols.")
                if symbols != self.settings["symbols"]:
                    self._save_symbols("watchlist", symbols)
                    self.settings["symbols"] = symbols
            environment = values.get("environment", self.settings["environment"])
            selected_feed = {"DXLink": self.dxlink_feeds[environment], "Finnhub": self.finnhub_feed,
                             "yfinance": self.yahoo_feed}[provider]
            if selected_feed is not self.feed or values.get("interval", self.settings["interval"]) != self.settings["interval"]:
                self.market_prices = {}
            if selected_feed is not self.feed:
                self.feed.configure([], "1m", 0)
                self.feed = selected_feed
            for key in self.settings.keys() - {"symbols", "periods"}:
                if key in values:
                    self.settings[key] = values[key]
            interval = self.settings["interval"]
            self.settings["period"] = values.get("period", self.settings["period"])
            allowed = self.settings["periods"].get(interval, ["5d"])
            if self.settings["period"] not in allowed:
                self.settings["period"] = allowed[-1]
            self.update_subscriptions()

    def set_virtual_equity(self, value):
        """Adjust Sandbox equity without altering the persisted trade ledger."""
        target = float(value)
        if not math.isfinite(target) or target <= 0 or target > 100_000_000:
            raise ValueError("Virtual equity must be greater than $0 and no more than $100,000,000.")
        with self.lock:
            if self.settings["environment"] != "Sandbox":
                raise ValueError("Virtual equity can only be changed in Sandbox mode.")
            initial_capital = float(self.settings["initial_capital"])
        key = self._simulator_key()
        with sqlite3.connect(self.db_path) as db:
            trades = db.execute(
                "SELECT COALESCE(SUM(realized_pnl),0) FROM sandbox_sim_trades WHERE account_key=?", (key,)
            ).fetchone()[0]
            positions = db.execute(
                "SELECT quantity,average_price,last_price FROM sandbox_sim_positions WHERE account_key=?", (key,)
            ).fetchall()
            adjustments = db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM sandbox_sim_equity_adjustments WHERE account_key=?", (key,)
            ).fetchone()[0]
            unrealized = sum(q * (mark - avg) for q, avg, mark in positions)
            current = initial_capital + float(trades) + unrealized + float(adjustments)
            adjustment = target - current
            timestamp = datetime.now(PT).isoformat(timespec="seconds")
            db.execute(
                "INSERT INTO sandbox_sim_equity_adjustments(account_key,timestamp,amount) VALUES(?,?,?)",
                (key, timestamp, adjustment),
            )
            db.execute(
                "INSERT INTO sandbox_sim_equity(account_key,timestamp,equity) VALUES(?,?,?)",
                (key, timestamp, target),
            )

    def connect(self, environment):
        if environment == "Sandbox":
            with self.lock:
                self.client, self.environment, self.account_number, self.accounts = None, "Sandbox", "", []
                self.configure({"environment": "Sandbox"})
                self.auto_enabled = False
            return {"account_number": "", "accounts": [], "mode": "local simulator"}
        client, account, accounts = self.broker_connection(environment)
        with self.lock:
            self.client, self.environment = client, environment
            self.account_number, self.accounts = account, accounts
            self.configure({"environment": environment})
            self.auto_enabled = False
        return {"account_number": account, "accounts": accounts}

    @staticmethod
    def broker_client(environment):
        production = environment == "Production"
        prefix = "TASTYTRADE_PROD_" if production else "TASTYTRADE_"
        secret, token = __import__("os").getenv(prefix + "CLIENT_SECRET", ""), __import__("os").getenv(prefix + "REFRESH_TOKEN", "")
        client_id = __import__("os").getenv(prefix + "CLIENT_ID", "")
        if not secret or not token:
            raise ValueError(f"Set {prefix}CLIENT_SECRET and {prefix}REFRESH_TOKEN before connecting.")
        return TastytradeClient(secret, token, client_id,
                                  PRODUCTION_URL if production else SANDBOX_URL,
                                  user_agent="StockTrader/2.0")

    @staticmethod
    def broker_connection(environment):
        client = TradingService.broker_client(environment)
        accounts = client.get_accounts()
        if not accounts:
            raise RuntimeError("No brokerage accounts were returned.")
        first = accounts[0].get("account", accounts[0])
        account = str(first.get("account-number", ""))
        if not account:
            raise ValueError("Broker did not supply an account number.")
        return client, account, accounts

    @staticmethod
    def _record_sim_trade(db, key, now, symbol, stamp, signal, action, quantity, price, pnl, reason):
        timestamp = now.isoformat()
        db.execute("""
            INSERT INTO sandbox_sim_trades
                (account_key,trading_day,symbol,signal_time,signal,action,quantity,price,realized_pnl,created_at)
            VALUES(?,?,?,?,?,?,?,?,?,?)
        """, (key, now.date().isoformat(), symbol, stamp, signal, action, quantity, price, pnl, timestamp))
        opened = action.startswith("SIM_OPEN_")
        record_position(db, timestamp, "Sandbox", "OPENED" if opened else "CLOSED",
                        action.rsplit("_", 1)[1], symbol, quantity, price=price,
                        pnl=None if opened else pnl, source=reason)

    def close_all_positions(self, symbol=None, *, confirm_live=False):
        if self.settings["environment"] == "Production":
            if not confirm_live or self.environment != "Production" or not self.client or not self.account_number:
                raise ValueError("Connect and confirm the production account before closing positions.")
            with self.capital.guard():
                return self._close_live_positions(symbol)
        key, now = self._simulator_key(), datetime.now(PT)
        messages = []
        with sqlite3.connect(self.db_path) as db:
            db.execute("BEGIN IMMEDIATE")
            open_positions = db.execute(
                    """
                    SELECT symbol, quantity, average_price, last_price
                    FROM sandbox_sim_positions
                    WHERE account_key=? AND (? IS NULL OR symbol=?)
                    """,
                    (key, symbol, symbol),
                ).fetchall()

            for symbol, quantity, average_price, last_price in open_positions:
                mark = float(self.market_prices.get(symbol, last_price) or last_price or 0.0)
                quantity = float(quantity)
                if mark <= 0 or quantity == 0:
                    messages.append(f"{symbol}: missing price or zero quantity.")
                    continue

                action = "SIM_CLOSE_LONG" if quantity > 0 else "SIM_CLOSE_SHORT"
                signal = "SELL" if quantity > 0 else "BUY"
                realized_pnl = quantity * (mark - float(average_price))
                close_stamp = now.isoformat(timespec="microseconds")

                self._record_sim_trade(db, key, now, symbol, close_stamp, signal, action,
                                       abs(quantity), mark, realized_pnl, "manual")
                db.execute(
                    "DELETE FROM sandbox_sim_positions WHERE account_key=? AND symbol=?",
                    (key, symbol),
                )
                messages.append(f"{symbol}: sandbox position closed.")
        self.position_log.flush()
        return messages or ["No matching open positions."]

    def _close_live_positions(self, selected):
        client, account = self.client, self.account_number
        positions = client.get_positions(account)
        working = client.live_orders(account)
        view = self.capital.snapshot(client, account, payload(client.get_balances(account)), positions, working)
        messages = []
        for position in positions:
            symbol = position["symbol"]
            if selected and symbol != selected:
                continue
            if (position.get("underlying-symbol") or symbol) in view["protected"]:
                continue
            try:
                if position.get("instrument-type") != "Equity":
                    raise ValueError("Only equity closes are supported.")
                if symbol in view["pending_symbols"]:
                    converted = False
                    for item in working:
                        child = order_body(item)
                        if (child.get("source") == "StockTrader/IntradayStop" and symbol in order_symbols(child)
                                and str(child.get("status", "")).lower() not in TERMINAL_ORDER_STATES):
                            if position.get("quantity-direction") != "Long":
                                raise ValueError("Protective stop does not match the position direction.")
                            client.close_via_stop(account, child, symbol, number(position, "quantity"))
                            messages.append(f"{symbol}: requested market close using the existing stop order.")
                            converted = True
                            break
                    if converted:
                        continue
                    raise ValueError("An order for this symbol is already pending.")
                quantity = abs(number(position, "quantity"))
                direction = position.get("quantity-direction")
                if not quantity or direction not in {"Long", "Short"}:
                    raise ValueError("Broker position size or direction is unavailable.")
                side = "SELL" if direction == "Long" else "BUY"
                action = "Sell to Close" if side == "SELL" else "Buy to Close"
                mark = self.market_prices.get(symbol) or number(position, "mark-price", "mark")
                if mark <= 0:
                    raise ValueError("No reference price available.")
                if quantity.is_integer():
                    order = client.build_equity_market_close(symbol, action, int(quantity), source="StockTrader/ManualClose")
                else:
                    if not payload(client.get_equity(symbol)).get("is-fractional-quantity-eligible"):
                        raise ValueError("Broker does not allow fractional orders for this stock.")
                    order = client.build_equity_order(symbol, action, quantity, mark, source="StockTrader/ManualClose",
                                                      allow_fractional=True)
                order["advanced-instructions"] = {"strict-position-effect-validation": True}
                preview = payload(client.dry_run_order(account, order))
                if preview.get("errors") or preview.get("warnings"):
                    raise ValueError(f"Broker preview blocked: {preview}")
                self.capital.send(client, account, "manual_close", order, quantity, 0,
                                  confirm_live=True, risk_reference_price=mark,
                                  max_order_notional=max(quantity*mark, float(order.get("value", 0))))
                messages.append(f"{symbol}: close order submitted for {quantity:g} shares.")
            except Exception as exc:
                messages.append(f"{symbol}: {exc}")
        return messages or ["No matching intraday positions."]

    def ensure_automation(self):
        with self.lock:
            environment = self.settings["environment"]
            if environment not in {"Sandbox", "Production"}:
                raise ValueError("Unknown trading environment.")
            if self.environment != environment or (environment == "Production" and not self.client):
                self.connect(environment)
            self.auto_enabled = True

    def in_beginning_window(self,now_pt=None):
        """6:30 to 8:00 AM Pacific, Monday through Friday."""
        if now_pt is None:
            now_pt = datetime.now(PT)

        local_time = now_pt.astimezone(PT).time().replace(tzinfo=None)

        return (
            now_pt.astimezone(PT).weekday() < 5
            and wall_time(6, 30) <= local_time < wall_time(8, 0)
        )

    def in_preclose_window(self, now_pt=None):
        """12:45 PM to 1:00 PM Pacific, Monday through Friday."""
        if now_pt is None:
            now_pt = datetime.now(PT)

        local_time = now_pt.astimezone(PT).time().replace(tzinfo=None)

        return (
            now_pt.astimezone(PT).weekday() < 5
            and wall_time(12, 45) <= local_time < wall_time(13, 0)
        )

    def refresh(self):
        if self.settings["environment"] == "Production":
            with self.capital.guard():
                return self._refresh()
        return self._refresh()

    def _refresh(self):
        with self.lock:
            cfg = dict(self.settings)
            client, env, account = self.client, self.environment, self.account_number
            auto = self.auto_enabled
        warnings = []
        production = cfg["environment"] == "Production"
        broker_ready = False
        partition = None
        manual_pending = set()
        if production and client and env == cfg["environment"] and account:
            try:
                balance = payload(client.get_balances(account))
                positions = client.get_positions(account)
                positions_as_of = datetime.now(timezone.utc)
                orders = client.get_orders(account)
                working = client.live_orders(account)
                by_id = {str(order_body(o).get("id")): o for o in [*orders, *working]}
                orders = list(by_id.values())
                partitioned = self.capital.enabled(account)
                if partitioned or self.capital.has_pending_intraday_order(account):
                    view = self.capital.snapshot(client, account, balance, positions, working)
                    manual_pending = {r["symbol"] for r in view["pending"] if r["strategy"] == "manual_close"}
                    cfg = dict(cfg, reserved_symbols=view["pending_symbols"])
                    partition = view if partitioned else None
                    protected = view["protected"]
                    positions = [p for p in positions if (p.get("underlying-symbol") or p.get("symbol")) not in protected]
                    orders = [o for o in by_id.values() if not (order_symbols(order_body(o)) & protected)
                              and order_body(o).get("source") != "StockTrader/LongTerm"]
            except Exception as exc:
                self.last_error = f"Broker refresh failed: {exc}"
                with self.lock:
                    previous = self.snapshot
                    if previous.get("environment") != env or previous.get("account_number") != account:
                        previous = {"environment": env, "account_number": account, "positions": []}
                    self.snapshot = dict(previous, connected=False, automation=auto,
                                         warnings=["Broker data unavailable. Displayed balances and positions may be stale."])
                    return self.snapshot
            else:
                if self.last_error.startswith("Broker refresh failed:"):
                    self.last_error = ""
                broker_ready = True
                held = list(dict.fromkeys(str(p.get("underlying-symbol") or p.get("symbol")).upper()
                                          for p in positions if p.get("underlying-symbol") or p.get("symbol")))
                if held != self.production_holdings:
                    self._save_symbols("production_holdings", held)
                    self.production_holdings = held
                try:
                    self.position_log.observe_broker(account, positions, orders, positions_as_of)
                except (ValueError, TypeError, KeyError, ArithmeticError, sqlite3.Error) as exc:
                    warnings.append(f"Broker position logging failed: {exc}")
        else:
            balance, positions, orders = {}, [], []

        symbols = self.update_subscriptions()
        if self.deferred_symbols:
            warnings.append(f"The {WATCHLIST_LIMIT} market data slots are full. Holdings have priority. "
                            f"Outside the live feed: {', '.join(self.deferred_symbols)}.")
        now = pd.Timestamp(datetime.now(ET))
        seconds = INTERVAL_SECONDS[cfg["interval"]]
        ohlc = self.feed.frames(symbols, seconds, lookback_days(cfg["period"]), now.timestamp())
        feed_status = self.feed.status()
        warnings.extend(msg for msg in (feed_status["error"], feed_status["history_error"]) if msg)
        signals, bars = {}, {}
        sentiment = load_sentiment_snapshot(self.db_path, max_age_hours=24)
        opening_scan = self.in_beginning_window(now) and self.last_opening_scan_day != now.date()
        frames = {}
        latest_closes = {s: self.market_prices[s] for s in symbols if s in self.market_prices}
        for symbol, frame in ohlc.items():
            result = crossover_signals(frame, amplitude=int(cfg["amplitude"]),
                                       channel_deviation=float(cfg["channel_deviation"]))
            stamp = pd.Timestamp(frame.index[-1])
            if stamp.tzinfo is None:
                stamp = stamp.tz_localize(ET)
            bar_end = stamp + pd.Timedelta(seconds=seconds)
            if bar_end.tz_convert("UTC") > now:
                frame, result = frame.iloc[:-1], result.iloc[:-1]
                if frame.empty:
                    continue
                stamp = pd.Timestamp(frame.index[-1])
                if stamp.tzinfo is None:
                    stamp = stamp.tz_localize(ET)
                bar_end = stamp + pd.Timedelta(seconds=seconds)
            if frame.empty:
                continue

            valid_closes = frame.Close.where((frame.Close > 0) & (frame.Close < math.inf)).dropna()
            if not valid_closes.empty:
                latest_closes[symbol] = float(valid_closes.iloc[-1])
            bars[symbol] = {"time": [str(x) for x in frame.index[-300:]],
                            "open": frame.Open.tail(300).astype(float).tolist(),
                            "high": frame.High.tail(300).astype(float).tolist(),
                            "low": frame.Low.tail(300).astype(float).tolist(),
                            "close": frame.Close.tail(300).astype(float).tolist(),
                            "volume": frame.Volume.tail(300).astype(float).tolist(),
                            "halftrend": result.halftrend.tail(300).astype(object).where(pd.notna(result.halftrend.tail(300)), None).tolist(),
                            "buy": frame.Close.tail(300).astype(object).where(result.buy_signal.tail(300), None).tolist(),
                            "sell": frame.Close.tail(300).astype(object).where(result.sell_signal.tail(300), None).tolist(),
                            "signal": result.signal.tail(300).fillna("").tolist()}
            if len(frame) < max(10, int(cfg["amplitude"]) + 1):
                continue
            # Execution must use the same completed candles as the dashboard.
            frames[symbol] = result

            age = max(0.0, (now - bar_end.tz_convert("UTC")).total_seconds())
            last_side, last_loc = get_last_signal(result)
            last_signal_time = str(result.index[last_loc]) if last_loc is not None else None
            loc = last_loc if opening_scan and last_loc is not None else -1
            row = result.iloc[loc]
            side = "BUY" if bool(row.buy_signal) else ("SELL" if bool(row.sell_signal) else "HOLD")
            close = float(frame.iloc[loc].Close)
            signal_time = str(result.index[loc])
            if side != "HOLD" and not is_current_entry_signal(signal_time, now):
                side, signal_time = "HOLD", str(result.index[-1])
            if opening_scan and stamp.tz_convert(ET).date() == now.date():
                self.last_opening_scan_day = now.date()

            # EOD simulator exits are handled explicitly in _simulator();
            # never manufacture a BUY/SELL signal to represent an EOD close.

            record = {"symbol": symbol, "signal": side, "signal_time": signal_time,
                      "close": close, "bar_age_seconds": round(age),
                      "sentiment": sentiment.get(symbol), "sentiment_priority": sentiment_priority(side, sentiment.get(symbol))[1],
                      "latest_signal":last_side, "latest_signal_time":last_signal_time}
            signals[symbol] = record
        rank_reversals(self.feed, signals, cfg, now)
        self.market_prices = latest_closes
        positions_out = []
        if production:
            for item in positions:
                symbol = str(item.get("underlying-symbol", item.get("symbol", ""))).upper()
                qty = number(item, "quantity") * (-1 if str(item.get("quantity-direction", "Long")).lower() == "short" else 1)
                mark = self.market_prices.get(symbol)
                average = number(item, "average-open-price")
                positions_out.append({"symbol": item.get("symbol") or symbol, "instrument_type": item.get("instrument-type"), "quantity": qty, "average_price": average,
                                      "mark": mark, "unrealized_pnl": (mark-average)*qty if mark is not None else None})
        else:
            self._simulator(cfg, signals, self.market_prices)
            positions_out = self._sim_positions(cfg)

        if broker_ready:
            execution_signals = {s:r for s,r in signals.items() if s not in manual_pending}
            if partition is not None:
                protected = partition["protected"]
                execution_signals = {s:r for s,r in execution_signals.items() if s not in protected}
                cfg = dict(cfg, intraday_available=partition["intraday_available"],
                           strategy_equity=partition["intraday_limit"],
                           equity_key=f"Intraday:{account}:{partition['funding']}",
                           reserved_symbols=partition["pending_symbols"])
            self._execute_orders(
                cfg,
                client,
                account,
                balance,
                [p for p in positions if p.get("symbol") not in manual_pending],
                [o for o in orders if not order_symbols(order_body(o)) & manual_pending],
                execution_signals,
                self.market_prices,
                warnings,
                frames
            )
        account_key = f"{cfg['environment']}:{account}"
        equity = []
        events = []
        baseline_nlv = 0.0
        nlv = number(balance, "net-liquidating-value", "net_liquidating_value")
        cash = number(balance, "cash-balance", "cash_balance")
        if production and account:
            equity_key = cfg.get("equity_key", account_key)
            if partition is not None:
                nlv = partition["intraday_limit"]
                cash = cash - partition["ledger_cash"] - partition["daily_cash"]
            if nlv:
                baseline_nlv = self._persist_equity(equity_key, nlv, cash)
            with sqlite3.connect(self.db_path) as db:
                rows = db.execute("SELECT timestamp,net_liquidating_value,cash FROM equity WHERE account_key=? ORDER BY timestamp", (equity_key,)).fetchall()
                events_rows = db.execute("SELECT created_at,symbol,side,status,details FROM signal_events WHERE account_key=? ORDER BY created_at DESC LIMIT 100", (account_key,)).fetchall()
            equity = [{"time": r[0], "value": r[1], "cash": r[2]} for r in rows]
            events = [{"time": r[0], "symbol": r[1], "signal": r[2], "status": r[3], "details": r[4]} for r in events_rows]

        simulator = self._simulator_summary(cfg) if not production else {}
        if self.position_log.write_error:
            warnings.append(self.position_log.write_error)
        snapshot = {"environment": cfg["environment"], "signals": sorted(signals.values(), key=reversal_priority, reverse=True),
                    "positions": positions_out, "simulator": simulator, "equity": equity, "events": events,
                    "market_data": feed_status, "interval": cfg["interval"], "period": cfg["period"], "watchlist": cfg["symbols"],
                    "bars": bars, "warnings": warnings, "connected": bool(client and env == cfg["environment"]),
                    "automation": bool(auto), "account_number": account,
                    "refreshed_at": datetime.now(PT).isoformat(timespec="seconds"),
                    "net_liquidation_value": nlv, "cash": cash,
                    "longterm_allocation_pct": partition["pct"] if partition else None,
                    "baseline_nlv": baseline_nlv,
                    "profit_since_start": nlv - baseline_nlv if baseline_nlv else 0.0}
        with self.lock:
            self.snapshot = snapshot
        return snapshot

    def _persist_equity(self, account, nlv, cash):
        now = datetime.now(PT).isoformat(timespec="seconds")
        with sqlite3.connect(self.db_path) as db:
            db.execute("INSERT INTO equity(account_key,timestamp,net_liquidating_value,cash) VALUES(?,?,?,?)", (account, now, nlv, cash))
            db.execute("INSERT OR IGNORE INTO baseline(account_key,nlv,started_at) VALUES(?,?,?)", (account, nlv, now))
            row=db.execute("SELECT nlv FROM baseline WHERE account_key=?",(account,)).fetchone()
            return float(row[0]) if row else float(nlv)

    def dashboard_view(self, environment):
        with self.lock:
            current = self.snapshot
            mode = self.settings["environment"]
            if environment == mode and current["environment"] == mode:
                return dict(current, trading_environment=mode, last_error=self.last_error)
            view = {k: current[k] for k in ("signals", "bars", "market_data", "watchlist",
                                            "interval", "period") if k in current}
            view.update(environment=environment, trading_environment=mode, view_only=True,
                        connected=False, automation=False, positions=[], events=[], equity=[])
            client, account = self.longterm_client, self.longterm_account
            cfg = dict(self.settings)
        if environment == "Sandbox":
            view.update(positions=self._sim_positions(cfg), simulator=self._simulator_summary(cfg))
        elif client and account:
            try:
                balances = payload(client.get_balances(account))
                positions = client.get_positions(account)
                view.update(account_number=account, connected=True,
                            cash=number(balances, "cash-balance", default=None),
                            net_liquidation_value=number(balances, "net-liquidating-value", default=None),
                            positions=[dict(symbol=p.get("symbol"), quantity=p.get("quantity"),
                                            direction=p.get("quantity-direction"), average_price=p.get("average-open-price"),
                                            mark=p.get("mark")) for p in positions])
            except Exception as exc:
                view["last_error"] = f"Production account data unavailable: {exc}"
        else:
            view["last_error"] = getattr(self, "longterm_connection_error", "")
        return view

    def _simulator_key(self):
        with sqlite3.connect(self.db_path) as db:
            row = db.execute("SELECT account_key FROM sandbox_sim_trades WHERE account_key LIKE 'Sandbox:%' ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                row=db.execute("SELECT account_key FROM sandbox_sim_positions WHERE account_key LIKE 'Sandbox:%' LIMIT 1").fetchone()
        return row[0] if row else "Sandbox:simulator"

    def _sim_positions(self, cfg):
        key = self._simulator_key()
        with sqlite3.connect(self.db_path) as db:
            rows = db.execute("SELECT symbol,quantity,average_price,last_price,opened_at FROM sandbox_sim_positions WHERE account_key=?", (key,)).fetchall()
        return [{"symbol": s, "quantity": q, "average_price": a, "mark": p,
                 "unrealized_pnl": q*(p-a), "opened_at": t} for s,q,a,p,t in rows]

    def _simulator(self, cfg, signals, prices):
        """Update the paper ledger; contrarian and EOD exits always take priority."""
        key, now = self._simulator_key(), datetime.now(PT)
        now_et = now.astimezone(ET)
        is_weekday = now_et.weekday() < 5
        et_time = now_et.time().replace(tzinfo=None)
        in_regular_session = is_weekday and wall_time(9, 30) <= et_time < wall_time(16, 0)
        in_eod_window = self.in_preclose_window(now)

        with sqlite3.connect(self.db_path) as db:
            # Refresh marks for all open positions.
            for symbol, price in prices.items():
                if price and price > 0:
                    db.execute(
                        "UPDATE sandbox_sim_positions SET last_price=? WHERE account_key=? AND symbol=?",
                        (price, key, symbol),
                    )

            # Explicitly close every simulator position during the Pacific EOD window.
            # This is not a synthetic HalfTrend reversal and never opens the other side.
            if in_eod_window:
                open_positions = db.execute(
                    """
                    SELECT symbol, quantity, average_price, last_price
                    FROM sandbox_sim_positions
                    WHERE account_key=?
                    """,
                    (key,),
                ).fetchall()

                for symbol, quantity, average_price, last_price in open_positions:
                    mark = float(prices.get(symbol, last_price) or last_price or 0.0)
                    quantity = float(quantity)
                    if mark <= 0 or quantity == 0:
                        continue

                    action = "SIM_EOD_CLOSE_LONG" if quantity > 0 else "SIM_EOD_CLOSE_SHORT"
                    signal = "SELL" if quantity > 0 else "BUY"
                    realized_pnl = quantity * (mark - float(average_price))
                    close_stamp = now.isoformat(timespec="microseconds")

                    self._record_sim_trade(db, key, now, symbol, close_stamp, signal, action,
                                           abs(quantity), mark, realized_pnl, "end_of_day")
                    db.execute(
                        "DELETE FROM sandbox_sim_positions WHERE account_key=? AND symbol=?",
                        (key, symbol),
                    )

            elif in_regular_session:
                stopped = set()
                for symbol, q, basis, trigger in db.execute(
                    "SELECT symbol,quantity,average_price,stop_price FROM sandbox_sim_positions WHERE account_key=?", (key,)
                ).fetchall():
                    mark = prices.get(symbol)
                    if not mark or not math.isfinite(mark) or mark <= 0:
                        continue
                    if trigger is None:
                        distance = float(cfg["stop_loss"])
                        trigger = round(basis - distance if q > 0 else basis + distance, 2)
                        db.execute("UPDATE sandbox_sim_positions SET stop_price=? WHERE account_key=? AND symbol=?",
                                   (trigger, key, symbol))
                    if (q > 0 and mark > trigger) or (q < 0 and mark < trigger):
                        continue
                    action = "SIM_CLOSE_LONG" if q > 0 else "SIM_CLOSE_SHORT"
                    self._record_sim_trade(db, key, now, symbol, now.isoformat(), "SELL" if q > 0 else "BUY",
                                           action, abs(q), mark, q * (mark - basis), "stop_loss")
                    db.execute("DELETE FROM sandbox_sim_positions WHERE account_key=? AND symbol=?", (key, symbol))
                    stopped.add(symbol)
                for symbol, row in sorted(
                    signals.items(),
                    key=lambda kv: reversal_priority(kv[1]),
                    reverse=True,
                ):
                    if symbol in stopped or symbol not in prices or float(prices[symbol] or 0) <= 0:
                        continue

                    price = float(prices[symbol])
                    position = db.execute(
                        """
                        SELECT quantity, average_price, last_price
                        FROM sandbox_sim_positions
                        WHERE account_key=? AND symbol=?
                        """,
                        (key, symbol),
                    ).fetchone()
                    q, average_price, last_price = map(float, position) if position else (0.0, 0.0, 0.0)

                    # Use the latest completed HalfTrend reversal to close an
                    # existing position, even when the current bar signal is HOLD.
                    latest_side = row.get("latest_signal", row.get("signal"))
                    if latest_side not in ("BUY", "SELL"):
                        continue
                    latest_stamp = row.get("latest_signal_time", row.get("signal_time"))
                    contrarian_side = (
                        "SELL" if q > 0 and latest_side == "SELL"
                        else "BUY" if q < 0 and latest_side == "BUY"
                        else None
                    )

                    side = contrarian_side or str(row.get("signal", "HOLD")).upper()
                    stamp = latest_stamp if contrarian_side else str(row.get("signal_time", ""))
                    if side not in ("BUY", "SELL"):
                        continue

                    # Idempotency is keyed to the actual signal that caused the action.
                    if db.execute(
                        """
                        SELECT 1 FROM sandbox_sim_trades
                        WHERE account_key=? AND symbol=? AND signal_time=? AND signal=?
                        """,
                        (key, symbol, stamp, side),
                    ).fetchone():
                        continue

                    action = "NO_TRADE"
                    realized_pnl = q * (price - average_price)
                    trade_qty = 0.0

                    if contrarian_side:
                        # Close only. A contrarian exit never flips the position.
                        realized_pnl = q * (price - average_price)
                        action = "SIM_CLOSE_LONG" if q > 0 else "SIM_CLOSE_SHORT"
                        trade_qty = abs(q)
                        db.execute(
                            "DELETE FROM sandbox_sim_positions WHERE account_key=? AND symbol=?",
                            (key, symbol),
                        )

                    elif q == 0:
                        if side != "BUY":
                            continue
                        if not is_current_entry_signal(stamp, now_et):
                            continue
                        held = db.execute(
                            """
                            SELECT quantity,average_price,last_price
                            FROM sandbox_sim_positions WHERE account_key=?
                            """,
                            (key,),
                        ).fetchall()
                        realized_before = db.execute(
                            "SELECT COALESCE(SUM(realized_pnl),0) FROM sandbox_sim_trades WHERE account_key=?",
                            (key,),
                        ).fetchone()[0]
                        adjustment_before = db.execute(
                            "SELECT COALESCE(SUM(amount),0) FROM sandbox_sim_equity_adjustments WHERE account_key=?",
                            (key,),
                        ).fetchone()[0]
                        exposure = sum(abs(hq) * hmark for hq, havg, hmark in held)
                        unrealized_before = sum(hq * (hmark - havg) for hq, havg, hmark in held)
                        equity_before = max(
                            0.0,
                            float(cfg["initial_capital"]) + float(realized_before)
                            + unrealized_before + float(adjustment_before),
                        )
                        budget = min(
                            equity_before * float(cfg["sim_allocation_pct"]) / 100,
                            max(0.0, equity_before - exposure),
                        )
                        trade_qty = round(budget / price, 6) if budget > 0 else 0.0
                        if trade_qty > 0 and round(price - float(cfg["stop_loss"]), 2) > 0:
                            action = "SIM_OPEN_LONG"
                            db.execute(
                                """
                                INSERT INTO sandbox_sim_positions
                                (account_key,symbol,quantity,average_price,last_price,opened_at,stop_price)
                                VALUES(?,?,?,?,?,?,?)
                                """,
                                (key, symbol, trade_qty, price, price, now.isoformat(), round(price - float(cfg["stop_loss"]), 2)),
                            )
                    if action != "NO_TRADE":
                        self._record_sim_trade(db, key, now, symbol, stamp, side, action,
                                               trade_qty, price, realized_pnl, "signal")

            rows = db.execute(
                """
                SELECT quantity,average_price,last_price
                FROM sandbox_sim_positions WHERE account_key=?
                """,
                (key,),
            ).fetchall()
            realized = db.execute(
                "SELECT COALESCE(SUM(realized_pnl),0) FROM sandbox_sim_trades WHERE account_key=?",
                (key,),
            ).fetchone()[0]
            adjustments = db.execute(
                "SELECT COALESCE(SUM(amount),0) FROM sandbox_sim_equity_adjustments WHERE account_key=?",
                (key,),
            ).fetchone()[0]
            pnl = float(realized) + sum(q * (mark - avg) for q, avg, mark in rows)
            equity = float(cfg["initial_capital"]) + pnl + float(adjustments)
            db.execute(
                "INSERT INTO sandbox_sim_equity(account_key,timestamp,equity) VALUES(?,?,?)",
                (key, now.isoformat(), equity),
            )

        self.position_log.flush()

    def _simulator_summary(self, cfg):
        key=self._simulator_key()
        with sqlite3.connect(self.db_path) as db:
            trades=db.execute("SELECT trading_day,symbol,signal,action,quantity,price,realized_pnl,created_at FROM sandbox_sim_trades WHERE account_key=? ORDER BY id DESC LIMIT 100",(key,)).fetchall()
            daily_history=db.execute("SELECT trading_day,ROUND(SUM(realized_pnl),2) FROM sandbox_sim_trades WHERE account_key=? GROUP BY trading_day ORDER BY trading_day DESC LIMIT 60",(key,)).fetchall()
            equity=db.execute("SELECT timestamp,equity FROM sandbox_sim_equity WHERE account_key=? ORDER BY timestamp",(key,)).fetchall()
            realized=db.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM sandbox_sim_trades WHERE account_key=?",(key,)).fetchone()[0]
            adjustments=db.execute("SELECT COALESCE(SUM(amount),0) FROM sandbox_sim_equity_adjustments WHERE account_key=?",(key,)).fetchone()[0]
            today=datetime.now(PT).date().isoformat()
            daily=db.execute("SELECT COALESCE(SUM(realized_pnl),0) FROM sandbox_sim_trades WHERE account_key=? AND trading_day=?",(key,today)).fetchone()[0]
            open_rows=db.execute("SELECT quantity,average_price,last_price FROM sandbox_sim_positions WHERE account_key=?",(key,)).fetchall()
        total=float(realized); today=datetime.now(PT).date().isoformat()
        unrealized=sum(q*(mark-avg) for q,avg,mark in open_rows)
        return {"initial_capital":cfg["initial_capital"],"daily_profit":daily,"total_profit":total,
                "daily_profit_pct":daily/float(cfg["initial_capital"])*100,
                "total_profit_pct":total/float(cfg["initial_capital"])*100,
                "unrealized_profit":unrealized,"equity_value":float(cfg["initial_capital"])+total+unrealized+float(adjustments),
                "equity":[{"time":r[0],"value":r[1]} for r in equity],
                "daily":[{"day":r[0],"realized_pnl":r[1]} for r in daily_history],
                "trades":[{"day":r[0],"symbol":r[1],"signal":r[2],"action":r[3],"quantity":r[4],"price":r[5],"realized_pnl":r[6],"time":r[7]} for r in trades]}

    def _execute_orders(
        self,
        cfg,
        client,
        account,
        balance,
        positions,
        orders,
        signals,
        market_prices,
        warnings,
        frames
    ):
        now = datetime.now(PT)
        account_key = f"Production:{account}"

        # =========================================================
        # 1. BUILD CURRENT POSITION QUANTITIES
        # =========================================================

        qty_by = {}

        for p in positions:
            if p.get("instrument-type", "Equity") != "Equity":
                continue
            symbol = str(
                p.get("underlying-symbol", p.get("symbol", ""))
            ).upper()

            if not symbol:
                continue

            quantity = number(p, "quantity")

            direction = str(
                p.get("quantity-direction", "Long")
            ).lower()

            if direction == "short":
                quantity *= -1

            qty_by[symbol] = qty_by.get(symbol, 0.0) + quantity

        portfolio = []

        for symbol, quantity in qty_by.items():
            mark = market_prices.get(symbol, 0)
            if quantity:
                portfolio.append((symbol, quantity, mark))

        # =========================================================
        # 2. ACCOUNT BALANCES
        # =========================================================

        nlv = number(
            balance,
            "net-liquidating-value",
            "net_liquidating_value"
        )

        cash = number(
            balance,
            "cash-balance",
            "cash_balance"
        )

        buying = number(
            balance,
            "equity-buying-power",
            "equity_buying_power",
            default=cash
        )

        # =========================================================
        # 3. IDENTIFY WORKING ORDERS
        # =========================================================

        active = set()
        working_orders = []

        for item in orders:
            order = (
                item.get("order", item)
                if isinstance(item, dict)
                else {}
            )

            if not isinstance(order, dict):
                continue

            status_value = str(
                order.get("status", "")
            ).lower()

            if status_value in TERMINAL_ORDER_STATES:
                continue

            legs = order.get("legs", []) or []

            symbols = [
                str(leg.get("symbol", "")).upper()
                for leg in legs
                if leg.get("symbol")
            ]

            if not symbols:
                continue

            active.update(symbols)

            source = str(
                order.get("source", "")
                or order.get("external-identifier", "")
                or order.get("external_identifier", "")
            )

            working_orders.append({
                "order": order,
                "symbols": symbols,
                "source": source
            })

        # =========================================================
        # A contingent stop is not yet working, including during a partial entry fill.
        for symbol, quantity, _ in portfolio:
            if quantity <= 0 or not float(quantity).is_integer():
                continue
            covered = sum(number(leg, "remaining-quantity", "quantity")
                          for item in working_orders
                          if item["order"].get("order-type") == "Stop"
                          and str(item["order"].get("status", "")).lower() in {"live", "routed"}
                          for leg in item["order"].get("legs", [])
                          if leg.get("symbol") == symbol and leg.get("action") == "Sell to Close")
            if covered < quantity:
                warnings.append(f"{symbol}: broker shows {quantity - covered:g} shares without a confirmed working sell stop.")

        # 4. DAILY LOSS RESTRICTION
        # =========================================================

        with sqlite3.connect(self.db_path) as db:
            dayrows = db.execute(
                """
                SELECT net_liquidating_value
                FROM equity
                WHERE account_key=?
                AND timestamp LIKE ?
                ORDER BY timestamp
                """,
                (
                    cfg.get("equity_key", account_key),
                    now.date().isoformat() + "%"
                )
            ).fetchall()

        dayloss = bool(
            dayrows
            and float(dayrows[0][0]) > 0
            and cfg.get("strategy_equity", nlv) <= float(dayrows[0][0]) * (
                1 - float(cfg["daily_loss_pct"]) / 100
            )
        )

        # =========================================================
        # 5. PRODUCTION END-OF-DAY CLOSEOUT
        #    12:45–1:00 PM PACIFIC
        # =========================================================

        if self.in_preclose_window(now):

            warnings.append(
                "Production EOD closeout active "
                "(12:45–1:00 PM Pacific)."
            )

            working_symbols = set()
            cancellation_failed = False

            # -----------------------------------------------------
            # Identify existing EOD close orders.
            # Do not cancel them or submit duplicate closes.
            # -----------------------------------------------------

            for item in working_orders:

                source = item["source"].lower()

                is_eod_order = (
                    "stocktrader/eod" in source
                )

                if is_eod_order:
                    working_symbols.update(item["symbols"])

            # -----------------------------------------------------
            # Cancel other working equity orders.
            # -----------------------------------------------------

            for item in working_orders:

                order = item["order"]
                symbols = item["symbols"]
                source = item["source"].lower()

                if source == "stocktrader/intradayclose":
                    working_symbols.update(symbols)
                    continue
                if source == "stocktrader/intradaystop" and qty_by.get(symbols[0], 0) > 0:
                    working_symbols.update(symbols)
                    try:
                        client.close_via_stop(account, order, symbols[0], qty_by[symbols[0]])
                    except Exception as exc:
                        warnings.append(f"Protective stop close for {symbols[0]}: {exc}")
                    continue
                if "stocktrader/eod" in source:
                    continue

                order_id = str(
                    order.get(
                        "id",
                        order.get("order-id", "")
                    )
                )

                if not order_id:
                    warnings.append(
                        f"Cannot cancel working order for {symbols}: "
                        "broker order ID is missing."
                    )

                    cancellation_failed = True
                    working_symbols.update(symbols)
                    continue

                try:
                    client.cancel_working_order(account, order)

                    working_symbols.update(symbols)

                    warnings.append(
                        f"Cancellation requested for working order "
                        f"{order_id}."
                    )

                except Exception as exc:

                    cancellation_failed = True
                    working_symbols.update(symbols)

                    warnings.append(
                        f"Could not cancel working order "
                        f"{order_id}: {exc}"
                    )

            # Do not submit close orders until previous working
            # orders have been reconciled by a subsequent refresh.
            if working_symbols or cancellation_failed:

                warnings.append(
                    "EOD closeout waiting for existing orders "
                    "to clear: "
                    + ", ".join(sorted(working_symbols))
                )

                # Other symbols with no working orders can still be closed.

            # -----------------------------------------------------
            # Close every remaining position.
            # -----------------------------------------------------

            for symbol, quantity, mark in portfolio:

                if not quantity or symbol in working_symbols:
                    continue

                action = (
                    "Sell to Close"
                    if quantity > 0
                    else "Buy to Close"
                )

                qty = abs(quantity)

                fractional_qty = not float(qty).is_integer()

                try:
                    if mark <= 0:
                        raise ValueError("No candle close available.")

                    # ---------------------------------------------
                    # Fractional position
                    # ---------------------------------------------

                    if fractional_qty:

                        if mark <= 0:
                            raise ValueError(
                                "Fractional close requires a usable "
                                "market price."
                            )

                        definition = payload(
                            client.get_equity(symbol)
                        )

                        if not definition.get(
                            "is-fractional-quantity-eligible"
                        ):
                            raise ValueError(
                                f"Position quantity {qty:g} is fractional, "
                                "but the instrument does not support "
                                "fractional orders."
                            )

                        order = client.build_equity_order(
                            symbol,
                            action,
                            qty,
                            mark,
                            source="StockTrader/EOD",
                            allow_fractional=True
                        )

                    # ---------------------------------------------
                    # Whole-share position
                    # ---------------------------------------------

                    else:

                        order = client.build_equity_market_close(
                            symbol,
                            action,
                            int(qty),
                            source="StockTrader/EOD"
                        )

                    # ---------------------------------------------
                    # Broker dry run
                    # ---------------------------------------------

                    dry = payload(
                        client.dry_run_order(account, order)
                    )

                    errors = (
                        dry.get("errors", [])
                        if isinstance(dry, dict)
                        else []
                    )

                    broker_warnings = (
                        dry.get("warnings", [])
                        if isinstance(dry, dict)
                        else []
                    )

                    if errors or broker_warnings:
                        raise TastytradeAPIError(
                            f"EOD dry-run blocked: "
                            f"{errors} {broker_warnings}"
                        )

                    # ---------------------------------------------
                    # Submit close order
                    # ---------------------------------------------

                    client.submit_order(
                        account,
                        order,
                        confirm_live=True,
                        max_order_notional=(
                            qty * mark if mark > 0 else None
                        ),
                        risk_reference_price=(
                            mark if mark > 0 else None
                        )
                    )

                    warnings.append(
                        f"EOD close submitted: {symbol}, "
                        f"{action}, quantity={qty:g}."
                    )

                except Exception as exc:

                    warnings.append(
                        f"EOD close {symbol} needs attention: {exc}"
                    )

            # Never process normal signals during EOD closeout.
            return

        # =========================================================
        # 6. REGULAR MARKET HOURS
        # =========================================================

        now_et = now.astimezone(ET)

        if not (
            now_et.weekday() < 5
            and wall_time(9, 30)
            <= now_et.time().replace(tzinfo=None)
            < wall_time(16, 0)
        ):
            return

        # =========================================================
        # 7. ORDER SIGNALS BY PRIORITY
        # =========================================================

        ordered = sorted(
            signals.values(),
            key=reversal_priority,
            reverse=True
        )

        stopped = set()
        for position in positions:
            symbol = position.get("symbol")
            quantity = qty_by.get(symbol, 0)
            mark = market_prices.get(symbol, 0)
            basis = number(position, "average-open-price")
            if (quantity <= 0 or basis <= 0 or mark <= 0 or
                    mark > basis - float(cfg["stop_loss"]) or
                    (symbol in cfg.get("reserved_symbols", ()) and symbol not in active)):
                continue
            stopped.add(symbol)
            existing = [w for w in working_orders if symbol in w["symbols"]]
            try:
                if existing:
                    if len(existing) == 1 and existing[0]["source"].lower() == "stocktrader/intradaystop":
                        client.close_via_stop(account, existing[0]["order"], symbol, quantity)
                    continue
                order = client.build_equity_order(symbol, "Sell to Close", quantity, mark,
                                                  source="StockTrader/IntradayClose",
                                                  allow_fractional=not float(quantity).is_integer())
                preview = payload(client.dry_run_order(account, order))
                if preview.get("errors") or preview.get("warnings"):
                    raise ValueError(f"Stop exit preflight blocked: {preview}")
                self.capital.send(client, account, "manual_close", order, quantity, 0,
                                  confirm_live=True, risk_reference_price=mark, max_order_notional=quantity*mark)
            except Exception as exc:
                warnings.append(f"{symbol} local stop exit: {exc}")

        available = cfg.get("intraday_available", min(cash, buying))
        sizing_equity = cfg.get("strategy_equity", nlv)
        for row in ordered:

            symbol = row["symbol"]
            if symbol in stopped:
                continue
            side = row["signal"]
            stamp = row.get("signal_time")
            if symbol in cfg.get("reserved_symbols", ()) and symbol not in active:
                continue

            if symbol not in frames:
                continue

            # Always inspect the most recent actual HalfTrend reversal.
            last_side, last_loc = get_last_signal(frames[symbol])
            if last_side is None:
                continue

            q = qty_by.get(symbol, 0.0)

            # A BUY signal closes a short.
            # A SELL signal closes a long.
            contrarian_exit = (
                (q > 0 and last_side == "SELL")
                or
                (q < 0 and last_side == "BUY")
            )

            # Override HOLD or an outdated signal when a position
            # requires a contrarian exit.
            if contrarian_exit:
                side = last_side
                stamp = str(frames[symbol].index[last_loc])

            # Only skip HOLD if there is no required exit.
            if side not in ("BUY", "SELL"):
                continue
            if not contrarian_exit and not is_current_entry_signal(stamp, now_et):
                continue

            # Check duplicate events AFTER identifying the exit.
            with sqlite3.connect(self.db_path) as db:

                previous = db.execute(
                    """
                    SELECT status, external_id
                    FROM signal_events
                    WHERE account_key=?
                    AND symbol=?
                    AND signal_time=?
                    AND side=?
                    """,
                    (account_key, symbol, stamp, side)
                ).fetchone()

            # Ordinary same-direction signals remain idempotent. A prior
            # contrarian submission is retried if the position is still open
            # and there is no longer a working broker order for this symbol.
            if previous and previous[0] in (
                "Submitted",
                "Skipped",
                "Filled",
                "Contrarian close submitted",
                "Contrarian close submitted (awaiting fill)",
            ):
                # A still-open position with an opposite signal must always
                # be reconsidered. The active-order branch below prevents
                # duplicate closes and requests cancellation when appropriate.
                if not contrarian_exit:
                    continue

            same_direction = (
                (q > 0 and last_side == "BUY")
                or (q < 0 and last_side == "SELL")
            )

            price = market_prices.get(symbol, 0.0)
            source = "latest completed candle close"

            action = None
            qty = 0
            fractional = False

            status = "Observed · monitor only"
            details = "No order submitted."
            external = ""

            if contrarian_exit and not float(q).is_integer():
                try:
                    instrument = payload(client.get_equity(symbol))
                    fractional = bool(instrument.get("is-fractional-quantity-eligible"))
                except TastytradeAPIError as exc:
                    warnings.append(f"{symbol}: could not verify fractional eligibility: {exc}")

            # =====================================================
            # 8. PRIORITY 1: CONTRARIAN POSITION EXIT
            # =====================================================

            if contrarian_exit:

                if (
                    symbol not in active and price <= 0
                ):

                    status = "Close blocked"

                    details = (
                        "No candle close available for contrarian exit."
                    )

                elif symbol in active:

                    cancel_requested = False
                    cancel_errors = []
                    for working in working_orders:
                        if symbol not in working["symbols"]:
                            continue
                        order_data = working["order"]
                        working_source = str(working.get("source", "")).lower()
                        # Never cancel our own already-submitted contrarian
                        # close merely because it is still working.
                        if working_source == "stocktrader/intradaystop":
                            try:
                                client.close_via_stop(account, order_data, symbol, q)
                                cancel_requested = True
                            except Exception as exc:
                                cancel_errors.append(str(exc))
                            continue
                        if working_source in {"stocktrader/contrarianexit", "stocktrader/intradayclose"}:
                            cancel_requested = True
                            continue
                        order_id = str(
                            order_data.get("id", order_data.get("order-id", ""))
                        )
                        if not order_id:
                            cancel_errors.append("working order has no broker order ID")
                            continue
                        try:
                            client.cancel_working_order(account, working["order"])
                            cancel_requested = True
                        except Exception as cancel_exc:
                            cancel_errors.append(f"{order_id}: {cancel_exc}")

                    status = "Close pending"
                    details = (
                        "Cancellation requested for conflicting working order(s); "
                        "the broker must report a terminal state and the position must "
                        "be reconciled before another close is sent."
                        if cancel_requested and not cancel_errors
                        else "A conflicting working order must clear before closing. "
                             + ("; ".join(cancel_errors) if cancel_errors else "")
                    )

                else:

                    action = (
                        "Sell to Close"
                        if q > 0
                        else "Buy to Close"
                    )

                    qty = abs(q)

                    if not fractional and not float(qty).is_integer():

                        status = "Close blocked"

                        details = (
                            f"Position quantity {qty:g} is fractional, "
                            "but the instrument does not support "
                            "fractional orders."
                        )

                        qty = 0

                    elif not fractional:

                        qty = int(qty)

                    if qty <= 0 and status != "Close blocked":

                        status = "Close blocked"

                        details = (
                            "Position quantity is below supported "
                            "closing precision."
                        )

            # =====================================================
            # 9. PRIORITY 2: PREVENT AUTOMATIC REVERSALS
            # =====================================================

            elif same_direction:

                status = "Skipped"

                details = (
                    "Existing position already matches signal direction."
                )

            elif side == "SELL":
                status = "Skipped"
                details = "Short entries are disabled."

            # =====================================================
            # 10. PRIORITY 3: NORMAL ENTRY RESTRICTIONS
            # =====================================================

            else:

                if not self.auto_enabled:

                    status = "Observed · automatic trading disabled"

                    details = (
                        "New entries are disabled; contrarian risk-reducing exits remain enabled."
                    )

                elif symbol in active:

                    status = "Blocked"

                    details = (
                        "Working broker order exists for symbol."
                    )

                elif any(mark <= 0 for _, _, mark in portfolio):
                    status = "Blocked"
                    details = "Waiting for market prices to value existing exposure."

                elif dayloss:

                    status = "Blocked"

                    details = (
                        "Daily loss limit pauses new entries."
                    )

                elif price <= 0:
                    status = "Blocked"
                    details = "No candle close available."
                elif number(row, "close") <= 0:
                    status = "Blocked"
                    details = "Signal candle has no valid closing price."
                elif (gap_pct := abs(price - row["close"]) / row["close"] * 100) > float(cfg["max_gap_pct"]):
                    status = "Blocked"
                    details = (f"Market price {price:g} versus signal candle close {row['close']:g}: "
                               f"{gap_pct:.2f}% gap exceeds the {cfg['max_gap_pct']}% limit.")

                else:
                    long_exposure = sum(
                        abs(pq) * pm
                        for _, pq, pm in portfolio
                        if pq > 0
                    )

                    budget = min(
                        sizing_equity * float(cfg["allocation_pct"]) / 100,
                        available,
                        buying,
                        cash,
                        float(cfg["max_order_notional"]),
                        max(
                            0,
                            sizing_equity * float(cfg["max_portfolio_pct"]) / 100
                            - long_exposure
                        )
                    )

                    qty = allocation_quantity(budget, price)
                    if 0 < qty < 1:
                        try:
                            fractional = bool(payload(client.get_equity(symbol)).get("is-fractional-quantity-eligible"))
                        except Exception as exc:
                            warnings.append(f"{symbol}: fractional eligibility lookup failed: {exc}")
                            continue
                        if not fractional or budget < 5:
                            qty = 0
                            status, details = "Blocked", "Allocation cannot fund an eligible fractional entry."

                    action = "Buy to Open"

            # =====================================================
            # 11. SUBMIT ORDER
            # =====================================================

            if action and qty > 0:

                try:

                    if (
                        contrarian_exit
                        and float(qty).is_integer()
                    ):
                        order = client.build_equity_market_close(
                            symbol,
                            action,
                            int(qty),
                            source="StockTrader/ContrarianExit",
                        )
                    else:
                        order = client.build_equity_order(
                            symbol,
                            action,
                            qty,
                            price,
                            source=(
                                "StockTrader/ContrarianExit"
                                if contrarian_exit
                                else "StockTrader/2.0"
                            ),
                            stop_loss=None if contrarian_exit or fractional else cfg["stop_loss"],
                            allow_fractional=fractional
                        )

                    entry = order.get("trigger-order", order)
                    external = entry.get("external-identifier", "")

                    # ---------------------------------------------
                    # Broker dry run
                    # ---------------------------------------------

                    dry = payload(
                        client.dry_run_order(account, order)
                    )

                    errors = (
                        dry.get("errors", [])
                        if isinstance(dry, dict)
                        else []
                    )

                    broker_warnings = (
                        dry.get("warnings", [])
                        if isinstance(dry, dict)
                        else []
                    )

                    if errors or broker_warnings:

                        raise TastytradeAPIError(
                            f"Broker dry-run blocked: "
                            f"{errors} {broker_warnings}"
                        )

                    reference_price = price
                    order_notional = (
                        qty * reference_price if reference_price > 0 else None
                    )

                    # ---------------------------------------------
                    # Submit order. A market order is not a fill
                    # confirmation; the next refresh must reconcile it.
                    # ---------------------------------------------

                    track_entry = not contrarian_exit
                    if track_entry:
                        maximum = float(entry["value"]) if "value" in entry else qty * price
                        fees = amount((dry.get("fee-calculation") or {}).get("total-fees"))
                        reserve = maximum + abs(fees)
                        if not math.isfinite(reserve) or reserve > available:
                            raise ValueError("Order exceeds remaining intraday funds.")
                        available -= reserve
                    options = dict(confirm_live=True, max_order_notional=(
                        order_notional if contrarian_exit else float(cfg["max_order_notional"])),
                        risk_reference_price=reference_price if reference_price > 0 else None)
                    if track_entry:
                        self.capital.send(client, account, "intraday", order, qty, reserve, **options)
                    else:
                        client.submit_order(account, order, **options)

                    status = (
                        "Contrarian close submitted (awaiting fill)"
                        if contrarian_exit
                        else "Submitted"
                    )

                    details = (
                        f"{action} {qty:g}; "
                        f"price source: {source}"
                    )

                    # Prevent duplicate orders during this cycle.
                    active.add(symbol)

                    # Update in-memory position to prevent another
                    # signal from treating the position as still flat.
                    if contrarian_exit:
                        qty_by[symbol] = 0.0

                except ClosingOnly as exc:
                    status = "Close blocked" if contrarian_exit else "Skipped"
                    details = str(exc)
                except Exception as exc:

                    status = "Order error / check broker"

                    details = str(exc)[:500]

            # =====================================================
            # 12. SAVE SUCCESSFUL OR TERMINAL SIGNAL EVENTS
            # =====================================================

            if status in (
                "Submitted",
                "Contrarian close submitted (awaiting fill)",
                "Skipped"
            ):

                with sqlite3.connect(self.db_path) as db:

                    db.execute(
                        """
                        INSERT OR REPLACE INTO signal_events
                        (
                            account_key,
                            symbol,
                            signal_time,
                            side,
                            status,
                            details,
                            external_id,
                            created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            account_key,
                            symbol,
                            stamp,
                            side,
                            status,
                            details,
                            external,
                            datetime.now(PT).isoformat(
                                timespec="seconds"
                            )
                        )
                    )

            else:

                warnings.append(
                    f"{symbol} {side}: {status} - {details}"
                )
