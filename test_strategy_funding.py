import copy
import gc
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient

from capital_book import CapitalBook
from longterm_live import broker_view, candidate, preview, submit
from longterm_dashboard import longterm_router
from stocktrader_longterm.data import Market, ROOT, Series, settings
from stocktrader_longterm.runner import inspect_account, paper
from tastytrade_client_orders import TastytradeClient, OrderRejected
from trading_service import TradingService, ET


class Broker:
    is_production = True
    build_equity_order = staticmethod(TastytradeClient.build_equity_order)

    def __init__(self):
        self.cash = self.equity = 10000.
        self.positions, self.orders = [], {}
        self.fee = 0.
        self.brackets = {}

    def get_balances(self, account):
        return {"data":{"net-liquidating-value":self.equity,"cash-balance":self.cash,"equity-buying-power":self.cash}}

    def get_positions(self, account):
        return self.positions

    def live_orders(self, account):
        return [o for o in self.orders.values() if o["status"] in ("Live","Partially Filled")]

    def order_by_id(self, account, order_id):
        for order in self.orders.values():
            if order["id"] == order_id:
                return order
        for parent_id in self.brackets:
            stop = self.find_order(account, parent_id + "-stop", "")
            if stop["id"] == order_id:
                return stop
        raise KeyError(order_id)

    def find_order(self, account, external, created):
        if external in self.orders:
            return self.orders[external]
        parent_id = external.removesuffix("-stop")
        if external.endswith("-stop") and parent_id in self.brackets:
            child = dict(self.brackets[parent_id]["orders"][0])
            parent = self.orders[parent_id]
            status = {"Filled": "Live", "Cancelled": "Cancelled"}.get(parent["status"], "Contingent")
            child.update(id=str(1000 + int(parent["id"])), status=status)
            return child

    def close_via_stop(self, account, stop, symbol, held, *, source, limit=None):
        updated = dict(stop, status="Live")
        updated["order-type"] = "Limit" if limit else "Market"
        self.orders[stop["external-identifier"]] = updated

    def dry_run_order(self, account, order):
        return {"data":{"fee-calculation":{"total-fees":self.fee}}}

    def submit_order(self, account, order, **kw):
        assert kw["confirm_live"]
        if "trigger-order" in order:
            entry = order["trigger-order"]
            self.brackets[entry["external-identifier"]] = copy.deepcopy(order)
            stop, = order["orders"]
            assert stop["legs"][0]["quantity"] == entry["legs"][0]["quantity"]
            order = entry
        o = dict(copy.deepcopy(order), id=str(len(self.orders)+1),status="Live")
        self.orders[o["external-identifier"]] = o
        return {"data":{"order":o}}


class FundingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = settings(ROOT/"config.json")
        cls.sample = Market(ROOT/"sample", cls.cfg)

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.addCleanup(gc.collect)
        self.path = Path(tmp)/"dashboard.db"
        self.svc = TradingService(self.path)
        self.b = Broker()
        self.svc.longterm_client, self.svc.longterm_account = self.b, "A"
        self.book = self.svc.capital
        self.book.configure("A", 20, self.view())
        self.day = date.today()-timedelta(days=1)
        while self.day.weekday()>=5:
            self.day -= timedelta(days=1)
        self.day = self.day.isoformat()
        self.market = copy.copy(self.sample)
        self.market.days = [d for d in self.sample.days if d < self.day][-251:] + [self.day]
        self.market.prices = dict(self.sample.prices, NVDA=Series([(self.day,(20.,20.))]))
        self.market.prices[self.cfg["benchmark"]] = Series((d,(100.,100.)) for d in self.market.days)
        self.market.meta = dict(self.sample.meta,live_eligible=True)
        self.enterContext(patch("longterm_live.rank", return_value=[
            SimpleNamespace(symbol="NVDA",sector="Technology",status="entry",total=90)]))

    def view(self):
        return broker_view(self.svc)

    def order(self):
        p = preview(self.svc, self.market, self.cfg, "NVDA")
        result = submit(self.svc, self.market, self.cfg, p["token"])
        return self.b.orders[result["external_id"]]

    def test_longterm_entry_uses_whole_shares_without_stop(self):
        entry = self.order()
        self.assertEqual(entry["order-type"], "Market")
        self.assertIsInstance(entry["legs"][0]["quantity"], int)
        self.assertFalse(self.b.brackets)
        client = TastytradeClient("test", "test", base_url="https://api.tastyworks.com")
        self.assertEqual(client._order_route(entry)[0], "orders")
        with self.assertRaises(ValueError):
            client._order_route(dict(entry, source="StockTrader/Daily"))
        with self.assertRaises(ValueError):
            client._order_route(dict(entry, source="StockTrader/2.0"))

    def test_longterm_fractional_fill_uses_actual_quantity_and_cost(self):
        self.market.prices["NVDA"] = Series([(self.day, (600., 600.))])
        self.b.get_equity = lambda symbol: {"data": {"is-fractional-quantity-eligible": True}}
        order = self.order()
        self.assertEqual((order["order-type"], order["value"]), ("Notional Market", "80.00"))
        order["status"] = "Filled"
        order["legs"][0]["fills"] = [{"quantity": 0.125, "fill-price": 640}]
        self.b.positions = [{"symbol": "NVDA", "quantity": 0.125, "mark": 640}]
        self.b.cash -= 80
        view = self.view()
        self.assertEqual(view["owned"], {"NVDA": 0.125})
        self.assertEqual(view["ledger_cash"], 1920)
        self.assertFalse(view["blocked"])

    def test_midweek_order_uses_latest_daily_signal_and_limit_price(self):
        self.market.days = ["2024-05-03", "2024-05-06", "2024-05-07"]
        self.market.prices["NVDA"] = Series([("2024-05-06", (20, 20)), ("2024-05-07", (22, 22))])
        proposal = candidate(self.svc, self.market, self.cfg, "NVDA", self.view(),
                             now=datetime(2024, 5, 7, 17, tzinfo=ET))
        self.assertEqual((proposal["signal_date"], proposal["price"]), ("2024-05-07", 22))

    def test_cash_is_partitioned_and_preview_is_one_use(self):
        v = self.view()
        self.assertEqual((v["longterm_available"], v["intraday_available"]), (2000,8000))
        p = preview(self.svc,self.market,self.cfg,"NVDA")
        with self.assertRaises(ValueError):
            submit(self.svc,self.market,self.cfg,"invalid-preview-token")
        self.assertFalse(self.b.orders)
        submit(self.svc,self.market,self.cfg,p["token"])
        with self.assertRaises(ValueError):
            submit(self.svc,self.market,self.cfg,p["token"])
        self.assertEqual(len(self.b.orders),1)
        self.assertEqual(self.view()["reserved"],80.)
        self.assertIn("NVDA",self.view()["protected"])

    def test_partial_fill_restart_and_loss_do_not_refill_longterm_with_intraday_cash(self):
        o = self.order()
        o["status"]="Partially Filled"
        o["legs"][0]["fills"]=[{"quantity":2,"fill-price":19}]
        self.b.cash = 9962
        self.b.positions=[{"symbol":"NVDA","quantity":2,"mark":19}]
        self.svc.capital=CapitalBook(self.path)
        self.assertEqual(self.view()["owned"],{"NVDA":2})
        self.assertEqual(self.view()["reserved"],40)
        o["status"]="Cancelled"
        self.assertEqual(self.view()["reserved"],0)
        self.b.positions[0]["mark"]=10
        self.b.equity=9982
        v = self.view()
        self.assertEqual(v["limit"],1982)
        self.assertEqual(v["ledger_cash"],1962)
        self.assertEqual(v["intraday_limit"],8000)
        self.book.configure("A",20,v)
        self.assertEqual(self.view()["ledger_cash"],1962)

    def test_timeout_holds_symbol_and_cash_across_restarts(self):
        p = preview(self.svc,self.market,self.cfg,"NVDA")
        with patch.object(self.b,"submit_order",side_effect=TimeoutError), self.assertRaises(TimeoutError):
            submit(self.svc,self.market,self.cfg,p["token"])
        self.svc.capital=CapitalBook(self.path)
        v=self.view()
        self.assertEqual(v["reserved"],80)
        self.assertEqual(v["owned"],{})
        with self.assertRaisesRegex(ValueError,"reconcile"):
            preview(self.svc,self.market,self.cfg,"NVDA")

    def test_production_rejects_demo_outside_funds_and_other_strategys_stock(self):
        with self.assertRaisesRegex(ValueError,"actual historical"):
            preview(self.svc,self.sample,self.cfg,"NVDA")
        with self.assertRaises(ValueError):
            self.book.configure("A",100,self.view())
        self.b.cash=2020
        with self.assertRaisesRegex(ValueError,"Insufficient"):
            self.book.configure("A",50,self.view())
        self.b.positions=[{"symbol":"NVDA","quantity":2,"mark":20}]
        with self.assertRaisesRegex(ValueError,"another strategy"):
            preview(self.svc,self.market,self.cfg,"NVDA")

    def test_intraday_refresh_excludes_longterm_shares_orders_and_cash(self):
        o=self.order()
        o["status"]="Filled"
        o["legs"][0]["fills"] = [{"quantity": 4, "fill-price": 20}]
        self.b.positions=[{"symbol":"NVDA","quantity":4,"mark":20}]
        self.b.cash=9920
        self.b.get_orders=lambda account: list(self.b.orders.values())
        self.svc.settings["environment"]="Production"
        self.svc.client,self.svc.environment,self.svc.account_number=self.b,"Production","A"
        with patch.object(self.svc,"_execute_orders") as execution:
            state=self.svc.refresh()
        cfg, _, _, _, positions, orders, signals, *_=execution.call_args.args
        self.assertEqual(cfg["intraday_available"],8000)
        self.assertFalse(positions or orders)
        self.assertNotIn("NVDA",signals)
        self.assertFalse(state["positions"])
        self.assertEqual((state["cash"],state["net_liquidation_value"]),(8000,8000))

    def test_confirmed_rejection_releases_all_funds(self):
        p=preview(self.svc,self.market,self.cfg,"NVDA")
        with patch.object(self.b,"submit_order",side_effect=OrderRejected("rejected")), self.assertRaises(OrderRejected):
            submit(self.svc,self.market,self.cfg,p["token"])
        v=self.view()
        self.assertEqual(v["reserved"],0)
        self.assertEqual(v["longterm_available"],2000)
        self.assertFalse(v["protected"])

    def test_rotation_uses_confirmed_stock_proceeds_and_longterm_budget(self):
        stock = self.order()
        stock["status"] = "Filled"
        stock["legs"][0]["fills"] = [{"quantity":4, "fill-price":20}]
        self.b.positions = [{"symbol":"NVDA","quantity":4,"mark":20}]
        self.b.cash = 9920
        days = self.sample.days[:252]
        benchmark = self.cfg["benchmark"]
        self.market.prices[benchmark] = Series([(d,(100,100)) for d in days]+[(self.day,(79,79))])
        self.market.prices["SGOV"] = Series([(self.day,(100,100))])
        app = FastAPI()
        app.include_router(longterm_router(lambda: True, self.svc))
        with TestClient(app) as api, patch("longterm_dashboard.model_inputs",return_value=(self.market,self.cfg)):
            response = api.post("/api/longterm/production/rotation")
            response.raise_for_status()
            sale = response.json()
        self.assertEqual(len(self.b.orders), 1)
        self.assertEqual((sale["symbol"],sale["action"],sale["quantity"]),("NVDA","Sell to Close",4))
        result = submit(self.svc,self.market,self.cfg,sale["token"])
        with self.assertRaises(ValueError):
            preview(self.svc,self.market,self.cfg,"SGOV")
        self.b.orders[result["external_id"]]["status"]="Filled"
        self.b.orders[result["external_id"]]["legs"][0]["fills"] = [{"quantity":4, "fill-price":20}]
        self.b.cash=10000
        self.b.positions=[]
        bond=preview(self.svc,self.market,self.cfg)
        self.assertEqual((bond["symbol"],bond["action"],bond["notional"]),("SGOV","Buy to Open",1800.))
        result=submit(self.svc,self.market,self.cfg,bond["token"])
        self.assertEqual(self.view()["reserved"],1800)
        self.assertEqual(self.view()["intraday_available"],8000)
        self.b.orders[result["external_id"]]["status"]="Filled"
        self.b.positions=[{"symbol":"SGOV","quantity":18,"mark":100}]
        self.b.orders[result["external_id"]]["legs"][0]["fills"] = [{"quantity":18, "fill-price":100}]
        self.b.cash=8200
        self.market.prices[benchmark]=Series([(d,(100,100)) for d in days]+[(self.day,(101,101))])
        exit_order=preview(self.svc,self.market,self.cfg)
        self.assertEqual((exit_order["symbol"],exit_order["action"]),("SGOV","Sell to Close"))

    def test_cap_reduction_and_confirmed_sale_return_only_longterm_cash(self):
        order=self.order()
        order["status"]="Filled"
        order["legs"][0]["fills"] = [{"quantity":4, "fill-price":20}]
        self.b.positions=[{"symbol":"NVDA","quantity":4,"mark":20}]
        self.b.cash=9920
        self.book.configure("A",0,self.view())
        sale=self.order()
        self.assertEqual(sale["legs"][0]["action"],"Sell to Close")
        self.assertEqual(sale["legs"][0]["quantity"],4)
        sale["status"]="Filled"
        sale["legs"][0]["fills"] = [{"quantity":4, "fill-price":20}]
        self.assertTrue(self.view()["blocked"])
        self.b.positions=[]
        self.b.cash=10000
        self.assertEqual(self.view()["ledger_cash"],80)
        self.book.configure("A",0,self.view())
        self.assertEqual(self.view()["intraday_available"],10000)

    def test_paper_reset_and_live_settings_are_independent(self):
        path=self.path.with_name("paper.sqlite3")
        paper(self.sample,self.cfg,"2024-05-01","2024-05-08",path)
        before=inspect_account(path)
        self.svc.set_virtual_equity(1234)
        self.assertEqual(inspect_account(path),before)
        self.assertEqual(self.view()["ledger_cash"],2000)
        self.assertEqual(self.svc.settings["environment"],"Sandbox")
        self.assertIsNone(self.svc.client)

    def test_app_routes_preview_and_submit_preserve_intraday_sandbox(self):
        local = True
        app = FastAPI()
        app.include_router(longterm_router(lambda: local,self.svc))
        with TestClient(app) as api, patch.object(self.svc,"broker_connection",return_value=(self.b,"A",[])), \
                patch("longterm_dashboard.model_inputs",return_value=(self.market,self.cfg)):
            prefix="/api/longterm/production/"
            connected=api.post(prefix+"connect").json()
            self.assertEqual(connected["cash"],2000)
            self.assertEqual(api.post(prefix+"allocation",json={"account":"A","percent":10}).json()["cash"],1000)
            p=api.post(prefix+"preview",json={"symbol":"NVDA"}).json()
            self.assertEqual(p["quantity"],2)
            local=False
            result=api.post(prefix+"submit",json={"token":p["token"]})
            self.assertEqual(result.status_code,403)
            local=True
            api.post(prefix+"submit",json={"token":p["token"]}).raise_for_status()
            self.assertEqual(api.get(prefix+"state").json()["reserved"],40)
        self.assertEqual(self.svc.settings["environment"],"Sandbox")
        self.assertIsNone(self.svc.client)

    def test_entry_and_stop_fill_between_refreshes(self):
        book = self.svc.capital
        bracket = self.b.build_equity_order("ABC", "Buy to Open", 3, 10, stop_loss=0.25)
        entry = bracket["trigger-order"]
        book.record("A", "intraday", entry, 3, 30)
        for order, price in ((entry, 10), (bracket["orders"][0], 9.70)):
            order.update(id=str(len(self.b.orders) + 1), status="Filled")
            order["legs"][0]["fills"] = [{"quantity": 3, "fill-price": price}]
            self.b.orders[order["external-identifier"]] = order
        self.assertFalse(self.view()["pending"])

    def test_same_cycle_intraday_orders_share_remaining_cash(self):
        self.svc.auto_enabled=True
        now=datetime(2026,11,24,11,0,tzinfo=ET)
        signals={s:dict(symbol=s, signal=side, signal_time=now.isoformat(), priority=1, close=10)
                 for s,side in [("AA","BUY"),("BB","SELL"),("CC","BUY")]}
        cfg=dict(self.svc.settings, intraday_available=80., strategy_equity=8000.,
                 max_order_notional=50, allocation_pct=20, max_portfolio_pct=100)
        with patch("trading_service.datetime",wraps=datetime) as clock, \
                patch("trading_service.get_last_signal",return_value=("BUY",0)), \
                patch.object(self.svc.feed,"order_price",return_value=(10.,"test")):
            clock.now.side_effect=lambda zone: now.astimezone(zone)
            self.svc._execute_orders(cfg,self.b,"A",self.b.get_balances("A")["data"],[],[],signals,
                                     {s:10. for s in signals},[],dict.fromkeys(signals,object()))
        self.assertEqual([o["legs"][0]["quantity"] for o in self.b.orders.values()],[5,3])
        self.assertEqual(self.view()["ledger_cash"],2000)

