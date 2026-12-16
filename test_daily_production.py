from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from capital_book import CapitalBook
from daily_production import DailyProduction
from daily_simulator import DailySimulator, EASTERN
from tastytrade_client_orders import TastytradeClient
from test_strategy_funding import Broker


class DailyProductionTests(unittest.TestCase):
    def test_broker_rejects_short_entries_before_network_access(self):
        client = TastytradeClient("unused", "unused")
        with patch.object(client, "_request") as request:
            with self.assertRaises(ValueError):
                client.build_equity_order("ABC", "Sell to Open", 1, 10)
            order = client.build_equity_order("ABC", "Buy to Open", 1, 10)
            order["legs"][0]["action"] = "Sell to Open"
            with self.assertRaises(ValueError):
                client.dry_run_order("A", order)
            with self.assertRaises(ValueError):
                client.submit_order("A", order, confirm_live=True)
            request.assert_not_called()

    def test_shared_reserve_confirmation_fill_and_paused_exit(self):
        self.check_trade(short=False)

    def test_cached_negative_score_cannot_open_short(self):
        self.check_trade(short=True)

    def test_daily_local_stop_uses_fill_price_while_paused(self):
        self.check_trade(short=False, stop_exit=True)

    def check_trade(self, short, stop_exit=False):
        path = Path(self.enterContext(TemporaryDirectory()))
        broker = Broker()
        broker.build_equity_market_close = TastytradeClient.build_equity_market_close
        broker.get_equity = lambda symbol: {"data":{"lendability":"Easy To Borrow"}}
        book = CapitalBook(path / "shared.db")
        paper = DailySimulator(path / "paper.db")
        service = SimpleNamespace(capital=book, broker_connection=lambda env: (broker, "A", []))
        live = DailyProduction(service, paper)
        self.assertFalse(live.control("connect", None, None, "")["armed"])
        book.configure("A", 20, live.view())
        with self.assertRaises(ValueError):
            live.control("reserve", "A", 8500, "")
        live.control("reserve", "A", 500, "")
        self.assertEqual(live.view()["intraday_available"], 7500)
        self.assertEqual(live.view()["longterm_available"], 2000)
        with self.assertRaises(ValueError):
            live.control("arm", "A", None, "")
        now = datetime(2026,12,3,9,34,tzinfo=EASTERN)
        with closing(paper.connect()) as db, db:
            db.execute("INSERT INTO daily_research VALUES (?,?,?,?)",
                       ("2026-12-03",now.timestamp()-200,json.dumps([{"symbol":"ABC","score":-60 if short else 60,"articles":[]}]),"ok"))
        with patch("daily_production.datetime", wraps=datetime) as clock, patch.object(paper, "fetch_quote", return_value=(now.timestamp(), 49)):
            clock.now.return_value = now
            with patch("capital_book.datetime", wraps=datetime) as ledger_clock:
                ledger_clock.now.return_value = now
                self.assertTrue(live.view()["daily_armed"])
                live.trade(live.view(),now)
                live.trade(live.view(),now)
        if short:
            self.assertFalse(broker.orders)
            return
        order, = broker.orders.values()
        stop = broker.brackets[order["external-identifier"]]["orders"][0]
        self.assertEqual(stop["stop-trigger"], "44.10")
        self.assertEqual(stop["source"], "StockTrader/DailyStop")
        self.assertEqual(order["legs"][0]["quantity"],10)
        self.assertEqual(order["legs"][0]["action"],"Buy to Open")
        order["status"] = "Filled"
        order["legs"][0]["fills"] = [{"quantity":10,"fill-price":48}]
        broker.positions = [{"symbol":"ABC","quantity":10,"mark":49, "quantity-direction":"Long"}]
        broker.cash += -480
        live.control("pause","A",None,"")
        v = live.view()
        self.assertTrue("ABC" in v["protected"])
        self.assertEqual(v["daily_cash"],20)
        self.assertEqual(v["daily_equity"],510)
        self.assertEqual(v["daily_available"],10)
        live.publish(v,now)
        self.assertEqual(live.state["positions"][0]["pnl"], 10)
        if stop_exit:
            broker.positions[0]["mark"] = 43.21
            live.trade(live.view(), now)
            self.assertEqual(len(broker.orders), 1)
            broker.positions[0]["mark"] = 43.20
            live.trade(live.view(), now)
        else:
            live.trade(v, now.replace(hour=15,minute=56))
        self.assertEqual(list(broker.orders.values())[-1]["legs"][0]["action"],"Sell to Close")
        cover = list(broker.orders.values())[-1]
        cover["status"] = "Filled"
        cover["legs"][0]["fills"] = [{"quantity":10,"fill-price":45}]
        broker.positions = []
        settled = live.view()
        self.assertFalse(settled["daily_owned"])
        self.assertEqual(settled["daily_equity"], 470)
        self.assertEqual(paper.snapshot()["equity"],500)
