import asyncio
from contextlib import asynccontextmanager
import gc
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

import pandas as pd

from article_sentiment import fetch_stock_articles
from market_data import FinnhubError, FinnhubFeed, YahooFeed
from observed_universe import save_observed_symbols
from trading_service import TradingService


class FeedTests(unittest.TestCase):
    @patch("market_data.yf.download")
    def test_yahoo_refreshes_order_price_at_minute_rollover(self, download):
        feed = YahooFeed()
        feed.configure(["AAA"], "5m", 7)
        start = pd.Timestamp("2026-12-14 15:00", tz="UTC")
        bars = pd.DataFrame({"Open": [10, 11], "High": [10, 11], "Low": [10, 11],
                             "Close": [10, 11], "Volume": [5, 7]},
                            index=pd.date_range(start, periods=2, freq="min"))
        download.side_effect = [bars.iloc[:1], bars, bars]
        for offset, expected in [(59, 10), (60, 11), (61, 11), (120, 0)]:
            with patch("market_data.time.time", return_value=start.timestamp() + offset):
                self.assertEqual(feed.order_price("AAA", "BUY")[0], expected)
        self.assertEqual(download.call_count, 3)

    @patch("market_data.yf.download")
    def test_yahoo_switch_uses_completed_bars_and_fresh_marks_in_either_mode(self, download):
        service = TradingService(self.path)
        start = pd.Timestamp("2026-12-14 15:00", tz="UTC")
        now = start.timestamp() + 70
        bars = pd.DataFrame({"Open": [10, 11], "High": [11, 12], "Low": [9, 10],
                             "Close": [10, 12], "Volume": [100, 200]},
                            index=pd.date_range(start, periods=2, freq="min"))
        download.return_value = pd.concat({"AAA": bars}, axis=1)
        for environment in ("Sandbox", "Production"):
            service.configure(dict(environment=environment, symbols=["AAA"], data_provider="yfinance", interval="5s"))
            self.assertEqual(service.settings["interval"], "1m")
            self.assertEqual(service.feed.frames(["AAA"], 60, 7, now)["AAA"].Close.tolist(), [10])
            self.assertEqual(service.feed.status()["candle_provider"], "yfinance")
            with patch("market_data.time.time", return_value=now):
                self.assertEqual(service.feed.order_price("AAA", "BUY")[0], 12)
            with patch("market_data.time.time", return_value=start.timestamp() + 119):
                self.assertEqual(service.feed.order_price("AAA", "BUY")[0], 12)
            with patch("market_data.time.time", return_value=start.timestamp() + 120):
                self.assertEqual(service.feed.order_price("AAA", "BUY")[0], 0)
        service.configure({"data_provider": "Finnhub", "interval": "5s"})
        self.assertIsInstance(service.feed, FinnhubFeed)

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(gc.collect)
        self.path = Path(directory) / "test.sqlite3"
        self.feed = FinnhubFeed(self.path)
        self.feed.configure(["AAA", "BBB"], "5s", 7)
        self.feed.subscribed_at = {"AAA": 0, "BBB": 0}

    def test_boundaries_ohlcv_late_ticks_silence_and_restart(self):
        def tick(s, t, p, v):
            return {"s": s, "t": t, "p": p, "v": v}
        self.feed.ingest({"type": "trade", "data": [
            tick("AAA", 4000, 14, 2), tick("AAA", 1000, 12, 1),
            tick("AAA", 4000, 11, 3), tick("AAA", 5000, 16, 4),
            tick("BBB", 3000, 100, 5), tick("OTHER", 1000, 1, 1),
            tick("AAA", 15000, 9, 6), tick("AAA", 7000, float("nan"), 8),
        ]}, 15500)
        self.feed.flush(15500)
        self.assertEqual(self.feed.frames(["AAA"], 15, 1, 16), {})
        self.feed.flush(16000)
        self.feed.ingest({"type": "trade", "data": [tick("AAA", 2000, 1000, 100)]}, 17000)
        self.feed.flush(21000)
        feed = FinnhubFeed(self.path)
        ones = feed.frames(["AAA"], 1, 1, 21)["AAA"]
        self.assertEqual(ones.index.second.tolist(), [1, 4, 5, 15])
        self.assertEqual(ones.values.tolist(), [[12, 12, 12, 12, 1], [14, 14, 11, 11, 5],
                                               [16, 16, 16, 16, 4], [9, 9, 9, 9, 6]])
        fives = feed.frames(["AAA", "BBB", "OTHER"], 5, 1, 21)
        self.assertEqual(set(fives), {"AAA", "BBB"})
        self.assertEqual(fives["AAA"].values.tolist(),
                         [[12, 14, 11, 11, 6], [16, 16, 16, 16, 4], [9, 9, 9, 9, 6]])
        self.assertEqual(fives["BBB"].values.tolist(), [[100, 100, 100, 100, 5]])
        fifteen = feed.frames(["AAA"], 15, 1, 21)["AAA"]
        self.assertEqual(fifteen.values.tolist(), [[12, 16, 11, 16, 10]])
        self.assertEqual(str(fifteen.index.tz), "UTC")
        self.assertEqual(self.feed.prices(21), {})
        self.feed.connected = True
        self.assertEqual(self.feed.prices(21), {"AAA": 9, "BBB": 100})
        self.assertEqual(self.feed.prices(46), {})

    def test_partial_subscription_and_quote_entitlement(self):
        self.feed.connected = True
        self.feed.subscribed_at["AAA"] = 1300
        self.feed.ingest({"type": "trade", "data": [
            {"s": "AAA", "t": 2500, "p": 2, "v": 1}, {"s": "AAA", "t": 5100, "p": 3, "v": 1}]}, 5200)
        self.feed.flush(16000)
        self.assertEqual(len(self.feed.frames(["AAA"], 5, 1, 16)["AAA"]), 1)
        self.assertFalse(self.feed.frames(["AAA"], 15, 1, 16))
        with patch("market_data.time.time", return_value=16):
            with patch("market_data.finnhub_get", return_value={"b": 2, "a": 4, "t": 15000}):
                self.assertEqual(self.feed.order_price("AAA", "BUY"), (4, "Finnhub bid/ask"))
                self.assertEqual(self.feed.order_price("AAA", "SELL"), (2, "Finnhub bid/ask"))
            with patch("market_data.finnhub_get", side_effect=FinnhubError("denied", 403)) as denied:
                self.assertEqual(self.feed.order_price("AAA", "SELL"), (3, "Finnhub last trade"))
                self.assertEqual(self.feed.order_price("AAA", "BUY"), (3, "Finnhub last trade"))
                denied.assert_called_once()
        with patch("market_data.time.time", return_value=60):
            self.assertEqual(self.feed.order_price("AAA", "BUY")[0], 0)

    def test_both_modes_use_same_candles_and_include_all_holdings(self):
        save_observed_symbols(self.path, ["AAA", "BBB"])
        service = TradingService(self.path)
        service.configure({"data_provider": "Finnhub"})
        service.feed._store([("AAA", seconds, 60, 10, 12, 9, 11, 3) for seconds in (1, 5, 15)])
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO sandbox_sim_positions VALUES('Sandbox:simulator','SIM',1,10,10,'test',NULL)")
        with patch("trading_service.datetime") as clock:
            clock.now.side_effect = lambda tz: pd.Timestamp(100, unit="s", tz="UTC").tz_convert(tz).to_pydatetime()
            broker = Mock()
            broker.get_balances.return_value = {}
            broker.get_orders.return_value = []
            broker.live_orders.return_value = []
            broker.get_positions.return_value = [{"symbol": "LIVE", "quantity": 1}]
            service.environment, service.account_number, service.client = "Production", "acct", broker
            for mode in ("Production", "Sandbox"):
                for interval in ("1s", "5s", "15s"):
                    service.configure({"environment": mode, "interval": interval})
                    snapshot = service.refresh()
                    self.assertEqual(snapshot["bars"]["AAA"]["volume"], [3])
                    self.assertEqual(snapshot["signals"], [])  # chart available during warm-up
                    self.assertEqual(set(service.feed.symbols), {"AAA", "BBB", "SIM", "LIVE"})
            broker.submit_order.assert_not_called()
            broker._request.assert_not_called()
        service.configure({"symbols": ["BBB", "NEW", "BBB"]})
        self.assertEqual(set(service.feed.symbols), {"SIM", "LIVE", "BBB", "NEW"})
        self.assertEqual(set(TradingService(self.path).feed.symbols), set(service.feed.symbols))

    def test_watchlist_limit_on_upgrade_edits_and_holdings_changes(self):
        old_list = [f"S{i:03}" for i in range(100)]
        save_observed_symbols(self.path, old_list)
        service = TradingService(self.path)
        self.assertEqual(service.default_watchlist, old_list[:50])
        self.assertEqual(service.settings["symbols"], old_list[:50])

        custom = old_list[::-1]
        service._save_symbols("default", old_list)
        service._save_symbols("watchlist", custom)
        service = TradingService(self.path)
        self.assertEqual(service._load_symbols("default"), old_list[:50])
        self.assertEqual(service._load_symbols("watchlist"), custom[:50])
        with self.assertRaisesRegex(ValueError, "50 unique symbols"):
            service.configure({"symbols": custom[:51]})
        service.configure({"symbols": custom[:50] + [custom[0].lower()]})

        service.production_holdings = ["LIVE", custom[0]]
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO sandbox_sim_positions VALUES('Sandbox:simulator','SIM',1,10,10,'test',NULL)")
        self.assertEqual(service.update_subscriptions(), ["LIVE", custom[0], "SIM", *custom[1:48]])
        self.assertEqual(service.deferred_symbols, custom[48:50])
        self.assertEqual(list(service.feed.symbols), service.observed_symbols)
        self.assertEqual(service._load_symbols("watchlist"), custom[:50])
        service.production_holdings = []
        with sqlite3.connect(self.path) as db:
            db.execute("DELETE FROM sandbox_sim_positions")
        self.assertEqual(service.update_subscriptions(), custom[:50])
        self.assertEqual(service.deferred_symbols, [])

    def test_minute_backfill_cannot_create_second_bars_or_include_open_minute(self):
        data = {"s": "ok", "t": [60, 120], "o": [1, 2], "h": [2, 3],
                "l": [1, 2], "c": [2, 3], "v": [10, 12]}
        with patch("market_data.finnhub_get", return_value=data) as request:
            self.feed._backfill("AAA", 60, 7, 150)
            self.assertEqual(request.call_args.kwargs["resolution"], "1")
        self.assertEqual(self.feed.frames(["AAA"], 60, 7, 150)["AAA"].values.tolist(),
                         [[1, 2, 1, 2, 10]])
        for seconds in (1, 5, 15):
            self.assertEqual(self.feed.frames(["AAA"], seconds, 7, 150), {})

    def test_long_intervals_use_completed_finnhub_trade_candles(self):
        for interval, seconds in (("5m", 300), ("15m", 900), ("30m", 1800), ("60m", 3600)):
            with self.subTest(interval=interval):
                self.feed.configure(["AAA"], interval, 7)
                self.assertEqual(self.feed.history, (seconds, 7))
                self.assertEqual(self.feed.status()["candle_provider"], "Finnhub")
        self.feed.ingest({"type": "trade", "data": [
            {"s":"AAA", "t":3601000, "p":10, "v":2},
            {"s":"AAA", "t":3602000, "p":12, "v":3}]}, 3602000)
        self.feed.flush(7202000)
        for seconds in (300, 900, 1800, 3600):
            self.assertEqual(self.feed.frames(["AAA"], seconds, 7, 3600 + seconds - 1), {})
            frame = self.feed.frames(["AAA"], seconds, 7, 3600 + seconds)["AAA"]
            self.assertEqual(frame.values.tolist(), [[10,12,10,12,5]])

    def test_short_lookbacks_select_complete_candles_in_both_modes(self):
        service = TradingService(self.path)
        service.configure({"data_provider": "Finnhub"})
        end = pd.Timestamp("2026-11-28 17:00:00", tz="UTC")
        boundary = int(end.timestamp())
        service.feed._store(("AAA", seconds, stamp, 10, 10, 10, 10, 1)
                            for seconds in (1, 5, 15)
                            for stamp in range(boundary - 3660, boundary + seconds, seconds))
        windows = {"1s": {"1m": 60, "5m": 300}, "5s": {"1m": 60, "5m": 300, "15m": 900},
                   "15s": {"5m": 300, "15m": 900, "30m": 1800, "1h": 3600}}
        now = end + pd.Timedelta(seconds=0.5)
        with patch("trading_service.datetime") as clock:
            clock.now.side_effect = lambda tz: now.tz_convert(tz).to_pydatetime()
            for mode in ("Sandbox", "Production"):
                for interval, choices in windows.items():
                    seconds = int(interval[:-1])
                    self.assertEqual(service.settings["periods"][interval], [*choices, "7d"])
                    for period, duration in choices.items():
                        with self.subTest(mode=mode, interval=interval, period=period):
                            service.configure({"environment": mode, "symbols": ["AAA"],
                                               "interval": interval, "period": period})
                            snapshot = service.refresh()
                            stamps = [int(pd.Timestamp(t).timestamp()) for t in snapshot["bars"]["AAA"]["time"]]
                            self.assertEqual(stamps, list(range(boundary - duration, boundary, seconds)))
                            self.assertEqual(snapshot["period"], period)
                            self.assertIsNone(service.feed.history)
        service.configure({"interval": "1m"})
        self.assertEqual(service.settings["period"], "7d")
        self.assertEqual(service.feed.history, (60, 7))

    def test_history_403_stops_downloads_but_charts_keep_collecting_in_both_modes(self):
        service = TradingService(self.path)
        service.configure({"symbols": ["AAA", "BBB"], "interval": "1m", "data_provider": "Finnhub"})
        feed = service.feed
        start = int(pd.Timestamp.now(tz="UTC").timestamp()) // 60 * 60 - 120
        feed._store([("AAA", 60, start - 60, 9, 9, 9, 9, 1)])
        denied = Mock(ok=False, status_code=403)
        with patch.dict(os.environ, FINNHUB_API_KEY="test"), patch("market_data.requests.get", return_value=denied) as get:
            asyncio.run(asyncio.wait_for(feed.backfill_minutes(), timeout=5))
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], "https://finnhub.io/api/v1/stock/candle")

        feed.subscribed_at = {"AAA": start * 1000}
        feed.ingest({"type": "trade", "data": [
            {"s": "AAA", "t": (start + 1) * 1000, "p": 10, "v": 2},
            {"s": "AAA", "t": (start + 16) * 1000, "p": 12, "v": 3},
        ]}, (start + 16) * 1000)
        feed.flush((start + 61) * 1000)
        for mode in ("Sandbox", "Production"):
            for interval in ("1s", "5s", "15s", "1m"):
                with self.subTest(mode=mode, interval=interval):
                    service.configure({"environment": mode, "interval": interval})
                    snapshot = service.refresh()
                    self.assertEqual(snapshot["market_data"]["local_minute_history"], interval == "1m")
                    self.assertEqual(snapshot["market_data"]["history_error"], "")
                    self.assertEqual(snapshot["bars"]["AAA"]["close"], [9, 12] if interval == "1m" else [10, 12])
                    self.assertEqual(snapshot["bars"]["AAA"]["volume"], [1, 5] if interval == "1m" else [2, 3])

    def test_finnhub_headlines_are_filtered_sorted_and_deduplicated(self):
        now = int(pd.Timestamp.now(tz="UTC").timestamp())
        row = {"id": 9, "headline": "Latest", "summary": "Text", "source": "Wire",
               "url": "https://example.com/news", "datetime": now - 1}
        older = dict(row, id=7, headline="Older", datetime=now - 90)
        expired = dict(row, id=5, datetime=now - 90000)
        with patch("article_sentiment.finnhub_get", return_value=[older, row, row, expired]) as request:
            articles, errors = fetch_stock_articles(["AAA"], per_symbol=2)
        self.assertEqual(request.call_args.args, ("company-news",))
        self.assertEqual(errors, [])
        self.assertEqual([a["title"] for a in articles], ["Latest", "Older"])
        self.assertEqual(articles[0]["publisher"], "Wire")

    def test_socket_reconnect_and_subscription_changes(self):
        self.feed.subscribed_at.clear()
        attempts, sent = [], []
        async def exercise():
            changed = asyncio.Event()
            class Socket:
                async def send(inner, raw):
                    sent.append((len(attempts), json.loads(raw)))
                async def recv(inner):
                    if len(attempts) == 1:
                        raise ConnectionError("lost")
                    if self.feed.symbols == ("AAA", "BBB"):
                        self.feed.configure(["BBB", "CCC"], "15s", 7)
                        return json.dumps({"type": "ping"})
                    changed.set()
                    return await asyncio.Future()
            @asynccontextmanager
            async def socket(*args, **kwargs):
                attempts.append(True)
                yield Socket()
            with patch("market_data.connect", socket), patch.dict(os.environ, FINNHUB_API_KEY="test"):
                task = asyncio.create_task(self.feed.run())
                try:
                    await asyncio.wait_for(changed.wait(), 4)
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        asyncio.run(exercise())
        self.assertEqual([(n, m["type"], m["symbol"]) for n, m in sent], [
            (1, "subscribe", "AAA"), (1, "subscribe", "BBB"),
            (2, "subscribe", "AAA"), (2, "subscribe", "BBB"),
            (2, "unsubscribe", "AAA"), (2, "subscribe", "CCC"),
        ])
        self.assertFalse(self.feed.connected)

