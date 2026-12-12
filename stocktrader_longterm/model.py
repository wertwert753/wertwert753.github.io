"""Five inspectable scores, each evaluated using information public by the signal close."""
from __future__ import annotations

import math
import re
import pandas as pd
import yfinance as yf
from strategy import crossover_signals
from bisect import bisect_left, bisect_right
from functools import lru_cache
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from statistics import fmean
from pathlib import Path

from .data import FACTORS, LEAD

def scale(value, low, high):
    """Map low..high to 0..100. Reversed endpoints score low values higher."""
    return 100 * max(0.0, min(1.0, (value - low) / (high - low)))


def age(later, earlier):
    return (date.fromisoformat(later) - date.fromisoformat(earlier)).days


def snapshot(table, key, day, max_age):
    if key not in table:
        return None, None
    published, item = table[key].last(day)
    if item and age(day, item[0]) <= max_age and age(day, published) <= max_age:
        return item[1], published
    return None, published


@lru_cache(maxsize=256)
def _daily_reversals(prices):
    bars = pd.DataFrame([(b[2], b[3], b[1]) if len(b) == 4 else (b[1], b[1], b[1])
                         for b in prices.values], index=prices.days, columns=["High", "Low", "Close"])
    signals = crossover_signals(bars)["signal"]
    reversals = signals[signals.isin(("BUY", "SELL"))]
    return reversals.index.tolist(), reversals.tolist()


def latest_halftrend(prices, day):
    dates, sides = _daily_reversals(prices)
    i = bisect_right(dates, day) - 1
    return (sides[i], dates[i]) if i >= 0 else (None, None)


def technical(prices, benchmark, day):
    n = prices.count(day)
    if n < 253 or prices.days[n-1] != day:
        return None, None
    bars = prices.values
    last = bars[n-1][1]
    ma50 = fmean(b[1] for b in bars[n-50:n])
    ma200 = fmean(b[1] for b in bars[n-200:n])
    six = last / bars[n-127][1] - 1
    year = last / bars[n-253][1] - 1
    trend = fmean((scale(last / ma200 - 1, -.20, .20), scale(ma50 / ma200 - 1, -.12, .12),
                   scale(six, -.25, .25), scale(year, -.40, .40)))
    base = benchmark.last(prices.days[n-253])[1] if benchmark else None
    end = benchmark.last(day)[1] if benchmark else None
    relative = (1 + year) / (end[1] / base[1]) - 1 if base and end else None
    return trend, scale(relative, -.25, .25) if relative is not None else None


def trend_factors(prices, benchmark, day, cfg):
    trend, strength = technical(prices, benchmark, day)
    halftrend, reversal_day = latest_halftrend(prices, day)
    if trend is not None and halftrend is not None:
        share = cfg.get("halftrend_share_of_trend", 0.0)
        trend = (1 - share) * trend + share * (100 if halftrend == "BUY" else 0)
    return trend, strength, halftrend, reversal_day


def fundamental(v):
    growth = fmean((scale(v["revenue_yoy"], -.1, .3), scale(v["eps_yoy"], -.2, .4),
                    scale(v["fcf_yoy"], -.2, .4)))
    quality = fmean((scale(v["operating_margin"], 0, .35), scale(v["roic"], 0, .25)))
    valuation = scale(v["forward_pe"], 45, 10) if v["forward_pe"] > 0 else 0
    outlook = fmean((scale(v["surprise"], -.1, .1), scale(v["guidance"], -1, 1)))
    balance = fmean((scale(v["debt_equity"], 2.0, 0) if v["debt_equity"] >= 0 else 0,
                     scale(v["capex_sales"], .30, 0), scale(v["dilution"], .08, -.04)))
    return .30*growth + .25*quality + .15*valuation + .20*outlook + .10*balance


def macro_score(v):
    return fmean((scale(v["gdp_growth"], -.02, .05), scale(abs(v["inflation"] - .02), .07, 0),
                  scale(v["policy_rate_change"], .03, -.03), scale(v["yield_spread"], -.015, .025),
                  scale(v["unemployment_change"], .02, -.015), scale(v["pmi"], 43, 57)))


POSITIVE = {"growth", "grows", "beats", "raises", "expands", "approval", "wins", "profitable", "record", "accelerates"}
NEGATIVE = {"declines", "misses", "cuts", "loss", "lawsuit", "recall", "weak", "downgrade", "fraud", "falls"}


def headline_score(headline):
    words = re.findall(r"[a-z]+", headline.lower())
    signed = 0
    for i, word in enumerate(words):
        polarity = int(word in POSITIVE) - int(word in NEGATIVE)
        if any(t in ("no", "not", "never") for t in words[max(0, i-2):i]):
            polarity = -polarity
        signed += polarity
    return 100 * math.tanh(signed / 2)


def news_score(series, day, cfg):
    if series is None:
        return 50.0, 0
    cutoff = (date.fromisoformat(day) - timedelta(days=cfg["news_days"])).isoformat()
    events = {}
    for i in range(bisect_left(series.days, cutoff), series.count(day)):
        r = series.values[i]
        # Count the strongest available account once per underlying event.
        weight = (r["credibility"] * r["relevance"] * r["significance"] * r["impact"]
                  * (.5 + .5*r["confirmation"]) * (.15 if r["rumor"] == "1" else 1)
                  * .5 ** (age(day, series.days[i]) / cfg["news_half_life"]))
        value = r["sentiment"] if r["sentiment"] is not None else headline_score(r["headline"])
        key = r["event_id"]
        if key not in events or weight > events[key][0]:
            events[key] = weight, value
    # One unit of neutral prior keeps a lone, low-confidence rumor close to neutral.
    signed = sum(w*v for w, v in events.values()) / (1 + sum(w for w, _ in events.values()))
    return 50 + signed / 2, len(events)


@dataclass
class Rating:
    symbol: str
    sector: str
    trend: float | None
    fundamentals: float | None
    macro: float | None
    news: float
    leadership: float | None
    total: float | None
    status: str
    events: int
    report_on: str | None
    macro_on: str | None
    leadership_on: str | None
    halftrend_signal: str | None = None
    halftrend_on: str | None = None

    def signal(self, cfg):
        if self.status == "screened":
            return "OUTSIDE_UNIVERSE"
        if self.total is None:
            return "UNRATED"
        if self.total >= cfg["strong_buy_score"]:
            return "STRONG_BUY"
        return {"entry": "BUY", "hold": "HOLD", "review": "REDUCE", "exit": "SELL"}[self.status]

    def row(self):
        result = {k: (round(v, 4) if isinstance(v, float) else v) for k, v in asdict(self).items()}
        result["news_signed"] = round(2*self.news - 100, 4)
        return result


def rank(market, cfg, day, *, symbols=None):
    result = []
    bench = market.prices[cfg["benchmark"]]
    for symbol in market.universe if symbols is None else symbols:
        company = market.universe[symbol]
        if not company.active(day):
            continue
        trend, strength, halftrend, reversal_day = trend_factors(market.prices[symbol], bench, day, cfg)
        fund, fday = snapshot(market.fund, symbol, day, cfg["report_max_days"])
        macro, mday = snapshot(market.macro, company.country, day, cfg["macro_max_days"])
        if macro is None:
            macro, mday = snapshot(market.macro, "GLOBAL", day, cfg["macro_max_days"])
        lead, lday = snapshot(market.lead, symbol, day, cfg["leadership_max_days"])
        news, events = news_score(market.news.get(symbol), day, cfg)
        leadership = None
        screened = False
        if lead:
            cap, volume = lead["market_cap_usd"], lead["daily_dollar_volume_usd"]
            screened = cap < cfg["min_market_cap_usd"] or volume < cfg["min_daily_dollar_volume_usd"]
            if strength is not None:
                leadership = (.5*fmean(lead[k] for k in LEAD) + .3*strength
                              + .1*scale(math.log10(cap), 9, 12) + .1*scale(math.log10(volume), 6, 9))
        values = dict(trend=trend, fundamentals=fundamental(fund) if fund else None,
                      macro=macro_score(macro) if macro else None, news=news, leadership=leadership)
        missing = [k for k in FACTORS if values[k] is None and cfg["weights"][k] > 0]
        if not lead and (cfg["min_market_cap_usd"] or cfg["min_daily_dollar_volume_usd"]) and "leadership" not in missing:
            missing.append("universe screen")
        if market.prices[symbol].on(day) is None and "trend" not in missing:
            missing.append("quote")
        total = None if missing else sum((values[k] or 0)*cfg["weights"][k] for k in FACTORS)
        if screened:
            status = "screened"
        elif missing:
            status = "unrated " + ", ".join(missing)
        elif total >= cfg["entry_score"]:
            status = "entry"
        elif total >= cfg["hold_score"]:
            status = "hold"
        elif total >= cfg["exit_score"]:
            status = "review"
        else:
            status = "exit"
        result.append(Rating(symbol, company.sector, **values, total=total, status=status,
                             halftrend_signal=halftrend, halftrend_on=reversal_day,
                             events=events, report_on=fday, macro_on=mday, leadership_on=lday))
    return sorted(result, key=lambda r: (r.total is None, r.status == "screened", -(r.total or 0), r.symbol))

