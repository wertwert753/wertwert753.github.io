import gc
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

from tastytrade_client_orders import ClosingOnly, TastytradeClient
from trading_service import ET, TradingService, rank_reversals, reversal_priority


class TradingDayTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        # Release SQLite connection cycles before Windows removes the test database.
        self.addCleanup(gc.collect)
        self.service = TradingService(Path(directory.name) / "test.sqlite3")
        self.service.configure({"symbols": ["TEST"], "interval": "1m"})
        self.service.feed.connected = True
        self.now = datetime(2026, 11, 23, 9, 35, tzinfo=ET)  # Monday
        clock = self.enterContext(patch("trading_service.datetime", wraps=datetime))
        clock.now.side_effect = lambda tz: self.now.astimezone(tz)

    def refresh(self, index, prices):
        bars = pd.DataFrame({key: prices for key in ("Open", "High", "Low", "Close")}, index=index)
        bars["Volume"] = 1
        with (
            patch.object(self.service.feed, "frames", return_value={"TEST": bars}),
            patch.object(self.service.feed, "prices", side_effect=AssertionError("Unexpected live quote lookup")),
        ):
            return self.service.refresh()

    def test_last_completed_close_remains_available_without_fresh_prices(self):
        index = pd.date_range("2026-11-20 15:45", periods=12, freq="min", tz=ET)
        self.refresh(index, [10] * 11 + [12])
        self.assertEqual(self.service.market_prices["TEST"], 12)
        with patch.object(self.service.feed, "frames", return_value={}):
            self.service.refresh()
        self.assertEqual(self.service.market_prices["TEST"], 12)

    def test_no_reversal_has_no_latest_side_or_timestamp(self):
        index = pd.date_range(end=self.now, periods=12, freq="min")
        snapshot = self.refresh(index, [10] * len(index))
        row, = snapshot["signals"]
        self.assertIsNone(row["latest_signal"])
        self.assertIsNone(row["latest_signal_time"])
        self.assertEqual((row["signal"], row["priority"]), ("HOLD", 0))
        self.assertFalse(snapshot["simulator"]["trades"])

    def test_friday_reversal_is_ignored_until_monday_reversal_completes(self):
        friday = pd.date_range("2026-11-20 15:50", periods=10, freq="min", tz=ET)
        monday = pd.date_range("2026-11-23 09:30", periods=3, freq="min", tz=ET)
        index = friday.append(monday).tz_convert("UTC")
        prices = [10, 11, 12, 13, 14, 13, 12, 11, 10, 9, 9, 9, 10]
        self.now = self.now.replace(minute=32, second=30)
        before = self.refresh(index, prices)
        self.assertEqual(before["signals"][0]["latest_signal"], "SELL")
        self.assertEqual(before["signals"][0]["signal"], "HOLD")
        self.assertEqual(before["positions"], [])
        self.assertEqual(before["simulator"]["trades"], [])

        self.now = self.now.replace(minute=33)
        after = self.refresh(index, prices)
        self.assertEqual(after["signals"][0]["signal_time"], str(index[-1]))
        self.assertEqual(after["simulator"]["trades"][0]["action"], "SIM_OPEN_LONG")

    def test_four_reversal_tiers_use_latest_completed_same_day_signal(self):
        now = pd.Timestamp(self.now)
        signals = {s: {"signal": "SELL", "sentiment_priority": 100-i}
                   for i, s in enumerate("ABCD")}
        signals["E"] = {"signal": "HOLD"}
        def frames(symbols, seconds, days, cutoff):
            index = pd.date_range(end=now, periods=13, freq=pd.Timedelta(seconds=seconds))
            result = {}
            for i, symbol in enumerate("ABCD"):
                matches = seconds in (5, 15, 60)[:i]
                frame = pd.DataFrame(False, index=index, columns=["buy_signal", "sell_signal"])
                frame.iloc[-5, 1] = True
                frame.iloc[-3, 1 if matches else 0] = True
                frame.iloc[-1, 0 if matches else 1] = True  # Still open
                result[symbol] = frame
            return result
        with patch.object(self.service.feed, "frames", side_effect=frames) as reads, patch(
            "trading_service.crossover_signals", side_effect=lambda frame, **kw: frame
        ):
            rank_reversals(self.service.feed, signals, dict(self.service.settings, interval="1s"), now)
        self.assertEqual([call.args[1] for call in reads.call_args_list], [5, 15, 60])
        self.assertEqual([row["priority"] for row in signals.values()], [1, 2, 3, 4, 0])
        self.assertEqual(signals["D"]["aligned_intervals"], ["1s", "5s", "15s", "1m"])
        self.assertEqual(sorted(signals, key=lambda s: reversal_priority(signals[s]), reverse=True),
                         list("DCBAE"))

    def test_first_scan_each_day_uses_the_actual_same_day_reversal(self):
        friday = pd.date_range("2026-11-20 15:50", periods=10, freq="min")
        monday = pd.date_range("2026-11-23 09:30", periods=4, freq="min")
        index = friday.append(monday)
        prices = [10, 11, 12, 13, 14, 13, 12, 11, 10, 9, 9, 9, 10, 11]
        first = self.refresh(index, prices)["signals"][0]
        self.assertEqual((first["signal"], first["signal_time"]), ("BUY", str(monday[2])))
        self.assertEqual(self.refresh(index, prices)["signals"][0]["signal"], "HOLD")

        self.now = self.now.replace(day=24)
        tuesday = pd.date_range("2026-11-24 09:30", periods=4, freq="min")
        next_day = self.refresh(index.append(tuesday), prices + [11, 11, 10, 9])
        signal = next_day["signals"][0]
        self.assertEqual((signal["signal"], signal["signal_time"]), ("SELL", str(tuesday[2])))
        self.assertEqual(next_day["positions"], [])
        self.assertEqual(next_day["simulator"]["trades"][0]["action"], "SIM_CLOSE_LONG")

    def test_stop_triggers_at_threshold_without_a_signal(self):
        self.service.configure({"stop_loss": 0.25})
        signal = {"TEST": {"signal": "BUY", "signal_time": self.now.isoformat()}}
        self.service._simulator(self.service.settings, signal, {"TEST": 10})
        self.service.configure({"stop_loss": 1})
        self.service._simulator(self.service.settings, {}, {"TEST": 9.76})
        self.assertTrue(self.service._sim_positions(self.service.settings))
        self.service._simulator(self.service.settings, {}, {"TEST": 9.75})
        self.assertFalse(self.service._sim_positions(self.service.settings))

    def test_closing_only_dry_run_rejection(self):
        client = TastytradeClient("test", "test")
        client._access_token, client._expires_at = "test", float("inf")
        order = client.build_equity_order("TEST", "Buy to Open", 5, 10, stop_loss=0.25)
        response = Mock(ok=False, status_code=422)
        response.json.return_value = {"error": {"errors": [{"code": "closing_only"}]}}
        with patch("tastytrade_client_orders.requests.request", return_value=response) as request:
            with self.assertRaises(ClosingOnly):
                client.dry_run_order("TEST", order)
            request.assert_called_once()

    def test_protected_entry_preview_and_submit(self):
        client = TastytradeClient("test", "test")
        order = client.build_equity_order("TEST", "Buy to Open", 5, 10, stop_loss=0.25)
        entry, stop = order["trigger-order"], order["orders"][0]
        self.assertEqual(entry["order-type"], "Market")
        self.assertNotIn("price", entry)
        self.assertEqual((stop["order-type"], stop["stop-trigger"]), ("Stop", "9.75"))
        self.assertEqual(stop["legs"][0]["action"], "Sell to Close")
        self.assertEqual(stop["legs"][0]["quantity"], 5)
        with patch.object(client, "_request") as request, patch.object(client, "get_orders", return_value=[]):
            client.dry_run_order("TEST", order)
            client.submit_order("TEST", order, confirm_live=True, risk_reference_price=10)
            self.assertEqual([call.args[1] for call in request.call_args_list],
                             ["/accounts/TEST/complex-orders/dry-run", "/accounts/TEST/complex-orders"])
            self.assertTrue(all(call.kwargs["json_body"] == order for call in request.call_args_list))
            stop["legs"][0]["quantity"] = 6
            with self.assertRaises(ValueError):
                client.submit_order("TEST", order, confirm_live=True)
            self.assertEqual(request.call_count, 2)

    def test_fractional_stop_closes_filled_quantity_without_signal(self):
        broker = Mock()
        broker.build_equity_order.side_effect = TastytradeClient.build_equity_order
        broker.dry_run_order.return_value = {"data": {}}
        with patch.object(self.service.capital, "send") as send:
            self.service._execute_orders(self.service.settings, broker, "A", {},
                                         [{"symbol": "TEST", "quantity": 0.375, "average-open-price": 100}],
                                         [], {}, {"TEST": 99}, [], {})
            close = send.call_args.args[3]
            self.assertEqual(close["order-type"], "Market")
            self.assertEqual(close["legs"][0]["quantity"], 0.375)
            self.assertEqual(close["legs"][0]["action"], "Sell to Close")
            self.assertTrue(close["advanced-instructions"]["strict-position-effect-validation"])

    def test_fractional_entry_and_market_only_broker_routing(self):
        client = TastytradeClient("test", "test", base_url="https://api.tastyworks.com")
        order = client.build_equity_order("TEST", "Buy to Open", 0.25, 100, allow_fractional=True)
        self.assertEqual(client._order_route(order)[0], "orders")
        self.assertEqual((order["order-type"], order["value"]), ("Notional Market", "25.00"))
        self.assertNotIn("quantity", order["legs"][0])
        with self.assertRaises(ValueError):
            client._order_route(dict(order, **{"order-type": "Limit"}))

    def test_intraday_allocation_below_one_share(self):
        self.service.auto_enabled = True
        broker = Mock()
        broker.get_equity.return_value = {"data": {"is-fractional-quantity-eligible": True}}
        broker.build_equity_order.side_effect = TastytradeClient.build_equity_order
        broker.dry_run_order.return_value = {"data": {"fee-calculation": {"total-fees": 0}}}
        row = {"symbol": "TEST", "signal": "BUY", "signal_time": self.now.isoformat(),
               "close": 100, "priority": 1}
        frame = pd.DataFrame({"buy_signal": [True], "sell_signal": [False]}, index=[self.now])
        cfg = dict(self.service.settings, allocation_pct=2.5, max_portfolio_pct=100)
        warnings = []
        with patch.object(self.service.capital, "send") as send:
            self.service._execute_orders(cfg, broker, "A", {"cash-balance": 1000, "net-liquidating-value": 1000},
                                         [], [], {"TEST": row}, {"TEST": 100}, warnings, {"TEST": frame})
            self.assertTrue(send.called, warnings)
            order = send.call_args.args[3]
            self.assertEqual((order["order-type"], order["value"]), ("Notional Market", "25.00"))

    def test_close_edits_only_a_matching_working_stop(self):
        client = TastytradeClient("test", "test")
        stop = client.build_equity_order("TEST", "Buy to Open", 5, 10, stop_loss=0.25)["orders"][0]
        stop.update(id="123", status="Live")
        with patch.object(client, "_request") as request:
            with self.assertRaises(ValueError):
                client.close_via_stop("A", stop, "TEST", 4)
            request.assert_not_called()
            client.close_via_stop("A", stop, "TEST", 5)
            self.assertEqual(request.call_args.args, ("PATCH", "/accounts/A/orders/123"))
            self.assertEqual(request.call_args.kwargs["json_body"]["order-type"], "Market")

    def test_eod_closes_whole_shares_at_market(self):
        self.now = self.now.replace(hour=15, minute=46)
        client = Mock()
        client.build_equity_market_close.side_effect = TastytradeClient.build_equity_market_close
        client.dry_run_order.return_value = {"data": {}}
        with patch.object(self.service.feed, "order_price", return_value=(10, "test")):
            self.service._execute_orders(self.service.settings, client, "A", {},
                                         [{"symbol": "TEST", "quantity": 5}], [], {}, {"TEST": 10}, [], {})
        order = client.submit_order.call_args.args[1]
        self.assertEqual(order["order-type"], "Market")
        self.assertEqual(order["legs"][0]["action"], "Sell to Close")

    def test_execution_checks_signal_dates_before_long_and_short_entries(self):
        broker = Mock()
        broker.get_equity.return_value = {}
        broker.build_equity_order.side_effect = TastytradeClient.build_equity_order
        broker.submit_order.return_value = {"data": {}}
        broker.dry_run_order.return_value = {"data": {"fee-calculation": {"total-fees": 0}}}
        quote = self.enterContext(patch.object(self.service.feed, "order_price", return_value=(10, "Finnhub last trade")))
        self.service.auto_enabled = True
        balance = {"cash-balance": 1000, "net-liquidating-value": 1000}
        prices = {"TEST": 10}
        for side in ("BUY", "SELL"):
            quote.reset_mock()
            fresh = "2026-11-23 09:31:00"
            frame = pd.DataFrame({"buy_signal": [side == "BUY"], "sell_signal": [side == "SELL"]},
                                 index=pd.DatetimeIndex([fresh]))
            for stamp in ("2026-11-20 15:59:00", "2026-11-23T01:00:00+00:00", "", "invalid", fresh):
                with self.subTest(side=side, stamp=stamp):
                    row = {"symbol": "TEST", "signal": side, "signal_time": stamp,
                           "priority": 0, "sentiment": None, "close": 10}
                    signals = {"TEST": row}
                    self.service._simulator(self.service.settings, signals, prices)
                    self.service._execute_orders(self.service.settings, broker, "TEST", balance, [], [],
                                                 signals, prices, [], {"TEST": frame})
                    if stamp == fresh and side == "BUY":
                        position, = self.service._sim_positions(self.service.settings)
                        self.assertEqual(position["quantity"] > 0, side == "BUY")
                        broker.submit_order.assert_called_once()
                        self.assertEqual(broker.build_equity_order.call_args.args[1],
                                         "Buy to Open")
                    else:
                        if side == "SELL":
                            quote.assert_not_called()
                        self.assertEqual(self.service._sim_positions(self.service.settings), [])
                        broker.dry_run_order.assert_not_called()
                        broker.submit_order.assert_not_called()
            self.service.close_all_positions()
            broker.reset_mock()
