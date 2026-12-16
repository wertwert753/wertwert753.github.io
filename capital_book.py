"""Account-scoped capital partitions and durable broker intent reconciliation."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
import sqlite3
from tastytrade_client_orders import OrderRejected

FINAL = {"filled", "rejected", "cancelled", "canceled", "expired", "removed", "partially removed", "replaced"}
SOURCE = "StockTrader/LongTerm"


def amount(value):
    try:
        n = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("Broker supplied a missing or invalid amount.") from exc
    if not isfinite(n):
        raise ValueError("Broker supplied a non-finite amount.")
    return n


def body(obj):
    return obj.get("data", obj).get("order", obj.get("data", obj))


def symbols(order):
    return {leg["symbol"] for leg in order.get("legs", []) if leg.get("symbol")}


class CapitalBook:
    def __init__(self, path):
        self.path = Path(path)
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS strategy_allocation(account TEXT PRIMARY KEY, pct REAL NOT NULL, funding REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS daily_live_config(account TEXT PRIMARY KEY, budget REAL NOT NULL,
                    funding REAL NOT NULL, armed INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS daily_live_equity(account TEXT, minute INTEGER, value REAL NOT NULL,
                    PRIMARY KEY(account,minute));
                CREATE TABLE IF NOT EXISTS strategy_intent(
                    external TEXT PRIMARY KEY, account TEXT NOT NULL, strategy TEXT NOT NULL, symbol TEXT NOT NULL,
                    action TEXT NOT NULL, qty REAL NOT NULL, notional REAL NOT NULL, created TEXT NOT NULL,
                    broker_id TEXT, filled REAL NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'Unconfirmed',
                    settled INTEGER NOT NULL DEFAULT 0, fill_value REAL NOT NULL DEFAULT 0, fees REAL NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS strategy_account ON strategy_intent(account,settled);
            """)

    @contextmanager
    def guard(self):
        # Separate lock file allows the intent to commit BEFORE the broker request, even on a crash.
        with closing(sqlite3.connect(self.path.with_suffix(".broker-lock.sqlite3"), timeout=60)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            try:
                yield
            finally:
                lock.rollback()

    def percent(self, account):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT pct FROM strategy_allocation WHERE account=?", (account,)).fetchone()
        return row[0] if row else 0.

    def configure(self, account, pct, view):
        pct = amount(pct)
        if not 0 <= pct < 100:
            raise ValueError("Long-term allocation must be at least zero and less than 100%.")
        with closing(sqlite3.connect(self.path)) as db, db:
            change = (pct - view["pct"]) * view["net_equity"] / 100
            if change <= 0:
                # Applying a lower cap again can return cash freed by later sales.
                excess = view["ledger_cash"] + view["invested"] - pct*view["net_equity"]/100
                change = min(change, -max(0., excess))
            if change > view["unassigned_cash"] + 1e-8:
                raise ValueError("Insufficient uncommitted broker cash for this allocation increase.")
            change = max(change, -max(0., view["ledger_cash"]-view["reserved"]))
            db.execute("""INSERT INTO strategy_allocation VALUES (?,?,?)
                       ON CONFLICT(account) DO UPDATE SET pct=excluded.pct,funding=funding+excluded.funding""",
                       (account,pct,change))

    def enabled(self, account):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("""SELECT 1 FROM strategy_allocation WHERE account=? UNION ALL
                    SELECT 1 FROM daily_live_config WHERE account=? AND budget>0""", (account,account)).fetchone() is not None

    def has_pending_intraday_order(self, account):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM strategy_intent WHERE account=? AND strategy IN ('manual_close','intraday') AND settled=0 LIMIT 1",
                              (account,)).fetchone() is not None

    def record(self, account, strategy, order, qty, notional, reference_price=None):
        entry = order.get("trigger-order", order)
        leg = entry["legs"][0]
        with closing(sqlite3.connect(self.path)) as db, db:
            reference = entry.get("price", reference_price)
            fees = max(0., notional - float(entry.get("value", qty*float(reference)))) if strategy in {"longterm","daily"} and reference else 0.
            db.execute("""INSERT INTO strategy_intent(external,account,strategy,symbol,action,qty,notional,created,fees)
                          VALUES (?,?,?,?,?,?,?,?,?)""",
                       (entry["external-identifier"], account, strategy, leg["symbol"], leg["action"], qty,
                        notional, datetime.now(timezone.utc).isoformat(), fees))

            if "trigger-order" in order and strategy in {"daily", "longterm"}:
                stop = order["orders"][0]
                db.execute("""INSERT INTO strategy_intent(external,account,strategy,symbol,action,qty,notional,created)
                              VALUES(?,?,?,?,?,?,?,?)""",
                           (stop["external-identifier"], account, strategy, leg["symbol"], "Sell to Close", qty,
                            0., datetime.now(timezone.utc).isoformat()))

    def send(self, client, account, strategy, order, qty, reserve, **options):
        entry = order.get("trigger-order", order)
        self.record(account, strategy, order, qty, reserve, options.get("risk_reference_price"))
        try:
            result = client.submit_order(account, order, **options)
        except OrderRejected:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE strategy_intent SET status='rejected',settled=1 WHERE external IN (?,?)",
                           (entry["external-identifier"], entry["external-identifier"] + "-stop"))
            raise
        result = body(result)
        if "trigger-order" in order:
            complex_order = result.get("complex-order", {})
            for child in complex_order.get("orders", []):
                if (child.get("id") is not None and
                        child.get("external-identifier") == entry["external-identifier"] + "-stop"):
                    with closing(sqlite3.connect(self.path)) as db, db:
                        db.execute("UPDATE strategy_intent SET broker_id=? WHERE account=? AND external=?",
                                   (str(child["id"]), account, child["external-identifier"]))
            result = complex_order.get("trigger-order", {})
        if result.get("id") is not None:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE strategy_intent SET broker_id=? WHERE external=?",
                           (str(result["id"]), entry["external-identifier"]))

    def snapshot(self, client, account, balances, positions, orders):
        pct = self.percent(account)
        nlv = max(0., amount(balances["net-liquidating-value"]))
        cash = max(0., amount(balances["cash-balance"]))
        bp = max(0., amount(balances["equity-buying-power"]))
        history = {o.get("external-identifier"): o for o in map(body, orders)}
        held, marks, occupied = {}, {}, set()
        unknown_value = False
        gross = 0.
        for p in positions:
            qty = amount(p["quantity"])
            if not qty:
                continue
            s = p["symbol"]
            occupied.add(p.get("underlying-symbol") or s)
            mark = amount(p.get("mark") or p.get("mark-price") or 0)
            unknown_value |= mark <= 0
            gross += abs(qty) * mark * amount(p.get("multiplier") or 1)
            if p.get("instrument-type", "Equity") == "Equity":
                held[s] = -qty if p.get("quantity-direction") == "Short" else qty
                marks[s] = mark
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            pending = db.execute("SELECT * FROM strategy_intent WHERE account=? AND settled=0", (account,)).fetchall()
            terminal = []
            stops = {}
            active_stop_ids = set()
            for r in pending:
                o = history.get(r["external"])
                if not o:
                    if r["broker_id"]:
                        o = body(client.order_by_id(account, r["broker_id"]))
                    else:
                        o = client.find_order(account, r["external"], r["created"])
                if not o:
                    continue  # An ambiguous submission continues reserving funds and ownership.
                if o.get("status", "").lower() == "replaced" and r["external"].endswith("-stop"):
                    replacement = o.get("replacing-order-id")
                    if not replacement:
                        continue
                    o = body(client.order_by_id(account, replacement))
                leg = o["legs"][0]
                if leg["symbol"] != r["symbol"] or leg["action"] != r["action"]:
                    raise ValueError("Broker order does not match recorded intent.")
                status = o["status"].lower()
                if r["external"].endswith("-stop") and status not in FINAL and o.get("order-type") == "Stop":
                    active_stop_ids.add(r["external"])
                    stops.setdefault(r["symbol"], []).append(o)
                fills = leg.get("fills", [])
                filled = sum(amount(f["quantity"]) for f in fills)
                if status == "filled" and r["strategy"] == "longterm" and not fills and o.get("order-type") == "Limit" and not r["external"].endswith("-stop"):
                    filled = r["qty"]
                filled = max(filled, r["filled"])
                if status == "filled" and not filled:
                    continue
                value = r["fill_value"]
                if r["strategy"] == "daily":
                    if sum(amount(f["quantity"]) for f in fills) < filled:
                        continue
                    value = sum(amount(f["quantity"])*amount(f["fill-price"]) for f in fills)
                elif r["strategy"] == "longterm":
                    limit = (r["notional"]-r["fees"])/r["qty"]
                    reported = sum(amount(f["quantity"]) for f in fills)
                    if reported >= r["filled"] or filled > r["filled"]:
                        value = (sum(amount(f["quantity"])*amount(f.get("fill-price") or limit) for f in fills)
                                 + max(0.,filled-reported)*limit)
                db.execute("UPDATE strategy_intent SET broker_id=?,filled=?,fill_value=?,status=? WHERE external=?",
                           (str(o["id"]), filled, value, status, r["external"]))
                if status in FINAL:
                    terminal.append((r, status))
            owned, opened = {}, {}
            rows = db.execute("SELECT * FROM strategy_intent WHERE account=? AND strategy='longterm' ORDER BY rowid",
                              (account,)).fetchall()
            for r in rows:
                s = r["symbol"]
                if not r["filled"]:
                    continue
                if not owned.get(s):
                    opened[s] = r["created"][:10]
                owned[s] = round(owned.get(s, 0.) + r["filled"] * (1 if r["action"] == "Buy to Open" else -1), 10)
            daily_rows = [dict(r) for r in db.execute("SELECT * FROM strategy_intent WHERE account=? AND strategy='daily' ORDER BY rowid",(account,))]
            config = db.execute("SELECT * FROM daily_live_config WHERE account=?", (account,)).fetchone()
            budget = config["budget"] if config else 0.
            daily_cash = config["funding"] if config else 0.
            daily_owned = {}
            for r in daily_rows:
                sign = 1 if r["action"] in {"Buy to Open","Buy to Close"} else -1
                daily_owned[r["symbol"]] = round(daily_owned.get(r["symbol"],0.) + sign*r["filled"], 10)
                daily_cash -= sign*r["fill_value"] + (r["fees"] if r["filled"] else 0.)
            daily_owned = {s:q for s,q in daily_owned.items() if q}
            for r, status in terminal:
                s = r["symbol"]
                seen_qty = db.execute("SELECT filled FROM strategy_intent WHERE external=?", (r["external"],)).fetchone()[0]
                intraday_matched = (r["strategy"] == "intraday" and
                                    (not seen_qty or abs(held.get(s,0)) >= seen_qty))
                if r["strategy"] == "intraday" and not intraday_matched and seen_qty > 0:
                    # Both legs can fill before the first refresh, including while offline.
                    stop_id = r["external"] + "-stop"
                    stop = history.get(stop_id) or client.find_order(account, stop_id, r["created"])
                    if stop and stop.get("status", "").lower() == "filled":
                        legs = stop.get("legs", [])
                        if len(legs) == 1 and legs[0].get("symbol") == s and legs[0].get("action") == "Sell to Close":
                            closed = sum(amount(f["quantity"]) for f in legs[0].get("fills", []))
                            intraday_matched = abs(held.get(s, 0)) + closed >= seen_qty
                close_matched = (r["strategy"] == "manual_close" and
                                 (not seen_qty or abs(held.get(s, 0)) <= max(0., r["qty"] - seen_qty) + 1e-8))
                daily_matched = r["strategy"] == "daily" and daily_owned.get(s,0) == held.get(s,0)
                if close_matched or daily_matched or intraday_matched or (r["strategy"] == "longterm" and owned.get(s, 0) == held.get(s, 0)):
                    db.execute("UPDATE strategy_intent SET settled=1 WHERE external=?", (r["external"],))
            pending = [dict(r) for r in db.execute("SELECT * FROM strategy_intent WHERE account=? AND settled=0",
                                                   (account,))]
            funding = db.execute("SELECT funding FROM strategy_allocation WHERE account=?", (account,)).fetchone()
            ledger_cash = funding[0] if funding else 0.
            for r in rows:
                ledger_cash += (1 if r["action"]=="Sell to Close" else -1)*r["fill_value"]
                if r["filled"]:
                    ledger_cash -= r["fees"]
        owned = {s:q for s,q in owned.items() if q}
        protected = set(owned) | {r["symbol"] for r in pending if r["strategy"] == "longterm"}
        pending_symbols = {r["symbol"] for r in pending if r["external"] not in active_stop_ids}
        lt_value = sum(max(0,q)*marks.get(s, 0.) for s,q in owned.items())
        daily_value = sum(q*marks.get(s,0.) for s,q in daily_owned.items())
        daily_gross = sum(abs(q)*marks.get(s,0.) for s,q in daily_owned.items())
        daily_reserved = sum(r["notional"]*max(0.,1-r["filled"]/r["qty"]) for r in pending
                             if r["strategy"]=="daily" and r["action"].endswith("to Open"))
        daily_symbols = set(daily_owned) | {r["symbol"] for r in pending if r["strategy"]=="daily"}
        mismatch = any(owned.get(s,0) < 0 or owned.get(s,0) != held.get(s,0) for s in protected)
        mismatch |= any(daily_owned.get(s,0) != held.get(s,0) for s in daily_symbols)
        protected.update(daily_symbols)
        for r in pending:
            r["remaining_reserve"] = r["notional"]
            if r["strategy"] == "longterm":
                fraction = max(0., 1-r["filled"]/r["qty"])
                r["remaining_reserve"] = fraction*(r["notional"]-r["fees"]) + (0. if r["filled"] else r["fees"])
        lt_pending = sum(r["remaining_reserve"] for r in pending if r["strategy"] == "longterm" and r["action"] == "Buy to Open")
        intraday_pending = sum(r["notional"] for r in pending if r["strategy"] == "intraday")
        known = {r["external"] for r in pending}
        for o in map(body, orders):
            if o.get("status","").lower() in FINAL:
                continue
            if o.get("external-identifier") not in active_stop_ids:
                pending_symbols.update(symbols(o))
            if o.get("source") == SOURCE:
                protected.update(symbols(o))
            if o.get("external-identifier") not in known and o.get("source") != "StockTrader/IntradayStop":
                # Unpriced external orders can consume cash before a local order executes.
                unknown_value = True
        ceiling = nlv*pct/100
        limit = max(0., min(ceiling, lt_value+ledger_cash))
        daily_equity = daily_cash + daily_value
        intraday_limit = max(0., nlv - max(0., lt_value+ledger_cash) - max(0.,daily_equity))
        lt_free = max(0., limit-lt_value-lt_pending)
        intra_gross = max(0., gross-lt_value-daily_gross)
        intra_free = max(0., intraday_limit-intra_gross-intraday_pending)
        liquid = max(0., min(cash, bp) - lt_pending-intraday_pending-max(0., daily_cash))
        blocked = unknown_value or mismatch
        free = max(0.,min(cash,bp)-max(0.,ledger_cash,lt_pending)-intraday_pending-max(0.,daily_cash))
        return dict(pct=pct, limit=limit, ceiling=ceiling, net_equity=nlv, ledger_cash=ledger_cash,
                    funding=funding[0] if funding else 0.,
                    unassigned_cash=free, daily_budget=budget, daily_cash=daily_cash, daily_equity=daily_equity,
                    daily_available=max(0.,min(min(budget,daily_equity)-daily_gross,min(cash,bp)-max(0.,ledger_cash,lt_pending)-intraday_pending)-daily_reserved) if not blocked else 0.,
                    daily_owned=daily_owned, daily_rows=daily_rows, daily_armed=bool(config and config["armed"]),
                    broker_held=held,
                    intraday_limit=intraday_limit, invested=lt_value, reserved=lt_pending,
                    longterm_available=0. if blocked else min(lt_free, liquid),
                    intraday_available=0. if blocked else min(intra_free, free),
                    owned=owned, opened=opened, marks=marks, protected=protected, occupied=occupied,
                    pending_symbols=pending_symbols, stops=stops,
                    pending=[r for r in pending if r["external"] not in active_stop_ids], blocked=blocked)

