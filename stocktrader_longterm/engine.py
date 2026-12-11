"""Daily close decisions and next-session, whole-share paper fills."""
from __future__ import annotations

import math
from collections import defaultdict
from calendar import monthrange
from dataclasses import dataclass, field
from datetime import date
from statistics import fmean, stdev

from .data import FACTORS
from .defense import BOND, BOND_WEIGHT, is_defensive
from .model import rank


@dataclass
class Account:
    cash: float
    positions: dict = field(default_factory=dict)  # symbol -> [shares, average unit cost]
    pending: dict = field(default_factory=dict)
    exits: dict = field(default_factory=dict)
    last_day: str = ""
    opened_on: dict = field(default_factory=dict)
    defensive: bool = False
    stop_lots: dict = field(default_factory=dict)  # symbol -> [quantity, trigger] lots


def quote(market, symbol, day, opening):
    prices = market.prices[symbol]
    published, bar = prices.last(day)
    if bar is None:
        raise ValueError(f"cannot value position {symbol} on {day}")
    return bar[0] if opening and published == day else bar[1]


def value(market, account, day, opening=False):
    return account.cash + sum(pos[0] * quote(market, s, day, opening)
                              for s, pos in account.positions.items())


def months_held(opened, day):
    start, now = date.fromisoformat(opened), date.fromisoformat(day)
    months = 12*(now.year-start.year) + now.month-start.month
    return months - int(now.day < min(start.day, monthrange(now.year, now.month)[1]))


def allocation(ratings, account, cfg, market, day):
    """Reserve space for held but unrated names and leave unallocatable capital in cash."""
    unit = min(cfg["max_stock"], 1 / cfg["target_holdings"])
    sector = defaultdict(float)
    targets = {}
    frozen = {r.symbol for r in ratings if r.total is None and r.status != "screened" and r.symbol in account.positions}
    for symbol in frozen:
        sector[market.universe[symbol].sector] += unit
    # Keep a qualifying young holding through ordinary rank changes.
    def young_incumbent(r):
        opened = account.opened_on.get(r.symbol)
        return bool(opened and r.total is not None and r.total >= cfg["hold_score"]
                    and months_held(opened, day) < cfg["min_hold_months"])
    for r in sorted(ratings, key=lambda r: not young_incumbent(r)):
        if r.total is None or len(targets) + len(frozen) >= cfg["target_holdings"]:
            break
        hurdle = cfg["hold_score"] if r.symbol in account.positions else cfg["entry_score"]
        if r.symbol in account.exits or r.status == "screened" or r.total < hurdle:
            continue
        weight = min(unit, cfg["max_sector"] - sector[r.sector])
        if weight > 1e-10:
            targets[r.symbol] = weight
            sector[r.sector] += weight
    return targets, frozen


def trade(account, cfg, day, signal_day, symbol, change, price, reason):
    qty = abs(change)
    slip = cfg["slippage_bps"] / 10000
    fill = price * (1 + slip if change > 0 else 1 - slip)
    fee = qty * fill * cfg["fee_bps"] / 10000
    before, basis = account.positions.get(symbol, [0, 0])
    after = round(before + change, 6)
    realized = 0.0 if change > 0 else qty * (fill - basis) - fee
    if after < 0 or day < signal_day or (day == signal_day and reason != "10% stop loss"):
        raise ValueError("invalid paper fill")
    account.cash -= change * fill + fee
    if account.cash < -1e-7:
        raise ValueError("negative paper cash")
    lots = account.stop_lots.setdefault(symbol, [[before, round(basis * 0.9, 2)]] if before else [])
    if change > 0:
        lots.append([qty, round(fill * 0.9, 2)])
    else:
        remaining = qty
        while remaining > 0 and lots:
            used = min(remaining, lots[0][0])
            lots[0][0] = round(lots[0][0] - used, 6)
            remaining = round(remaining - used, 6)
            if not lots[0][0]:
                lots.pop(0)
        if not lots:
            account.stop_lots.pop(symbol, None)
    if after:
        avg = (before*basis + qty*fill + fee)/after if change > 0 else basis
        account.positions[symbol] = [after, avg]
        if before == 0:
            account.opened_on[symbol] = day
    else:
        account.positions.pop(symbol)
        account.opened_on.pop(symbol, None)
    action = ("OPEN" if before == 0 else "ADD") if change > 0 else ("CLOSE" if after == 0 else "REDUCE")
    return dict(date=day, signal_date=signal_day, symbol=symbol, action=action, quantity=qty,
                open_price=price, fill_price=fill, fee=fee, slippage_cost=qty*abs(fill-price),
                realized_pnl=realized, reason=reason)


def affordable_shares(budget, price):
    return math.floor(max(0., budget) / price * 1_000_000) / 1_000_000


def execute(account, market, cfg, day):
    plan = account.pending
    targets = plan.get("targets", {})
    frozen = set(plan.get("frozen", []))
    fills, notices = [], []
    nav = value(market, account, day, opening=True)
    # A long-only rebalance can trade at most twice its starting equity.
    fee = cfg["fee_bps"]/10000
    slip = cfg["slippage_bps"]/10000
    budget = nav * (1 - 2 * (slip + fee*(1+slip)))
    desired = {}
    for s in set(account.positions) | set(targets):
        current = account.positions.get(s, [0])[0]
        bar = market.prices[s].on(day)
        excluded = s != BOND and not market.universe[s].active(day)
        if excluded and current:
            account.exits.setdefault(s, [account.last_day, "universe exit"])
        if s in account.exits:
            desired[s] = 0
        elif plan and s not in frozen:
            if s in targets and not excluded:
                if bar:
                    desired[s] = affordable_shares(budget * targets[s], bar[0])
                else:
                    notices.append((s, "reweight skipped: missing execution open"))
            else:
                desired[s] = 0
        if not bar and desired.get(s) == 0 and current:
            account.exits.setdefault(s, [plan.get("day", account.last_day), "pending exit"])
            notices.append((s, "exit deferred: missing execution open"))
    for s in sorted(desired):
        current = account.positions.get(s, [0])[0]
        bar = market.prices[s].on(day)
        if bar and desired[s] < current:
            signal, reason = account.exits.get(s, [plan.get("day"), plan.get("reason","rebalance")])
            fills.append(trade(account, cfg, day, signal, s, desired[s]-current, bar[0], reason))
    account.exits = {s: x for s, x in account.exits.items() if s in account.positions}
    sector_values = defaultdict(float)
    for s, pos in account.positions.items():
        if s != BOND:
            sector_values[market.universe[s].sector] += pos[0]*quote(market, s, day, True)
    for s in targets:  # highest-ranked names receive available buying power first
        current = account.positions.get(s, [0])[0]
        if desired.get(s, current) <= current:
            continue
        if not current and len(account.positions) >= cfg["target_holdings"]:
            continue
        price = market.prices[s].on(day)[0]
        if (s == BOND and any(h != BOND for h in account.positions)) or (s != BOND and BOND in account.positions):
            continue
        sector = market.universe[s].sector if s != BOND else None
        room = max(0.0, cfg["max_sector"]*budget - sector_values[sector]) if sector else budget
        qty = min(desired[s]-current, affordable_shares(room, price),
                  affordable_shares(account.cash, price*(1+slip)*(1+fee)))
        if qty > 0:
            fills.append(trade(account, cfg, day, plan["day"], s, qty, price, plan.get("reason","rebalance")))
            sector_values[sector] += qty*price
    account.pending = {}
    return fills, notices


def apply_stops(account, market, cfg, day, bar_index):
    fills = []
    for symbol, (qty, basis) in list(account.positions.items()):
        bar = market.prices[symbol].on(day)
        if not bar:
            continue
        mark = bar[bar_index]
        lots = account.stop_lots.setdefault(symbol, [[qty, round(basis * 0.9, 2)]])
        hit = [lot for lot in lots if mark <= lot[1]]
        if hit:
            account.stop_lots[symbol] = hit + [lot for lot in lots if mark > lot[1]]
            fills.append(trade(account, cfg, day, day, symbol, -round(sum(q for q, _ in hit), 6),
                               mark, "10% stop loss"))
    return fills


def session(account, market, cfg, day):
    if day <= account.last_day:
        raise ValueError("sessions must advance in time")
    fills = apply_stops(account, market, cfg, day, 0)
    for fill in fills:
        account.pending.get("targets", {}).pop(fill["symbol"], None)
        if account.pending:
            account.pending.setdefault("frozen", []).append(fill["symbol"])
    rebalances, notices = execute(account, market, cfg, day)
    fills.extend(rebalances)
    fills.extend(apply_stops(account, market, cfg, day, 1))
    ratings = rank(market, cfg, day)
    defensive = is_defensive(market, cfg, day)
    transition = defensive != account.defensive
    account.defensive = defensive
    for r in ratings:
        if r.status == "exit" and r.symbol in account.positions:
            account.exits.setdefault(r.symbol, [day, "daily thesis exit"])
        opened = account.opened_on.get(r.symbol)
        if opened and months_held(opened, day) >= cfg["max_hold_months"]:
            account.exits.setdefault(r.symbol, [day, "holding horizon reached"])
    month_start = day[:7] != account.last_day[:7]
    rebalance = not defensive or month_start or transition or BOND not in account.positions
    if rebalance:
        if defensive:
            quoted = BOND in market.prices and market.prices[BOND].on(day)
            targets, frozen = ({BOND: BOND_WEIGHT} if quoted else {}), set()
            if not quoted and BOND in account.positions:
                frozen.add(BOND)
            reason = "defensive bond rotation" if quoted else "defensive cash: missing SGOV quote"
        else:
            targets, frozen = allocation(ratings, account, cfg, market, day)
            reason = "market recovery" if transition or BOND in account.positions else "daily rebalance"
        for symbol in set(targets) | frozen:
            if account.exits.get(symbol, [None, None])[1] == "pending exit":
                del account.exits[symbol]
        account.pending = {"day": day, "targets": targets, "frozen": sorted(frozen), "reason": reason}
    account.last_day = day
    nav = value(market, account, day)
    stale = sorted(s for s in account.positions if market.prices[s].on(day) is None)
    equity = dict(date=day, equity=nav, cash=account.cash, holdings=len(account.positions),
                  stale_marks=",".join(stale), benchmark=market.prices[cfg["benchmark"]].on(day)[1],
                  comparison=market.prices[cfg["comparison"]].on(day)[1])
    decisions = [dict(date=day, symbol=r.symbol, score=r.total, status=r.status, signal=r.signal(cfg),
                      halftrend_signal=r.halftrend_signal, halftrend_on=r.halftrend_on,
                      **{k: getattr(r, k) for k in FACTORS},
                      target=account.pending.get("targets", {}).get(r.symbol),
                      reason=account.exits[r.symbol][1] if r.symbol in account.exits else account.pending["reason"])
                 for r in ratings if rebalance or (r.symbol in account.exits and account.exits[r.symbol][0] == day)]
    if rebalance and (defensive or transition or BOND in account.positions):
        decisions.append(dict(date=day, symbol=BOND, score=None, status="defensive" if defensive else "recovery",
                              signal="BUY" if BOND in targets else "CASH" if defensive else "SELL",
                              **dict.fromkeys(FACTORS), target=targets.get(BOND,0), reason=reason))
    decisions.extend(dict(date=day, symbol=s, score=None, status="execution", signal=None,
                          **dict.fromkeys(FACTORS), target=None, reason=msg)
                     for s, msg in notices)
    return equity, fills, decisions


def performance(days, values):
    first, last = values[0], values[-1]
    years = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days/365.25
    returns = [b/a - 1 for a, b in zip(values, values[1:])]
    peak, worst = first, 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, v/peak-1)
    vol = stdev(returns)*math.sqrt(252) if len(returns) > 1 else None
    downside = math.sqrt(252*fmean(min(0, r)**2 for r in returns)) if returns else None
    annual_mean = 252*fmean(returns) if returns else None
    return dict(total_return=last/first-1, cagr=(last/first)**(1/years)-1 if years else None,
                max_drawdown=worst, annual_volatility=vol, sharpe=annual_mean/vol if vol else None,
                sortino=annual_mean/downside if downside else None)


def summary(curve, fills, cfg, dataset):
    days = [p["date"] for p in curve]
    periods = {}
    for year in (2008, 2020, 2022):
        inside = [i for i, d in enumerate(days) if int(d[:4]) == year]
        if inside:
            first = max(0, inside[0]-1)
            sub = curve[first:inside[-1]+1]
            dates = [p["date"] for p in sub]
            periods[str(year)] = dict(start=dates[0], end=dates[-1],
                                      strategy=performance(dates, [p["equity"] for p in sub]),
                                      benchmarks={cfg[k]: performance(dates, [p[k] for p in sub])
                                                  for k in ("benchmark", "comparison")})
    return dict(dataset=dataset, start=days[0], end=days[-1], sessions=len(days),
                stress_windows=periods,
                starting_equity=curve[0]["equity"], ending_equity=curve[-1]["equity"],
                fills=len(fills), defensive_etf_fills=sum(f["symbol"] == BOND for f in fills),
                fees=sum(f["fee"] for f in fills),
                slippage_cost=sum(f["slippage_cost"] for f in fills),
                stale_mark_sessions=sum(bool(p["stale_marks"]) for p in curve),
                strategy=performance(days, [p["equity"] for p in curve]),
                benchmarks={cfg[name]: performance(days, [p[col] for p in curve])
                            for name, col in (("benchmark", "benchmark"), ("comparison", "comparison"))})

