"""Web access to the long-term model and its local paper account."""
from contextlib import contextmanager
from dataclasses import asdict
from datetime import date, timedelta
from math import isfinite
import re
import os
from pathlib import Path
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
import requests
import yfinance as yf
from yfinance.exceptions import YFTickerMissingError
import longterm_live
from tastytrade_client_orders import TastytradeAPIError

from stocktrader_longterm.data import HISTORY, Market, ROOT, Series, default_backtest_data, enroll_stock, settings
from stocktrader_longterm.model import rank, trend_factors
from stocktrader_longterm.external_factors import external_factor_inputs
from stocktrader_longterm.defense import BOND, BOND_WEIGHT, forecast_paths, is_defensive, price_risk
from stocktrader_longterm.runner import inspect_account, paper, replay


class ReplayDates(BaseModel):
    start: date
    end: date


class PaperDates(BaseModel):
    start: date | None = None
    through: date


class LiveAllocation(BaseModel):
    account: str
    percent: float = Field(ge=0, lt=100, allow_inf_nan=False)


class LiveSymbol(BaseModel):
    symbol: str = Field(min_length=1, max_length=20)


class LiveConfirm(BaseModel):
    token: str


def model_inputs(backtest=False):
    cfg = settings(os.getenv("STOCKTRADER_LONGTERM_CONFIG", ROOT / "config.json"))
    default = default_backtest_data() if backtest else ROOT / "sample"
    market = Market(os.getenv("STOCKTRADER_LONGTERM_DATA", default), cfg)
    return market, cfg


def account_path():
    return Path(os.getenv("STOCKTRADER_LONGTERM_ACCOUNT", ROOT / "output" / "paper.sqlite3"))


def research_prices(symbol, through):
    end = min(through + timedelta(days=1), date.today())
    try:
        frame = yf.Ticker(symbol).history(start=end - timedelta(days=735), end=end,
                                          interval="1d", auto_adjust=True, raise_errors=True, timeout=12)
    except YFTickerMissingError as exc:
        raise HTTPException(404, f"No price history for {symbol} in the selected period.") from exc
    except Exception as exc:
        raise HTTPException(503, f"Yahoo Finance could not supply {symbol} prices. Try again later.") from exc
    bars = []
    if not frame.empty:
        for index, values in frame[["Open", "Close", "High", "Low"]].iterrows():
            bar = tuple(map(float, values))
            if index.date() < end and all(isfinite(v) and v > 0 for v in bar):
                bars.append((index.date().isoformat(), bar))
    if not bars:
        raise HTTPException(404, f"No price history for {symbol} in the selected period.")
    return Series(bars)


def research_risk(ticker, prices, day):
    quote_day, _ = prices.last(day)
    risk = asdict(price_risk(prices, day))
    risk.pop("defensive")
    return dict(symbol=ticker, quote_day=quote_day, **risk)


def external_research(symbol, through, cfg):
    prices = research_prices(symbol, through)
    day = prices.days[-1]
    benchmark = cfg["benchmark"]
    risks = [research_risk(symbol, prices, day)]
    warning = ""
    reference = prices if symbol == benchmark else None
    if benchmark != symbol:
        try:
            reference = research_prices(benchmark, date.fromisoformat(day))
            risks.append(research_risk(benchmark, reference, day))
        except HTTPException as exc:
            warning = exc.detail
    trend, leadership, halftrend, reversal = trend_factors(prices, reference, day, cfg)
    rating, sources = external_factor_inputs(symbol, day, cfg)
    rating.update(trend=trend, leadership=leadership)
    sources["trend"] = f"Price trend and configured HalfTrend weight · {day}"
    sources["leadership"] = f"One-year relative price performance versus {benchmark} · {day}"
    missing = [name for name, weight in cfg["weights"].items() if weight and rating[name] is None]
    total = None if missing else sum((rating[name] or 0) * weight for name, weight in cfg["weights"].items())
    status = "Missing " + ", ".join(missing) if missing else "Weighted external factor estimate"
    rating.update(symbol=symbol, halftrend_signal=halftrend, halftrend_on=reversal, total=total, status=status)
    signal = "UNRATED"
    if total is not None:
        signal = next((label for key, label in (("strong_buy_score", "STRONG_BUY"), ("entry_score", "BUY"),
                      ("hold_score", "HOLD"), ("exit_score", "REDUCE")) if total >= cfg[key]), "SELL")
    return dict(as_of=day, dataset="Yahoo Finance external factor estimates", name=symbol, rating=rating,
                signal=signal, weights=cfg["weights"], risks=risks, factor_sources=sources, warning=warning,
                forecast=forecast_paths(prices, day))


@contextmanager
def model_errors():
    try:
        yield
    except (ValueError, KeyError, OSError, sqlite3.Error, TastytradeAPIError, requests.RequestException) as exc:
        raise HTTPException(400, str(exc)) from exc


def longterm_router(access_check, service=None):
    router = APIRouter(prefix="/api/longterm")

    def require_access(allowed: bool = Depends(access_check)):
        if not allowed:
            raise HTTPException(403, "Sign in to use the long-term controls.")

    @router.get("/rankings")
    def rankings(as_of: date | None = None, allowed: bool = Depends(access_check)):
        with model_errors():
            market, cfg = model_inputs()
            day = market.session_on_or_before(as_of.isoformat() if as_of else None)
            ratings = [
                dict(**r.row(), name=market.universe[r.symbol].name, signal=r.signal(cfg))
                for r in rank(market, cfg, day)
            ]
            return dict(dataset=market.meta, as_of=day, first=market.days[0], last=market.days[-1],
                        defensive=is_defensive(market,cfg,day), bond_symbol=BOND, bond_weight=BOND_WEIGHT,
                        bond_quoted=BOND in market.prices and market.prices[BOND].on(day) is not None,
                        historical_backtest=(not os.getenv("STOCKTRADER_LONGTERM_DATA")
                                             and default_backtest_data() == HISTORY),
                        backtest_end=date.today().isoformat(),
                        default_start=market.days[max(0, len(market.days)-252)], can_run=allowed,
                        weights=cfg["weights"], ratings=ratings,
                        researched_symbols=sorted(market.research_members.keys() & market.universe.keys()))

    @router.get("/research")
    @router.post("/research", dependencies=[Depends(require_access)])
    def research(request: Request, symbol: str, as_of: date | None = None):
        with model_errors():
            market, cfg = model_inputs()
            symbol = symbol.strip().upper()
            if not re.fullmatch(r"[A-Z0-9][A-Z0-9.^=\-]{0,31}", symbol):
                raise HTTPException(400, "Enter a valid stock ticker, including its exchange suffix when needed.")
            if as_of and as_of > date.today():
                raise HTTPException(400, "Choose today or an earlier research date.")
            company = market.universe.get(symbol)
            requested = as_of.isoformat() if as_of else market.days[-1]
            covered = market.days[0] <= requested <= market.days[-1]
            day = market.session_on_or_before(requested) if covered else None
            if company and day and company.active(day) and market.prices[symbol].days:
                rating, = rank(market, cfg, day, symbols=[symbol])
                risks = [research_risk(ticker, market.prices[ticker], day) for ticker in (symbol, cfg["benchmark"])]
                result = dict(as_of=day, dataset=market.meta["name"], name=company.name,
                              rating=rating.row(), signal=rating.signal(cfg), weights=cfg["weights"], risks=risks,
                              forecast=forecast_paths(market.prices[symbol], day))
            else:
                result = external_research(symbol, as_of or date.today(), cfg)
            if request.method == "POST":
                result["universe_added"] = False
                if symbol in {cfg["benchmark"], cfg["comparison"], BOND}:
                    result["membership"] = "Reserved for benchmark or defensive allocation."
                elif company is None and enroll_stock(symbol, date.today().isoformat()):
                    result["universe_added"] = True
                    result["membership"] = "Added to the long-term trading universe."
                else:
                    result["membership"] = "Already in the long-term trading universe."
            return result

    @router.get("/portfolio")
    def portfolio():
        with model_errors():
            path = account_path()
            if not path.exists():
                return {"account": None, "journal": []}
            return inspect_account(path, include_journal=True, limit=30)

    @router.post("/paper", dependencies=[Depends(require_access)])
    def advance(dates: PaperDates):
        with model_errors():
            market, cfg = model_inputs()
            return paper(market, cfg, dates.start.isoformat() if dates.start else None,
                         dates.through.isoformat(), account_path())

    @router.post("/backtest")
    def simulate(dates: ReplayDates):
        with model_errors():
            market, cfg = model_inputs(backtest=True)
            report, equity, _, _, _ = replay(market, cfg, dates.start.isoformat(), dates.end.isoformat())
            return {"report": report, "curve": equity,
                    "benchmark": cfg["benchmark"], "comparison": cfg["comparison"]}

    if service is not None:
        live = APIRouter(prefix="/production", dependencies=[Depends(require_access)])

        @live.post("/connect")
        def connect_live():
            with model_errors(), service.capital.guard():
                client, account, _ = service.broker_connection("Production")
                service.longterm_client, service.longterm_account = client, account
                service.longterm_preview = None
                return longterm_live.overview(service, longterm_live.broker_view(service))

        @live.get("/state")
        def live_state():
            with model_errors(), service.capital.guard():
                if not service.longterm_client:
                    return {"account": None, "error": getattr(service, "longterm_connection_error", "")}
                return longterm_live.overview(service, longterm_live.broker_view(service))

        @live.post("/allocation")
        def allocate_live(data: LiveAllocation):
            with model_errors(), service.capital.guard():
                if not data.account or data.account != service.longterm_account:
                    raise ValueError("Reconnect and verify the Tastytrade account.")
                view = longterm_live.broker_view(service)
                if view["blocked"] or view["pending"]:
                    raise ValueError("Reconcile working orders and current broker positions before reallocating funds.")
                service.capital.configure(data.account, data.percent, view)
                service.longterm_preview = None
                return longterm_live.overview(service, longterm_live.broker_view(service))

        @live.post("/preview")
        def preview_live(data: LiveSymbol):
            with model_errors(), service.capital.guard():
                market, cfg = model_inputs()
                return longterm_live.preview(service, market, cfg, data.symbol.strip().upper())

        @live.post("/submit")
        def submit_live(data: LiveConfirm):
            with model_errors(), service.capital.guard():
                market, cfg = model_inputs()
                return longterm_live.submit(service, market, cfg, data.token)

        @live.post("/rotation")
        def preview_rotation():
            with model_errors(), service.capital.guard():
                market, cfg = model_inputs()
                return longterm_live.preview(service, market, cfg)

        router.include_router(live)
    return router
