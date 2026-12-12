"""Benchmark risk forecasts at each session close, shared by live and paper allocation."""
from dataclasses import dataclass
from functools import lru_cache
from math import exp, log, sqrt

import numpy as np

BOND = "SGOV"
BOND_WEIGHT = .90


@dataclass(frozen=True)
class BenchmarkRisk:
    defensive: bool = False
    annualized_volatility: float | None = None
    downside_20d: float | None = None
    next_stress_probability: float | None = None


def next_stress_probability(observed, prior):
    """Forward-only Gaussian Markov filter with calm and stressed daily returns."""
    calm_sigma, stress_sigma = .008, .022
    log_odds = (log(prior / (1 - prior)) + log(calm_sigma / stress_sigma)
                + .5 * (((observed - .0004) / calm_sigma) ** 2
                        - ((observed + .001) / stress_sigma) ** 2))
    posterior = 1 / (1 + exp(-max(-700, min(700, log_odds))))
    return .02 * (1 - posterior) + .94 * posterior


@lru_cache(maxsize=1)
def _block_starts():
    # Common random numbers keep adjacent forecasts comparable and replays deterministic.
    return np.random.default_rng(1729).integers(0, 252 - 5 + 1, size=(512, 4))


@lru_cache(maxsize=8)
def _history(series):
    closes = np.asarray([bar[1] for bar in series.values])
    returns = np.diff(np.log(closes))
    cumulative = np.concatenate(([0.], np.cumsum(returns)))
    five_day_blocks = cumulative[5:] - cumulative[:-5]
    variance = .01 ** 2
    stress = .25
    defensive = False
    states = []
    for i, close in enumerate(closes):
        if i:
            observed = float(returns[i - 1])
            # Fixed-parameter GARCH(1,1), with 1% long-run daily volatility.
            variance = .02 * .01 ** 2 + .08 * observed ** 2 + .90 * variance
            stress = next_stress_probability(observed, stress)
        volatility = sqrt(252 * variance) if i else None
        downside = None
        if i >= 252:
            blocks = five_day_blocks[i - 252 + _block_starts()]
            paths = np.expm1(blocks.sum(axis=1))
            downside = max(0., -float(np.quantile(paths, .05)))
        if i >= 251:
            high = max(closes[i-251:i+1])
            average = closes[i-199:i+1].mean()
            severe = close <= .80 * high
            forecast_stress = (downside is not None and downside >= .06
                               and volatility >= .20 and stress >= .65)
            if close < average and (severe or forecast_stress):
                defensive = True
            elif close >= .90 * high and close >= average:
                defensive = False
        states.append(BenchmarkRisk(defensive, volatility, downside, stress if i else None))
    return states


def price_risk(series, day):
    """Return the forecast at the last observed close through day."""
    n = series.count(day)
    return _history(series)[n-1] if n else BenchmarkRisk()


def benchmark_risk(market, cfg, day):
    return price_risk(market.prices[cfg["benchmark"]], day)


def is_defensive(market, cfg, day):
    return benchmark_risk(market, cfg, day).defensive
