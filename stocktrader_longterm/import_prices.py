"""Build the long-term research dataset from adjusted daily Yahoo Finance bars."""
import csv
import json
import tempfile
from datetime import date
from pathlib import Path

import yfinance as yf

from .data import HISTORY, Market, ROOT, settings
from .defense import BOND


START = "2010-01-01"


def build(destination=HISTORY):
    if destination.exists():
        raise ValueError(f"Dataset already exists at {destination}")
    cfg = settings(ROOT / "config.json")
    sample = ROOT / "sample"
    with (sample / "universe.csv").open(newline="", encoding="utf-8-sig") as source:
        universe = list(csv.DictReader(source))
    symbols = [cfg["benchmark"], cfg["comparison"], BOND, *(r["symbol"] for r in universe)]
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        folder = Path(tmp) / "data"
        folder.mkdir()
        first = {}
        with (folder / "prices.csv").open("w", newline="", encoding="utf-8") as output:
            writer = csv.writer(output)
            writer.writerow(("date", "symbol", "open", "close", "high", "low"))
            for symbol in symbols:
                # The exclusive end excludes a partially formed daily candle.
                bars = yf.Ticker(symbol).history(start=START, end=date.today().isoformat(),
                                                 interval="1d", auto_adjust=True, raise_errors=True)
                bars = bars[["Open", "Close", "High", "Low"]].dropna().sort_index()
                if bars.empty:
                    raise ValueError(f"No historical quotes for {symbol}")
                first[symbol] = bars.index[0].date().isoformat()
                for day, values in zip(bars.index, bars.itertuples(index=False, name=None)):
                    writer.writerow((day.date().isoformat(), symbol, *values))
        for row in universe:
            row["active_from"] = first[row["symbol"]]
            row["active_to"] = ""
        with (folder / "universe.csv").open("w", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=universe[0].keys())
            writer.writeheader()
            writer.writerows(universe)
        for name in ("fundamentals", "leadership", "macro", "news"):
            with (sample / f"{name}.csv").open(encoding="utf-8-sig") as source:
                (folder / f"{name}.csv").write_text(source.readline(), encoding="utf-8")
        meta = dict(name="Yahoo Finance adjusted daily prices (price history only)", currency="USD",
                    session="US trading sessions", live_eligible=False,
                    description="Current research universe. Historical non-price factors are unavailable.")
        (folder / "dataset.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
        market = Market(folder, cfg)
        if market.days[0] != "2010-01-04":
            raise ValueError(f"Expected benchmark coverage from January 4, 2010, got {market.days[0]}")
        folder.rename(destination)
        print(f"{len(symbols)} symbols, {len(market.days)} sessions, {market.days[0]} through {market.days[-1]}")


if __name__ == "__main__":
    build()
