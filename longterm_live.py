"""Preview and submit long-term equity market orders."""
import math
import time
import uuid
from datetime import datetime, time as clock, timedelta
from zoneinfo import ZoneInfo

from capital_book import SOURCE, amount
from tastytrade_client_orders import allocation_quantity
from stocktrader_longterm.engine import Account, allocation, months_held
from stocktrader_longterm.model import rank
from stocktrader_longterm.defense import BOND, BOND_WEIGHT, is_defensive

ET = ZoneInfo("America/New_York")


def broker_view(service):
    client, account = service.longterm_client, service.longterm_account
    if not client or not client.is_production or not account:
        raise ValueError("Connect long-term Production to Tastytrade first.")
    balance = client.get_balances(account)["data"]
    return service.capital.snapshot(client, account, balance, client.get_positions(account), client.live_orders(account))


def overview(service, view):
    return dict(account=service.longterm_account, allocation_pct=view["pct"], budget=view["limit"],
                cash=view["ledger_cash"], invested=view["invested"], reserved=view["reserved"], available=view["longterm_available"],
                intraday_budget=view["intraday_limit"], holdings=view["owned"], blocked=view["blocked"],
                pending=[{"symbol":r["symbol"], "side":r["action"], "status":r["status"]}
                         for r in view["pending"] if r["strategy"]=="longterm"])


def candidate(service, market, cfg, symbol, view, now=None):
    now = (now or datetime.now(ET)).astimezone(ET)
    last = market.days[-1]
    latest = now.date() if now.time() >= clock(16) else now.date()-timedelta(days=1)
    while latest.weekday() >= 5:
        latest -= timedelta(days=1)
    if market.meta.get("live_eligible") is not True or market.meta["currency"] != "USD":
        raise ValueError("Production requires a USD market dataset marked live_eligible with actual historical inputs.")
    if not (latest-timedelta(days=3)).isoformat() <= last <= latest.isoformat():
        raise ValueError("Update the market dataset with the latest completed session before placing an order.")
    if view["blocked"] or symbol in view["pending_symbols"]:
        raise ValueError("Waiting for broker positions, marks or working orders to reconcile.")
    owned = view["owned"]
    if symbol in view["occupied"] and symbol not in owned:
        raise ValueError("This symbol already belongs to another strategy or account holding.")
    if symbol != BOND and symbol not in market.universe:
        raise ValueError("Symbol is missing from the configured long-term universe.")
    defensive = is_defensive(market, cfg, last)
    if defensive:
        targets = {BOND: BOND_WEIGHT}
    else:
        ratings = [r for r in rank(market, cfg, last) if r.symbol in owned or r.symbol not in view["occupied"]]
        model_account = Account(0, {s:[q,0] for s,q in owned.items()}, opened_on=view["opened"])
        for s in owned:
            if months_held(view["opened"][s], last) >= cfg["max_hold_months"]:
                model_account.exits[s] = [last,"holding horizon reached"]
        targets, frozen = allocation(ratings, model_account, cfg, market, last)
        if symbol in frozen and symbol not in model_account.exits:
            raise ValueError("Insufficient evidence to rebalance this existing holding.")
    bar = market.prices[symbol].on(last) if symbol in market.prices else None
    if not bar:
        raise ValueError("Missing closing quote for this symbol.")
    # The latest completed close is the reference for allocation and preview.
    price = round(amount(bar[1]), 2)
    if price <= 0:
        raise ValueError("Invalid reference price.")
    held = owned.get(symbol, 0)
    target = allocation_quantity(view["limit"]*targets.get(symbol, 0), price)
    delta = target-held
    if delta > 0 and symbol == BOND:
        if any(s != BOND for s in owned) or any(r["strategy"] == "longterm" for r in view["pending"]):
            raise ValueError("Complete the long-term stock exits and reconcile working orders before buying SGOV.")
        unit = max(price, view["marks"].get(symbol,price))
        room = min(view["longterm_available"], BOND_WEIGHT*view["limit"]-held*unit)
        delta = min(delta, allocation_quantity(room, unit))
    elif delta > 0:
        if BOND in owned or any(r["strategy"] == "longterm" and r["symbol"] == BOND for r in view["pending"]):
            raise ValueError("Complete the long-term bond exit before buying stocks.")
        sector = market.universe[symbol].sector
        if any(s not in market.universe for s in owned):
            raise ValueError("Restore all held symbols to the universe before increasing exposure.")
        sector_value = sum(q*view["marks"][s] for s,q in owned.items() if market.universe[s].sector==sector)
        buys = [r for r in view["pending"] if r["strategy"]=="longterm" and r["action"]=="Buy to Open"]
        for r in buys:
            if r["symbol"] not in market.universe or market.universe[r["symbol"]].sector == sector:
                sector_value += r["remaining_reserve"]
        if not held and len(set(owned) | {r["symbol"] for r in buys}) >= cfg["target_holdings"]:
            raise ValueError("The long-term portfolio has reached its holdings limit.")
        unit = max(price, view["marks"].get(symbol, price))
        room = min(view["longterm_available"], view["limit"]*cfg["max_sector"]-sector_value,
                   view["limit"]*cfg["max_stock"]-held*unit)
        delta = min(delta, allocation_quantity(room, unit))
    if delta >= 1:
        delta = math.floor(delta)
    if not delta:
        raise ValueError("No model order fits this symbol's target and remaining allocation.")
    return dict(symbol=symbol, action="Buy to Open" if delta > 0 else "Sell to Close",
                regime="Defensive" if defensive else "Equities",
                quantity=abs(delta), price=price, signal_date=last)


def preflight(service, proposal, view):
    c, a = service.longterm_client, service.longterm_account
    p = proposal
    fractional = not float(p["quantity"]).is_integer()
    if fractional and not c.get_equity(p["symbol"])["data"].get("is-fractional-quantity-eligible"):
        raise ValueError("This equity is ineligible for fractional orders.")
    order = c.build_equity_order(p["symbol"], p["action"], p["quantity"], p["price"], source=SOURCE,
                                 allow_fractional=fractional)
    if p["action"] == "Sell to Close" and view.get("stops", {}).get(p["symbol"]):
        requested = p["quantity"]
        choices = {0: []}
        for stop in view["stops"][p["symbol"]]:
            leg = stop["legs"][0]
            size = int(float(leg.get("remaining-quantity", leg["quantity"])))
            if size <= 0:
                continue
            for total, edits in list(choices.items()):
                if total + size <= requested:
                    choices.setdefault(total + size, edits + [(stop, size)])
            if requested in choices:
                return {"stop-edits": choices[requested]}, requested * p["price"], 0.
        raise ValueError("The requested reduction would split a protected lot. Its broker-held stop is still working.")
    result = c.dry_run_order(a, order)["data"]
    if result.get("errors") or result.get("warnings"):
        raise ValueError("Tastytrade dry run blocked the order: " + str(result.get("errors") or result["warnings"]))
    fees = abs(amount((result.get("fee-calculation") or {}).get("total-fees")))
    notional = float(order.get("value", p["quantity"]*p["price"]))
    if p["action"] == "Buy to Open" and notional+fees > view["longterm_available"]:
        raise ValueError("The order including estimated fees exceeds available long-term funds.")
    return order, notional, fees


def preview(service, market, cfg, symbol=None):
    view = broker_view(service)
    if symbol is None:
        stocks = sorted(s for s in view["owned"] if s != BOND)
        if is_defensive(market, cfg, market.days[-1]):
            ready = [s for s in stocks if s not in view["pending_symbols"]]
            if stocks and not ready:
                raise ValueError("Stock exits are pending. Refresh after Tastytrade reports their fills.")
            symbol = ready[0] if ready else BOND
        elif BOND in view["owned"]:
            symbol = BOND
        else:
            raise ValueError("Equity allocation is active and there is no defensive bond position to unwind.")
    p = candidate(service, market, cfg, symbol, view)
    order, notional, fees = preflight(service, p, view)
    token = uuid.uuid4().hex
    service.longterm_preview = (token, time.monotonic()+120, service.longterm_account, p, order, fees, view["pct"])
    return dict(**p, account=service.longterm_account, notional=notional, fees=fees, token=token,
                stop_trigger=order["orders"][0]["stop-trigger"] if "trigger-order" in order else None,
                edits_stop="stop-edits" in order)


def submit(service, market, cfg, token):
    saved = getattr(service, "longterm_preview", None)
    if not saved or token != saved[0] or time.monotonic()>saved[1]:
        raise ValueError("Preview the order again before submitting it.")
    service.longterm_preview = None
    _, _, account, expected, order, fees, pct = saved
    view = broker_view(service)
    if account != service.longterm_account or pct != view["pct"] or candidate(service, market, cfg, expected["symbol"], view) != expected:
        raise ValueError("The account, target or budget changed. Preview again.")
    c = service.longterm_client
    if "stop-edits" in order:
        current, _, _ = preflight(service, expected, view)
        if current != order:
            raise ValueError("The protective orders changed. Preview the close again.")
        for stop, size in order["stop-edits"]:
            c.close_via_stop(account, stop, expected["symbol"], size, source=SOURCE + "Stop")
        return {"external_id": order["stop-edits"][0][0]["external-identifier"], "status": "Close requested"}
    result = c.dry_run_order(account, order)["data"]
    actual_fees = abs(amount((result.get("fee-calculation") or {}).get("total-fees")))
    notional = float(order.get("value", expected["quantity"]*expected["price"]))
    if (result.get("errors") or result.get("warnings") or actual_fees > fees or
            (expected["action"]=="Buy to Open" and notional+actual_fees > view["longterm_available"])):
        raise ValueError("Tastytrade preflight or the current budget no longer matches this preview.")
    service.capital.send(c, account, "longterm", order, expected["quantity"], notional+actual_fees,
                         confirm_live=True, max_order_notional=notional, risk_reference_price=expected["price"])
    return {"external_id":order.get("trigger-order", order)["external-identifier"], "status":"Submitted; awaiting broker reconciliation"}

