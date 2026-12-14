"""Research-only factor estimates from dated public market observations."""
from datetime import date, datetime, timedelta, timezone
from math import isfinite
from statistics import fmean

import yfinance as yf

from .model import headline_score, scale


def finite(value):
    try:
        number = float(value)
    except (ValueError, TypeError):
        return None
    return number if isfinite(number) else None


def earnings_factor(ticker, day, max_age):
    reports = ticker.get_earnings_dates(limit=100)
    if reports is None or reports.empty:
        return None, "No published earnings history available"
    history = {}
    for stamp, row in reports.iterrows():
        released = stamp.date()
        actual = finite(row.get("Reported EPS"))
        if released < day and actual is not None:
            history[released] = (actual, finite(row.get("EPS Estimate")))
    if not history or (day - max(history)).days > max_age:
        return None, "No recent earnings release before the selected close"
    released = max(history)
    actual, estimate = history[released]
    components = []
    labels = []
    if estimate is not None and estimate != 0:
        components.append(scale((actual - estimate) / abs(estimate), -.1, .1))
        labels.append("EPS surprise")
    comparable = [d for d in history if 330 <= (released - d).days <= 400]
    if comparable:
        prior_day = min(comparable, key=lambda d: abs((released - d).days - 365))
        prior = history[prior_day][0]
        if prior != 0:
            components.append(scale((actual - prior) / abs(prior), -.2, .4))
            labels.append("year-over-year EPS growth")
    if not components:
        return None, f"No comparable EPS estimate or prior-year EPS for {released}"
    return fmean(components), f"{' and '.join(labels)} · release {released}"


def macro_factor(day):
    histories = []
    for symbol in ("^TNX", "^IRX"):
        bars = yf.Ticker(symbol).history(start=day - timedelta(days=14), end=day,
                                         interval="1d", auto_adjust=False, timeout=10, raise_errors=True)
        yields = {idx.date(): finite(value) for idx, value in bars["Close"].items() if idx.date() < day}
        histories.append({d: value for d, value in yields.items() if value is not None})
    common = histories[0].keys() & histories[1].keys()
    if not common:
        return None, "No recent matched US Treasury yield observations"
    observed = max(common)
    spread = (histories[0][observed] - histories[1][observed]) / 100
    return scale(spread, -.015, .025), f"US 10-year minus 13-week Treasury yield proxy · {observed}"


def news_factor(ticker, day, cfg):
    cutoff = day - timedelta(days=cfg["news_days"])
    headlines = {}
    for item in ticker.get_news(count=100):
        story = item.get("content") or item
        title = story.get("title")
        stamp = story.get("pubDate") or item.get("providerPublishTime")
        if not title or not stamp:
            continue
        try:
            published = (datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, (int, float))
                         else datetime.fromisoformat(stamp.replace("Z", "+00:00"))).date()
        except (ValueError, OverflowError, OSError):
            continue
        if cutoff <= published < day:
            headlines[title] = published
    if not headlines:
        return None, "No dated headlines returned in the selected news window"
    weights = [0.5 ** ((day - d).days / cfg["news_half_life"]) for d in headlines.values()]
    signed = sum(headline_score(title) * w for title, w in zip(headlines, weights)) / (1 + sum(weights))
    return 50 + signed / 2, f"{len(headlines)} unique headlines · latest {max(headlines.values())}"


def external_factor_inputs(symbol, day, cfg):
    ticker = yf.Ticker(symbol)
    cutoff = date.fromisoformat(day)
    values, sources = {}, {}
    for name, fetch, args in (
        ("fundamentals", earnings_factor, (ticker, cutoff, cfg["report_max_days"])),
        ("macro", macro_factor, (cutoff,)),
        ("news", news_factor, (ticker, cutoff, cfg)),
    ):
        try:
            values[name], sources[name] = fetch(*args)
        except Exception:
            values[name], sources[name] = None, "Yahoo Finance data unavailable"
    return values, sources
