"""Daily news strategy in the shared production account. All mutations use CapitalBook.guard."""
import json
import math
from contextlib import closing
from datetime import datetime, timedelta
import sqlite3

from capital_book import amount, body
from daily_simulator import EASTERN, session
from tastytrade_client_orders import allocation_quantity


class DailyProduction:
    def __init__(self, service, paper):
        self.service, self.paper = service, paper
        self.book = service.capital
        self.client = self.account = None
        self.started = False
        self.state = {"connected": False}
        self.error = ""

    def connect(self, expected=None):
        if expected is None:
            with closing(sqlite3.connect(self.book.path)) as db:
                reserved = db.execute("SELECT account FROM daily_live_config WHERE budget>0").fetchone()
            expected = reserved[0] if reserved else None
        client, account, _ = self.service.broker_connection("Production")
        if not client.is_production or (expected and expected != account):
            raise ValueError("The production account differs from the account holding the daily reserve.")
        self.client, self.account = client, account

    def view(self):
        c, a = self.client, self.account
        return self.book.snapshot(c, a, c.get_balances(a)["data"], c.get_positions(a), c.live_orders(a))

    def control(self, action, account, reserve, confirmation):
        with self.book.guard():
            if action == "connect":
                self.connect()
            elif not self.client or account != self.account:
                raise ValueError("Connect the production account before changing its daily reserve.")
            if action == "pause":
                with closing(sqlite3.connect(self.book.path)) as db, db:
                    db.execute("UPDATE daily_live_config SET armed=0 WHERE account=?", (account,))
                self.state = {**self.state, "armed": False}
                return self.state
            v = self.view()
            if action in {"reserve", "arm"}:
                with closing(sqlite3.connect(self.book.path)) as db, db:
                    if action == "reserve":
                        target = amount(reserve)
                        if target < 0 or target != round(target,2):
                            raise ValueError("Enter a nonnegative dollar reserve in cents.")
                        if v["daily_owned"] or any(r["strategy"]=="daily" for r in v["pending"]):
                            raise ValueError("Wait for daily positions and orders to clear before resizing.")
                        delta = target - v["daily_cash"]
                        if delta > 0 and (v["blocked"] or delta > v["unassigned_cash"]):
                            raise ValueError("The requested reserve exceeds reconciled, unassigned cash.")
                        db.execute("""INSERT INTO daily_live_config VALUES(?,?,?,0) ON CONFLICT(account)
                                   DO UPDATE SET budget=excluded.budget,funding=funding+excluded.funding""",
                                   (account,target,delta))
                        db.execute("UPDATE daily_live_config SET armed=? WHERE account=?", (target > 0, account))
                    else:
                        if action == "arm" and (confirmation != "ENABLE DAILY LIVE" or v["daily_budget"] <= 0 or v["blocked"]):
                            raise ValueError("Set a funded reserve and confirm ENABLE DAILY LIVE before enabling orders.")
                        db.execute("UPDATE daily_live_config SET armed=? WHERE account=?",(action=="arm",account))
                v = self.view()
            elif action != "connect":
                raise ValueError("Unknown daily production control.")
            self.publish(v, datetime.now(EASTERN))
            self.error = ""
            return self.state

    def run(self):
        now = datetime.now(EASTERN)
        with self.book.guard():
            if self.client is None:
                self.connect()
            v = self.view()
            if not self.started and v["daily_budget"] > 0 and not v["daily_armed"]:
                with closing(sqlite3.connect(self.book.path)) as db, db:
                    db.execute("UPDATE daily_live_config SET armed=1 WHERE account=?", (self.account,))
                v = self.view()
            self.started = True
            self.publish(v,now)
            self.error = ""
            self.trade(v, now)

    def trade(self, v, now):
        day = now.date().isoformat()
        bounds = session(now.date())
        if not bounds or not bounds[0] <= now < bounds[1]:
            return
        pending = [r for r in v["pending"] if r["strategy"]=="daily"]
        buy_window = now < bounds[0]+timedelta(minutes=30)
        for r in pending:
            if r["action"].endswith("to Open") and (not buy_window or not v["daily_armed"]) and r["broker_id"] and r["status"] not in {"pending cancel","cancel requested","filled"}:
                try:
                    record = self.client.order_by_id(self.account, r["broker_id"])
                    self.client.cancel_working_order(self.account, body(record))
                except Exception as exc:
                    self.error = f"{r['symbol']} cancellation: {exc}"
        # Always manage previously opened positions, even while new entries are paused.
        for symbol, qty in v["daily_owned"].items():
            entry = next(r for r in reversed(v["daily_rows"]) if r["symbol"]==symbol and r["action"].endswith("to Open") and r["filled"])
            overnight = datetime.fromisoformat(entry["created"]).astimezone(EASTERN).date() < now.date()
            mark = v["marks"].get(symbol, 0)
            stop_hit = qty > 0 and 0 < mark <= 0.9 * entry["fill_value"] / entry["filled"]
            if (stop_hit or now >= bounds[1]-timedelta(minutes=5) or overnight) and symbol not in v["pending_symbols"]:
                if qty and qty == v["broker_held"].get(symbol):
                    stops = v.get("stops", {}).get(symbol, [])
                    if stops:
                        try:
                            stop, = stops
                            self.client.close_via_stop(self.account, stop, symbol, qty, source="StockTrader/DailyStop")
                        except Exception as exc:
                            self.error = f"{symbol} close: {exc}"
                        continue
                    action = "Sell to Close" if qty > 0 else "Buy to Close"
                    order = self.client.build_equity_order(symbol,action,abs(qty),mark,source="StockTrader/Daily",
                                                           allow_fractional=not float(qty).is_integer())
                    order["advanced-instructions"] = {"strict-position-effect-validation":True}
                    try:
                        self.submit(order,abs(qty),v["marks"][symbol],0)
                    except Exception as exc:
                        self.error = f"{symbol} close: {exc}"
        if now >= bounds[1]-timedelta(minutes=5):
            return
        if not (buy_window and v["daily_armed"] and v["daily_available"] > 0):
            return
        with closing(self.paper.connect()) as db:
            run = db.execute("SELECT ready,ranks FROM daily_research WHERE day=?",(day,)).fetchone()
        if not run:
            return
        ranks = [r for r in json.loads(run["ranks"]) if r["score"] > 0]
        attempted = {r["symbol"] for r in v["daily_rows"] if datetime.fromisoformat(r["created"]).astimezone(EASTERN).date()==now.date() and r["action"].endswith("to Open")}
        for rank in ranks:
            s = rank["symbol"]
            if s in attempted or s in v["occupied"] or s in v["pending_symbols"] or s in v["protected"]:
                continue
            try:
                tick = self.paper.fetch_quote(s)
            except Exception as exc:
                self.error = f"{s} quote: {exc}"
                continue
            current = datetime.now(EASTERN)
            if current >= bounds[0]+timedelta(minutes=30):
                return
            if not tick or tick[0] < max(bounds[0].timestamp(),run["ready"]) or not 0 <= current.timestamp()-tick[0] <= 60:
                continue
            price = round(tick[1],2)
            if not math.isfinite(price) or price<=0:
                continue
            budget = min(v["daily_available"],v["daily_budget"]/len(ranks))
            qty = allocation_quantity(budget, price)
            if qty:
                try:
                    fractional = qty < 1
                    if fractional and (budget < 5 or not self.client.get_equity(s)["data"].get("is-fractional-quantity-eligible")):
                        continue
                    order = self.client.build_equity_order(s,"Buy to Open",qty,price,stop_loss=None if fractional else price / 10,
                                                           source="StockTrader/Daily", allow_fractional=fractional)
                    self.submit(order,qty,price,budget)
                except ValueError as exc:
                    self.error = f"{s}: {exc}"
                    continue
                return

    def submit(self,order,qty,price,budget):
        preview = self.client.dry_run_order(self.account,order)["data"]
        if preview.get("errors") or preview.get("warnings"):
            raise ValueError(f"Daily broker preview blocked: {preview.get('errors') or preview.get('warnings')}")
        cost = float(order.get("value", qty*price))
        fee = abs(amount((preview.get("fee-calculation") or {}).get("total-fees",0)))
        if budget and cost+fee > budget:
            raise ValueError("Order plus fees exceeds its daily allocation.")
        self.book.send(self.client,self.account,"daily",order,qty,cost+fee,
                       confirm_live=True,risk_reference_price=price,max_order_notional=cost)

    def publish(self,v,now):
        day = now.date().isoformat()
        pos = {}
        for r in v["daily_rows"]:
            if r["filled"] and datetime.fromisoformat(r["created"]).astimezone(EASTERN).date()==now.date() and r["action"].endswith("to Open"):
                pos[r["symbol"]] = r
        rows = []
        for s in sorted(set(pos)|set(v["daily_owned"])):
            opening = pos.get(s) or next(r for r in reversed(v["daily_rows"]) if r["symbol"]==s and r["action"].endswith("to Open") and r["filled"])
            entry = opening["fill_value"]/opening["filled"]
            direction = 1 if opening["action"] == "Buy to Open" else -1
            closes = [r for r in v["daily_rows"] if r["symbol"]==s and r["action"].endswith("to Close") and r["created"]>=opening["created"] and r["filled"]]
            qty = v["daily_owned"].get(s,0)
            realized = direction * sum(r["fill_value"]-entry*r["filled"] for r in closes)
            mark = v["marks"].get(s) if qty else closes[-1]["fill_value"]/closes[-1]["filled"] if closes else entry
            pnl = realized+qty*(mark-entry) if mark is not None else None
            rows.append(dict(symbol=s,side="Long" if direction > 0 else "Short",shares=qty,entry=entry,mark=mark,pnl=pnl,closed=not qty))
        with closing(self.paper.connect()) as db:
            run = db.execute("SELECT ranks,note FROM daily_research WHERE day=?",(day,)).fetchone()
        with closing(sqlite3.connect(self.book.path)) as db,db:
            if v["daily_budget"] and not v["blocked"]:
                db.execute("INSERT OR REPLACE INTO daily_live_equity VALUES(?,?,?)",(self.account,int(now.timestamp())//60,v["daily_equity"]))
            history = [dict(time=datetime.fromtimestamp(t*60,EASTERN).strftime("%Y-%m-%d %H:%M:%S"),value=value)
                       for t,value in db.execute("SELECT minute,value FROM daily_live_equity WHERE account=? ORDER BY minute",(self.account,))]
        self.state = dict(connected=True, account=self.account, budget=v["daily_budget"], armed=v["daily_armed"],
                          available=v["daily_available"], equity=v["daily_equity"], positions=rows, equity_history=history,
                          pending=[dict(symbol=r["symbol"],action=r["action"],status=r["status"]) for r in v["pending"] if r["strategy"]=="daily"],
                          coverage=run["note"] if run else "No completed morning research for this session.",
                          research=[r for r in json.loads(run["ranks"]) if r["symbol"] in pos] if run else [])
