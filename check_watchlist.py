"""Screen the local watchlist using the shared tastytrade filter."""
import sys

from tastytrade_stock_filter import (
    check_watchlist as _check_watchlist, filter_tradeable_stocks, screen_stocks,
    main as _filter_main,
)


WATCHLIST = [
    "BTQ",
    "GEMI",
    "TDIC",
    "CAPR",
    "RAYA",
    "SEAT",
    "AREC",
    "PMVP",
    "ALGS",
    "RXT",
    "ENVX",
    "SPRY",
    "DPRO",
    "RCAT",
    "POET",
    "ASPI",
    "CCCC",
    "DDD",
    "LCID", "BTDR", "IBRX", "SOUN", "COTY",
    "QS", "UWMC", "WOOF", "NXDR", "SABR",
    "GT", "UAA", "MBLY", "FLO",
        "BBAI",
    "ACHR",
    "JOBY",
    "RIVN",
    "LCID",
    "HOOD",
    "COIN",
    "META",
    "MSFT",
    "GOOGL",
    "MU",
    "SNDK",
    "AVGO",
    "VALE",
    "PFE",
    "UBER",
    "HIMS"
]


def check_watchlist(symbols=None, **options):
    return _check_watchlist(WATCHLIST if symbols is None else symbols, **options)


def main():
    return _filter_main(default_symbols=WATCHLIST)


if __name__ == "__main__":
    sys.exit(main())
