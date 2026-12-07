"""Reproduce the bundled fictional observations, using only the standard library."""
import argparse
import csv
import json
import math
import random
from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path

from .data import FUND, LEAD, MACRO, NEWS


# US-quoted symbols illustrate businesses headquartered in different countries.
COMPANIES = [
    ("NVDA", "NVIDIA", "Technology", "US"), ("AMD", "AMD", "Technology", "US"),
    ("AVGO", "Broadcom", "Technology", "US"), ("MSFT", "Microsoft", "Technology", "US"),
    ("AAPL", "Apple", "Technology", "US"), ("TSM", "TSMC", "Technology", "TW"),
    ("ASML", "ASML", "Technology", "NL"), ("SAP", "SAP", "Technology", "DE"),
    ("GOOGL", "Alphabet", "Communication", "US"), ("TMUS", "T-Mobile US", "Communication", "US"),
    ("NTES", "NetEase", "Communication", "CN"), ("AMZN", "Amazon", "Consumer discretionary", "US"),
    ("TM", "Toyota", "Consumer discretionary", "JP"), ("SONY", "Sony", "Consumer discretionary", "JP"),
    ("NVO", "Novo Nordisk", "Health care", "DK"), ("NVS", "Novartis", "Health care", "CH"),
    ("AZN", "AstraZeneca", "Health care", "GB"), ("JNJ", "Johnson & Johnson", "Health care", "US"),
    ("JPM", "JPMorgan Chase", "Financials", "US"), ("HSBC", "HSBC", "Financials", "GB"),
    ("RY", "Royal Bank of Canada", "Financials", "CA"), ("HDB", "HDFC Bank", "Financials", "IN"),
    ("UL", "Unilever", "Consumer staples", "GB"), ("PG", "Procter & Gamble", "Consumer staples", "US"),
    ("DEO", "Diageo", "Consumer staples", "GB"), ("CAT", "Caterpillar", "Industrials", "US"),
    ("UNP", "Union Pacific", "Industrials", "US"), ("CP", "Canadian Pacific Kansas City", "Industrials", "CA"),
    ("BHP", "BHP", "Materials", "AU"), ("RIO", "Rio Tinto", "Materials", "GB"),
    ("SHEL", "Shell", "Energy", "GB"), ("TTE", "TotalEnergies", "Energy", "FR"),
    ("NEE", "NextEra Energy", "Utilities", "US"), ("ENB", "Enbridge", "Energy", "CA"),
]


def write(folder, name, header, data):
    with (folder / (name + ".csv")).open("w", encoding="utf-8", newline="") as f:
        out = csv.writer(f, lineterminator="\n")
        out.writerow(header)
        out.writerows(data)


def generate(folder, end=None):
    end = end or date.today()
    folder.mkdir(parents=True, exist_ok=False)
    meta = {"name": "Synthetic global leaders demo v1", "currency": "USD",
            "session": "Shared US-session proxy, weekdays only",
            "description": "All prices, financial figures, news, leadership assessments and benchmark paths are fictional."}
    (folder/"dataset.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    write(folder, "universe", "symbol name sector country active_from active_to".split(),
          [(*c, "2018-01-01", "") for c in COMPANIES])
    rng = random.Random(78123)
    symbols = ["ACWI", "SPY"] + [c[0] for c in COMPANIES]
    last = {s: 40 + i*3.0 for i, s in enumerate(symbols)}
    prices, fund, macro, lead, news = [], [], [], [], []
    d, t = date(2019, 1, 1), 0
    while d <= end:
        if d.weekday() < 5:
            market_move = .00034 + .0008*math.sin(t/112) + rng.gauss(0, .006)
            for i, s in enumerate(symbols):
                extra = ((.00020 + .00085*math.sin(t/160 + i*.53) + rng.gauss(0, .006))
                         if i >= 2 else (.00006 + rng.gauss(0, .001) if i == 1 else 0))
                opening = last[s]*math.exp(rng.gauss(0, .002))
                last[s] *= math.exp(market_move + extra)
                prices.append((d.isoformat(), s, round(opening, 4), round(last[s], 4)))
            # Fictional bond ETF quotes independent of the equity generator's random stream.
            bond_open = 100 + .004*(t % 21)
            prices.append((d.isoformat(), "SGOV", round(bond_open, 4), round(bond_open + .003, 4)))
            if t % 7 == 0:
                for i in range(t//7 % 3, len(COMPANIES), 3):
                    s = COMPANIES[i][0]
                    sign = math.sin(t/90 + i*.8)
                    headline = f"{s} raises guidance" if sign >= 0 else f"{s} cuts guidance"
                    score = "" if i % 5 == 0 else round(80*sign, 2)
                    news.append((s, d.isoformat(), f"{s}-{t}", headline, score, int(i%11==0),
                                 .9, .8, 1, .8, .85))
            t += 1
        if d.day == monthrange(d.year, d.month)[1]:
            k = (d.year-2019)*12 + d.month
            cycle = math.sin(k/7)
            for i, region in enumerate(["GLOBAL", "US", "CN", "JP", "GB", "TW", "CA", "IN"]):
                swing = math.sin(k/8 + i*.2)
                macro.append([region, d+timedelta(days=12), d, *[round(x, 5) for x in
                              (.025+.018*swing, .029+.012*cycle, .006*cycle,
                               .012+.01*swing, -.002-.007*swing, 51+4*swing)]])
            if d.month % 3 == 0:
                for i, (s, _, _, _) in enumerate(COMPANIES):
                    v = math.sin(k/6 + i*.53)
                    q = (math.sin(i*2.1)+1)/2
                    vals = (.14+.13*v, .20+.26*v, .16+.24*v, .18+.14*q, .14+.11*q,
                            17+15*q+4*v, .045+.06*v, .4+.6*v, .3+.6*q, .055+.05*q, .005-.02*v)
                    fund.append([s, d+timedelta(days=35+i%12), d, *[round(x, 5) for x in vals]])
                    if d.month in (3, 9):
                        lead.append([s, d+timedelta(days=40), *[round(65+18*q+9*math.sin(k/9+i+j), 2)
                                                                  for j in range(len(LEAD))],
                                     round(45e9*(1+8*q+.3*v)), round(95e6*(1+3*q+.4*v))])
        d += timedelta(days=1)
    write(folder, "prices", ("date", "symbol", "open", "close"), prices)
    write(folder, "fundamentals", ["symbol", "available_on", "period_end", *FUND], fund)
    write(folder, "macro", ["region", "available_on", "period_end", *MACRO], macro)
    write(folder, "leadership", ["symbol", "available_on", *LEAD, "market_cap_usd", "daily_dollar_volume_usd"], lead)
    write(folder, "news", ["symbol", "available_on", "event_id", "headline", "sentiment", "rumor", *NEWS], news)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="new sample directory")
    parser.add_argument("--end", type=date.fromisoformat, help="last calendar date (default: today)")
    args = parser.parse_args()
    generate(args.directory, args.end)

