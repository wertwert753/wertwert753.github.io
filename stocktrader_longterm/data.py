"""Validated point-in-time CSV inputs. All quote series share one execution clock and currency."""
from __future__ import annotations

import csv
import json
import math
import os
import sqlite3
from contextlib import closing
import yfinance as yf
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from .defense import BOND


ROOT = Path(__file__).resolve().parent
HISTORY = ROOT / "historical"


def default_backtest_data():
    return HISTORY if (HISTORY / "dataset.json").is_file() else ROOT / "sample"


FACTORS = ("trend", "fundamentals", "macro", "news", "leadership")
FUND = "revenue_yoy eps_yoy fcf_yoy operating_margin roic forward_pe surprise guidance debt_equity capex_sales dilution".split()
MACRO = "gdp_growth inflation policy_rate_change yield_spread unemployment_change pmi".split()
LEAD = "market_position moat pricing_power execution strategic_importance".split()
NEWS = "credibility significance relevance impact confirmation".split()


def number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("expected a finite number")
    return value


def iso(value):
    if not isinstance(value, str) or date.fromisoformat(value).isoformat() != value:
        raise ValueError(f"expected YYYY-MM-DD, got {value!r}")
    return value


def settings(path):
    cfg = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    required = set(("weights strong_buy_score entry_score hold_score exit_score min_market_cap_usd "
                    "min_daily_dollar_volume_usd target_holdings max_stock max_sector initial_cash "
                    "min_hold_months max_hold_months fee_bps slippage_bps report_max_days macro_max_days leadership_max_days "
                    "news_days news_half_life benchmark comparison").split())
    if "halftrend_share_of_trend" in cfg:
        required.add("halftrend_share_of_trend")
        if not 0 <= cfg["halftrend_share_of_trend"] <= 1:
            raise ValueError("halftrend_share_of_trend must be between 0 and 1")
    if set(cfg) != required:
        raise ValueError(f"config keys differ from expected: {sorted(set(cfg) ^ required)}")
    w = cfg["weights"]
    if set(w) != set(FACTORS) or any(number(v) < 0 for v in w.values()) or not math.isclose(sum(w.values()), 1):
        raise ValueError("five nonnegative factor weights must sum to one")
    if not 0 <= cfg["exit_score"] <= cfg["hold_score"] <= cfg["entry_score"] <= cfg["strong_buy_score"] <= 100:
        raise ValueError("score cutoffs must increase from exit through strong buy, within 0..100")
    for k in ("min_market_cap_usd", "min_daily_dollar_volume_usd"):
        if number(cfg[k]) < 0:
            raise ValueError(f"{k} must be nonnegative")
    for k in ("target_holdings", "max_hold_months", "report_max_days", "macro_max_days", "leadership_max_days", "news_days", "news_half_life"):
        if type(cfg[k]) is not int or cfg[k] < 1:
            raise ValueError(f"{k} must be a positive integer")
    if type(cfg["min_hold_months"]) is not int or not 0 <= cfg["min_hold_months"] <= cfg["max_hold_months"]:
        raise ValueError("expected 0 <= min_hold_months <= max_hold_months")
    if not 0 < cfg["max_stock"] <= cfg["max_sector"] <= 1 or number(cfg["initial_cash"]) <= 0:
        raise ValueError("invalid capital or concentration limits")
    for k in ("fee_bps", "slippage_bps"):
        if not 0 <= number(cfg[k]) < 1000:
            raise ValueError(f"{k} must be between 0 and 1000 bps (exclusive upper bound)")
    if cfg["benchmark"] == cfg["comparison"]:
        raise ValueError("use distinct benchmarks")
    return cfg


def rows(folder, name, fields, optional=()):
    path = folder / (name + ".csv")
    with path.open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        missing = set(fields) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"{path.name}: missing columns {sorted(missing)}")
        for row in reader:
            try:
                if None in row or any(row[k] is None for k in fields):
                    raise ValueError("invalid column count")
                yield {k: (row.get(k) or "").strip() for k in (*fields, *optional)}
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{path.name} line {reader.line_num}: {exc}") from exc


class Series:
    def __init__(self, pairs):
        pairs = sorted(pairs, key=lambda pair: pair[0])
        self.days = [d for d, _ in pairs]
        self.values = [v for _, v in pairs]

    def count(self, day):
        return bisect_right(self.days, day)

    def last(self, day):
        i = self.count(day)
        return (self.days[i-1], self.values[i-1]) if i else (None, None)

    def on(self, day):
        d, v = self.last(day)
        return v if d == day else None


@dataclass(frozen=True)
class Company:
    name: str
    sector: str
    country: str
    start: str
    end: str

    def active(self, day):
        return self.start <= day and (not self.end or day <= self.end)


def unique(seen, key, name):
    if key in seen:
        raise ValueError(f"{name}: duplicate {key}")
    seen.add(key)


def research_universe_path():
    account = Path(os.getenv("STOCKTRADER_LONGTERM_ACCOUNT", ROOT / "output" / "paper.sqlite3"))
    return account.with_name(account.name + ".universe.sqlite3")


def enroll_stock(symbol, day):
    path = research_universe_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS research_members(symbol TEXT PRIMARY KEY, active_from TEXT NOT NULL)")
        added = db.execute("INSERT OR IGNORE INTO research_members VALUES (?, ?)", (symbol, day))
        return added.rowcount == 1


class Market:
    def __init__(self, folder, cfg):
        folder = Path(folder)
        self.meta = json.loads((folder / "dataset.json").read_text(encoding="utf-8-sig"))
        if not all(self.meta.get(k) for k in ("name", "currency", "session")):
            raise ValueError("dataset.json requires name, currency and session")
        self.universe = {}
        markers = []
        for r in rows(folder, "universe", "symbol name sector country active_from active_to".split()):
            s = r["symbol"]
            markers.append(s)
            if s == BOND:
                continue  # The defensive ETF has its own allocation and is never ranked as a company.
            if not all(r[k] for k in ("symbol", "name", "sector", "country")) or s in self.universe:
                raise ValueError(f"invalid or duplicate universe member {s!r}")
            start = iso(r["active_from"])
            end = iso(r["active_to"]) if r["active_to"] else ""
            if end and end < start:
                raise ValueError(f"inverted membership dates for {s}")
            self.universe[s] = Company(r["name"], r["sector"], r["country"], start, end)
        if not self.universe:
            raise ValueError("empty universe")
        refs = {cfg["benchmark"], cfg["comparison"]}
        if refs.intersection(self.universe):
            raise ValueError("keep benchmark symbols outside the investable universe")
        configured = set(self.universe)
        self.research_members = {}
        path = research_universe_path()
        if path.is_file():
            with closing(sqlite3.connect(path)) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='research_members'").fetchone():
                    self.research_members = dict(db.execute("SELECT symbol,active_from FROM research_members"))
            for symbol, start in self.research_members.items():
                if symbol not in refs and symbol != BOND:
                    self.universe.setdefault(symbol, Company(symbol, "Unknown", "GLOBAL", start, ""))
        symbols = refs | set(self.universe)
        if BOND in symbols:
            raise ValueError(f"{BOND} is reserved for the defensive bond allocation")
        prices, seen = defaultdict(list), set()
        for r in rows(folder, "prices", ("date", "symbol", "open", "close"), ("high", "low")):
            d, s = iso(r["date"]), r["symbol"]
            if s not in symbols and s != BOND:
                continue
            unique(seen, (s, d), "prices")
            bar = (number(r["open"]), number(r["close"]))
            if min(bar) <= 0:
                raise ValueError(f"nonpositive quote {s} {d}")
            if r.get("high") or r.get("low"):
                high, low = number(r.get("high")), number(r.get("low"))
                if low <= 0 or low > min(bar) or high < max(bar):
                    raise ValueError(f"invalid daily high/low for {s} {d}")
                bar += (high, low)
            prices[s].append((d, bar))
        missing = (configured | refs) - prices.keys()
        if missing:
            raise ValueError(f"missing price series: {sorted(missing)}")
        for symbol in symbols - prices.keys():
            prices[symbol] = []
        self.prices = {s: Series(p) for s, p in prices.items()}
        self.days = self.prices[cfg["benchmark"]].days
        day_set = set(self.days)
        if set(self.prices[cfg["comparison"]].days) != day_set:
            raise ValueError("benchmark calendars must match")
        if any(d not in day_set for s in prices for d, _ in prices[s]):
            raise ValueError("quotes must follow the configured benchmark session calendar")
        self.fund = self.snapshots(folder, "fundamentals", FUND, "symbol", "period_end")
        self.macro = self.snapshots(folder, "macro", MACRO, "region", "period_end")
        self.lead = self.snapshots(folder, "leadership", [*LEAD, "market_cap_usd", "daily_dollar_volume_usd"], "symbol")
        self.news = self.read_news(folder)

    def session_on_or_before(self, requested):
        day = iso(requested) if requested is not None else self.days[-1]
        if not self.days[0] <= day <= self.days[-1]:
            raise ValueError(f"date outside {self.days[0]}..{self.days[-1]}")
        return self.days[bisect_right(self.days, day)-1]

    def snapshots(self, folder, name, metrics, key, period=None):
        fields = [key, "available_on", *([period] if period else []), *metrics]
        records, seen = defaultdict(list), set()
        for r in rows(folder, name, fields):
            s, d = r[key], iso(r["available_on"])
            if key == "symbol" and s not in self.universe:
                continue
            observed = iso(r[period]) if period else d
            if observed > d:
                raise ValueError(f"{name}: observation after publication")
            unique(seen, (s, d, observed), name)
            v = {k: number(r[k]) for k in metrics}
            if name == "leadership":
                if any(not 0 <= v[k] <= 100 for k in LEAD):
                    raise ValueError("leadership rubric inputs must be 0..100")
                if min(v["market_cap_usd"], v["daily_dollar_volume_usd"]) <= 0:
                    raise ValueError("market cap and daily dollar volume must be positive")
            records[s].append((d, observed, v))
        # An old-quarter restatement may update its vintage but cannot displace a newer quarter.
        result = {}
        for s, events in records.items():
            latest, history = "", []
            for published, observed, values in sorted(events, key=lambda e: e[:2]):
                if observed >= latest:
                    history.append((published, (observed, values)))
                    latest = observed
            result[s] = Series(history)
        return result

    def read_news(self, folder):
        records = defaultdict(list)
        fields = ["symbol", "available_on", "event_id", "headline", "sentiment", "rumor", *NEWS]
        for r in rows(folder, "news", fields):
            s, d = r["symbol"], iso(r["available_on"])
            if s not in self.universe:
                continue
            if not r["event_id"] or not r["headline"] or r["rumor"] not in ("0", "1"):
                raise ValueError("news requires event_id, headline and a 0/1 rumor flag")
            for k in NEWS:
                r[k] = number(r[k])
                if not 0 <= r[k] <= 1:
                    raise ValueError(f"news {k} must be 0..1")
            r["sentiment"] = number(r["sentiment"]) if r["sentiment"] else None
            if r["sentiment"] is not None and abs(r["sentiment"]) > 100:
                raise ValueError("news sentiment must be -100..100")
            records[s].append((d, r))
        return {s: Series(v) for s, v in records.items()}

