"""Atomic local paper ledger and isolated, reproducible research runs."""
import csv
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import asdict
from datetime import date
from pathlib import Path

from .data import iso
from .defense import BOND
from .engine import Account, session, summary

EQUITY = "date equity cash holdings stale_marks benchmark comparison".split()
FILLS = "date signal_date symbol action quantity open_price fill_price fee slippage_cost realized_pnl reason".split()
DECISIONS = "date symbol score status signal trend fundamentals macro news leadership target reason".split()
APP_ID = 0x53544C54


def load_account(raw):
    state = json.loads(raw)
    state.pop("stop_lots", None)
    return Account(**state)


def day_range(market, start, end):
    start, end = iso(start), iso(end)
    if start > end or start < market.days[0] or end > market.days[-1]:
        raise ValueError(f"requested interval must be within {market.days[0]}..{market.days[-1]}")
    sessions = [d for d in market.days if start <= d <= end]
    if not sessions:
        raise ValueError("the interval contains no benchmark sessions")
    return sessions


def csv_out(path, columns, records):
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(records)


def replay(market, cfg, start, end):
    requested_end = iso(end) if end is not None else date.today().isoformat()
    if requested_end > date.today().isoformat():
        raise ValueError("Backtest end date cannot be in the future.")
    covered_end = min(requested_end, market.days[-1])
    if start > covered_end:
        raise ValueError(f"No sessions in this interval. Available data ends {market.days[-1]}.")
    days = day_range(market, start, covered_end)
    account = Account(cfg["initial_cash"])
    equity, fills, decisions = [], [], []
    for d in days:
        point, trades, signals = session(account, market, cfg, d)
        equity.append(point)
        fills.extend(trades)
        decisions.extend(signals)
    report = summary(equity, fills, cfg, market.meta)
    report["requested_end"] = requested_end
    return report, equity, fills, decisions, account


def backtest(market, cfg, start, end, out):
    out = Path(out)
    if out.exists():
        raise ValueError(f"choose a new output directory: {out}")
    report, equity, fills, decisions, account = replay(market, cfg, start, end)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as stage:
        staged = Path(stage) / "report"
        staged.mkdir()
        risk_columns = ["defensive", "annualized_volatility", "downside_20d", "next_stress_probability"]
        for name, columns, records in (("equity", EQUITY + risk_columns, equity), ("trades", FILLS, fills),
                                       ("decisions", [*DECISIONS, "halftrend_signal", "halftrend_on"], decisions)):
            csv_out(staged / (name + ".csv"), columns, records)
        for name, payload in (("summary", report), ("config", cfg), ("ending_account", asdict(account))):
            (staged / (name + ".json")).write_text(json.dumps(payload, indent=2, allow_nan=False), encoding="utf-8")
        os.rename(staged, out)
    return report


def verify_db(db):
    if db.execute("PRAGMA application_id").fetchone()[0] != APP_ID:
        raise ValueError("expected a StockTrader long-term paper account")


def init_db(db):
    if db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
        verify_db(db)
        return
    db.execute(f"PRAGMA application_id={APP_ID}")
    db.execute("CREATE TABLE account (id INTEGER PRIMARY KEY CHECK (id=1), identity TEXT, state TEXT)")
    db.execute("CREATE TABLE equity (date TEXT PRIMARY KEY, equity REAL, cash REAL, holdings INTEGER, "
               "stale_marks TEXT, benchmark REAL, comparison REAL)")
    db.execute("CREATE TABLE trades (date TEXT, signal_date TEXT, symbol TEXT, action TEXT, quantity INTEGER, "
               "open_price REAL, fill_price REAL, fee REAL, slippage_cost REAL, realized_pnl REAL, reason TEXT)")
    db.execute("CREATE TABLE decisions (date TEXT, symbol TEXT, score REAL, status TEXT, signal TEXT, "
               "trend REAL, fundamentals REAL, macro REAL, news REAL, leadership REAL, target REAL, reason TEXT)")


def insert(db, table, columns, records):
    db.executemany(f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                   (tuple(row[k] for k in columns) for row in records))


def paper(market, cfg, start, end, path):
    path = Path(path)
    days = day_range(market, start or market.days[0], end)
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = json.dumps([market.meta, cfg], sort_keys=True)
    with closing(sqlite3.connect(path, timeout=60)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        init_db(db)
        row = db.execute("SELECT identity, state FROM account WHERE id=1").fetchone()
        if row:
            if identity != row[0]:
                raise ValueError("account dataset or settings changed; use a new account for this model")
            account = load_account(row[1])
            if start and start != db.execute("SELECT MIN(date) FROM equity").fetchone()[0]:
                raise ValueError("--start applies to account creation; omit it when advancing")
            if end < account.last_day:
                raise ValueError("paper accounts advance forward; use backtest for an earlier date")
            if account.last_day not in market.days or any(s not in market.universe and
                    (s != BOND or s not in market.prices) for s in account.positions):
                raise ValueError("paper account requires its previous session and held instruments in the data")
            days = [d for d in days if d > account.last_day]
        else:
            account = Account(cfg["initial_cash"])
        count = 0
        for d in days:
            point, trades, decisions = session(account, market, cfg, d)
            insert(db, "equity", EQUITY, [point])
            insert(db, "trades", FILLS, trades)
            insert(db, "decisions", DECISIONS, decisions)
            count += len(trades)
        db.execute("INSERT OR REPLACE INTO account VALUES (1,?,?)", (identity, json.dumps(asdict(account))))
        point = db.execute("SELECT equity FROM equity WHERE date=?", (account.last_day,)).fetchone()
        return dict(dataset=market.meta["name"], currency=market.meta["currency"], through=account.last_day,
                    sessions_added=len(days), fills_added=count, equity=point[0],
                    cash=account.cash, holdings=len(account.positions))


def inspect_account(path, journal=False, limit=20, *, include_journal=False):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        verify_db(db)
        db.row_factory = sqlite3.Row
        if journal or include_journal:
            fills = [dict(r) for r in db.execute("SELECT * FROM trades ORDER BY rowid DESC LIMIT ?", (limit,))]
            if journal:
                return fills
        raw = db.execute("SELECT identity,state FROM account WHERE id=1").fetchone()
        if not raw:
            raise ValueError("empty account")
        state = load_account(raw["state"])
        meta, _ = json.loads(raw["identity"])
        point = dict(db.execute("SELECT * FROM equity ORDER BY date DESC LIMIT 1").fetchone())
        account = dict(dataset=meta["name"], currency=meta["currency"], **point,
                       positions={s: dict(shares=p[0], average_cost=p[1], opened_on=state.opened_on.get(s))
                                  for s, p in state.positions.items()},
                       pending_signal_date=state.pending.get("day"), pending_exits=state.exits)
        return {"account": account, "journal": fills} if include_journal else account

