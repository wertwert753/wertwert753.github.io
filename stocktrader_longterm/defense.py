"""Point-in-time defensive allocation based on the configured global benchmark."""
from functools import lru_cache

BOND = "SGOV"
BOND_WEIGHT = .90


@lru_cache(maxsize=8)
def _history(series):
    closes = [bar[1] for bar in series.values]
    defensive = False
    states = []
    for i, close in enumerate(closes):
        if i >= 251:
            high = max(closes[i-251:i+1])
            average = sum(closes[i-199:i+1])/200
            if close <= .80*high and close < average:
                defensive = True
            elif close >= .90*high and close >= average:
                defensive = False
        states.append(defensive)
    return states


def is_defensive(market, cfg, day):
    series = market.prices[cfg["benchmark"]]
    n = series.count(day)
    return n > 0 and _history(series)[n-1]
