"""Run with python -m stocktrader_longterm from the repository root."""
import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .data import Market, ROOT, default_backtest_data, settings
from .model import rank
from .defense import BOND, BOND_WEIGHT, is_defensive
from .runner import backtest, inspect_account, paper


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m stocktrader_longterm",
                                     description="Long-term stock research and local paper simulation")
    parser.add_argument("--config", type=Path, default=ROOT/"config.json")
    parser.add_argument("--data", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    ranking = sub.add_parser("rank", help="rank the configured universe at a session close")
    ranking.add_argument("--as-of", metavar="YYYY-MM-DD")
    ranking.add_argument("--limit", type=int, default=15)
    ranking.add_argument("--json", action="store_true", help="include source dates and unrated reasons")
    replay = sub.add_parser("backtest", help="replay dated inputs and write research reports")
    replay.add_argument("--start")
    replay.add_argument("--end")
    replay.add_argument("--out", type=Path, help="new report directory")
    account = sub.add_parser("paper", help="create or advance a simulated account through a date")
    account.add_argument("--start", help="first session for a new account")
    account.add_argument("--through", help="last date to process (inclusive)")
    status = sub.add_parser("status", help="show paper equity, holdings and average cost")
    journal = sub.add_parser("journal", help="show paper fills, fees, reasons and realized P&L")
    journal.add_argument("--limit", type=int, default=20)
    for cmd in (account, status, journal):
        cmd.add_argument("--account", type=Path, default=ROOT/"output"/"paper.sqlite3")
    args = parser.parse_args(argv)
    try:
        if hasattr(args, "limit") and args.limit < 1:
            raise ValueError("--limit must be positive")
        if args.command in ("status", "journal"):
            result = inspect_account(args.account, args.command == "journal", getattr(args, "limit", 20))
        else:
            cfg = settings(args.config)
            default_data = default_backtest_data() if args.command == "backtest" else ROOT / "sample"
            market = Market(args.data or default_data, cfg)
            if args.command == "rank":
                day = market.session_on_or_before(args.as_of)
                ratings = rank(market, cfg, day)[:args.limit]
                defensive = is_defensive(market, cfg, day)
                if not args.json:
                    print(f"{market.meta['name']} | closing scores {day}")
                    if defensive:
                        print(f"Defensive allocation: exit stocks, target {BOND_WEIGHT:.0%} in {BOND} when quoted.")
                    print("Symbol      Total  Trend   Fund  Macro   News   Lead  Status")
                    for r in ratings:
                        vals = (r.total, r.trend, r.fundamentals, r.macro, r.news, r.leadership)
                        nums = " ".join(f"{v:6.1f}" if v is not None else "    --" for v in vals)
                        print(f"{r.symbol:<10}{nums}  {r.signal(cfg) if r.total is not None else r.status}")
                    return 0
                result = dict(dataset=market.meta["name"], as_of=day, defensive=defensive,
                              bond_symbol=BOND, bond_target=BOND_WEIGHT if defensive else 0.,
                              ratings=[dict(**r.row(), signal=r.signal(cfg)) for r in ratings])
            elif args.command == "paper":
                result = paper(market, cfg, args.start, args.through or market.days[-1], args.account)
            else:
                out = args.out or ROOT/"output"/datetime.now().strftime("backtest-%Y%m%d-%H%M%S-%f")
                result = backtest(market, cfg, args.start or market.days[0], args.end, out)
                result["report_directory"] = str(out.resolve())
        print(json.dumps(result, indent=2, allow_nan=False))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"StockTrader: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

