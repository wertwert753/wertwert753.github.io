import copy
import csv
import json
import math
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from stocktrader_longterm.data import Company, Market, ROOT, Series, settings
from stocktrader_longterm.engine import Account, allocation, execute, performance, session, trade
from stocktrader_longterm.model import fundamental, headline_score, latest_halftrend, news_score, rank, snapshot
from stocktrader_longterm.defense import BOND, benchmark_risk, is_defensive
from stocktrader_longterm.runner import backtest, inspect_account, paper


class ResearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cfg = settings(ROOT/"config.json")
        cls.market = Market(ROOT/"sample", cls.cfg)

    def test_defensive_rotation_and_recovery_at_next_open(self):
        market = copy.copy(self.market)
        market.prices = dict(market.prices)
        days = market.days
        i = days.index("2024-05-07")
        marks = [100.]*i + [79.,83.,89.,101.,102.]
        market.prices[self.cfg["benchmark"]] = Series((d,(v,v)) for d,v in zip(days,marks))
        acct = Account(5000, {"NVDA":[3,40]}, last_day=days[i-1])
        for offset, expected in enumerate([True,True,True,False,False]):
            d=days[i+offset]
            self.assertEqual(is_defensive(market,self.cfg,d), expected)
            _, fills, _ = session(acct,market,self.cfg,d)
            if offset == 0:
                self.assertFalse(fills)
                self.assertEqual(acct.pending["targets"],{BOND:.9})
            if offset == 1:
                self.assertEqual([f["symbol"] for f in fills],["NVDA",BOND])
                self.assertEqual(set(acct.positions),{BOND})
                self.assertTrue(all(f["signal_date"]==days[i] for f in fills))
            if offset == 4:
                self.assertEqual((fills[0]["symbol"], fills[0]["action"]), (BOND,"CLOSE"))
                self.assertNotIn(BOND,acct.positions)
        del market.prices[BOND]
        acct=Account(5000,{"NVDA":[3,40]},last_day=days[i-1])
        session(acct,market,self.cfg,days[i])
        session(acct,market,self.cfg,days[i+1])
        self.assertFalse(acct.positions)

    def test_daily_rebalance_plans_and_next_open_fills(self):
        acct = Account(100000, last_day="2024-04-26")
        session(acct, self.market, self.cfg, "2024-04-30")
        self.assertEqual(acct.pending["reason"], "daily rebalance")
        _, fills, _ = session(acct, self.market, self.cfg, "2024-05-01")
        self.assertTrue(fills)
        self.assertTrue(all(f["signal_date"] == "2024-04-30" for f in fills))
        self.assertEqual(acct.pending["reason"], "daily rebalance")
        session(acct, self.market, self.cfg, "2024-05-02")
        self.assertEqual(acct.pending["day"], "2024-05-02")
        self.assertEqual(acct.pending["reason"], "daily rebalance")

    def test_rank_weighted_bounded_and_reproducible(self):
        day = "2024-01-02"
        ranks = rank(self.market, self.cfg, day)
        self.assertEqual(ranks, rank(self.market, self.cfg, day))
        self.assertEqual(len(ranks), len(self.market.universe))
        self.assertTrue(all(a.total >= b.total for a, b in zip(ranks, ranks[1:])))
        for r in ranks:
            self.assertAlmostEqual(r.total, sum(w*getattr(r, k) for k, w in self.cfg["weights"].items()))
            for key in self.cfg["weights"]:
                self.assertTrue(0 <= getattr(r, key) <= 100)
            self.assertLessEqual(max(r.report_on, r.macro_on, r.leadership_on), day)

    def test_daily_halftrend_retains_actual_reversal_as_of_date(self):
        closes = [10, 11, 12, 13, 14, 13, 12, 11, 10, 9, 9, 9, 10]
        series = Series((f"2024-05-{i:02}", (v, v)) for i, v in enumerate(closes, 1))
        self.assertEqual(latest_halftrend(series, "2024-05-05"), (None, None))
        self.assertEqual(latest_halftrend(series, "2024-05-12"), ("SELL", "2024-05-07"))
        self.assertEqual(latest_halftrend(series, "2024-05-13"), ("BUY", "2024-05-13"))

    def test_future_data_cannot_change_any_score(self):
        day = "2021-03-01"
        cutoff = copy.copy(self.market)
        for table in ("prices", "fund", "macro", "lead", "news"):
            clipped = {}
            for key, series in getattr(self.market, table).items():
                n = series.count(day)
                clipped[key] = Series(zip(series.days[:n], series.values[:n]))
            setattr(cutoff, table, clipped)
        self.assertEqual(rank(self.market, self.cfg, day), rank(cutoff, self.cfg, day))
        self.assertEqual(benchmark_risk(self.market, self.cfg, day), benchmark_risk(cutoff, self.cfg, day))
        full_account, clipped_account = Account(100000), Account(100000)
        for session_day in self.market.days:
            if session_day > day:
                break
            self.assertEqual(session(full_account, self.market, self.cfg, session_day),
                             session(clipped_account, cutoff, self.cfg, session_day))
        self.assertEqual(full_account, clipped_account)

    def test_risk_forecasts_can_trigger_rotation_before_twenty_percent_drawdown(self):
        market = copy.copy(self.market)
        market.prices = dict(market.prices)
        # Persistent volatile swings followed by selling, within the legacy drawdown limit.
        closes = [100., 103.] * 125 + [99., 96., 93., 90.]
        days = market.days[:len(closes)]
        market.prices[self.cfg["benchmark"]] = Series((d, (p, p)) for d, p in zip(days, closes))
        self.assertIsNone(benchmark_risk(market, self.cfg, days[251]).downside_20d)
        risk = benchmark_risk(market, self.cfg, days[-1])
        self.assertGreaterEqual(risk.annualized_volatility, .20)
        self.assertGreaterEqual(risk.downside_20d, .06)
        self.assertGreaterEqual(risk.next_stress_probability, .65)
        self.assertTrue(risk.defensive)

    def test_halftrend_changes_next_open_purchase_through_combined_rank(self):
        day = "2024-05-01"
        cfg = dict(self.cfg, halftrend_share_of_trend=.20)
        totals = []
        for side in ("SELL", "BUY"):
            with patch("stocktrader_longterm.model.latest_halftrend", return_value=(side, day)):
                totals.append(rank(self.market, cfg, day)[0].total)
        self.assertAlmostEqual(totals[1] - totals[0], 5)
        cfg["entry_score"] = sum(totals) / 2
        for side in ("SELL", "BUY"):
            with patch("stocktrader_longterm.model.latest_halftrend", return_value=(side, day)):
                account = Account(cfg["initial_cash"])
                session(account, self.market, cfg, day)
                fills, _ = execute(account, self.market, cfg, "2024-05-02")
                self.assertEqual(bool(fills), side == "BUY")

    def test_filing_vintage_and_late_restatement(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path/"fundamentals.csv").write_text(
                "symbol,available_on,period_end,eps\nNVDA,2020-05-10,2020-03-31,1\n"
                "NVDA,2020-08-10,2020-06-30,2\nNVDA,2020-09-10,2020-03-31,8\n"
                "NVDA,2020-09-15,2020-06-30,3\n", encoding="utf-8")
            series = self.market.snapshots(path, "fundamentals", ["eps"], "symbol", "period_end")
            self.assertIsNone(snapshot(series, "NVDA", "2020-05-09", 180)[0])
            self.assertEqual(snapshot(series, "NVDA", "2020-05-10", 180)[0]["eps"], 1)
            self.assertEqual(snapshot(series, "NVDA", "2020-09-11", 180)[0]["eps"], 2)
            self.assertEqual(snapshot(series, "NVDA", "2020-09-15", 180)[0]["eps"], 3)
            self.assertIsNone(snapshot(series, "NVDA", "2021-01-15", 180)[0])

    def test_quality_valuation_and_missing_history(self):
        f = self.market.fund["NVDA"].values[-1][1]
        self.assertGreater(fundamental(dict(f, forward_pe=12)), fundamental(dict(f, forward_pe=60)))
        self.assertGreater(fundamental(dict(f, eps_yoy=.4)), fundamental(dict(f, eps_yoy=-.2)))
        self.assertTrue(all(r.total is None for r in rank(self.market, self.cfg, "2019-01-01")))

    def test_dynamic_membership_and_size_filter(self):
        market = copy.copy(self.market)
        market.universe = dict(market.universe)
        c = market.universe["NVDA"]
        market.universe["NVDA"] = Company(c.name, c.sector, c.country, "2020-01-01", "2022-01-31")
        cfg = dict(self.cfg, min_market_cap_usd=1e15)
        ranks = rank(market, cfg, "2024-03-01")
        self.assertNotIn("NVDA", {r.symbol for r in ranks})
        self.assertTrue(all(r.status == "screened" for r in ranks))
        self.assertEqual(allocation(ranks, Account(100000), cfg, market, "2024-03-01")[0], {})

    def test_news_duplicates_rumors_decay_and_negation(self):
        item = dict(event_id="earnings", headline="raises guidance", sentiment=100.0,
                    credibility=1., relevance=1., significance=1., impact=1., confirmation=1., rumor="0")
        day = "2024-01-02"
        def calc(items, asof=day):
            return news_score(Series([(day, x) for x in items]), asof, self.cfg)
        score, n = calc([item])
        self.assertEqual((score, n), calc([item, item]))
        self.assertGreater(score, calc([dict(item, rumor="1")])[0])
        self.assertGreater(score, calc([item], "2024-02-02")[0])
        self.assertEqual(calc([item], "2025-01-02"), (50, 0))
        self.assertGreater(headline_score("raises guidance"), headline_score("never raises guidance"))

    def test_signal_at_close_first_fill_at_next_open(self):
        a = Account(100000)
        _, first, decisions = session(a, self.market, self.cfg, "2024-05-01")
        self.assertFalse(first)
        self.assertTrue(any(row["target"] for row in decisions))
        _, fills, _ = session(a, self.market, self.cfg, "2024-05-02")
        self.assertTrue(fills)
        for fill in fills:
            self.assertEqual(fill["signal_date"], "2024-05-01")
            self.assertAlmostEqual(fill["open_price"], self.market.prices[fill["symbol"]].on("2024-05-02")[0])
            self.assertGreater(fill["fill_price"], fill["open_price"])

    def test_risk_limits_and_positive_cash_after_fill(self):
        cfg = dict(self.cfg, max_stock=.045, max_sector=.085, target_holdings=24, entry_score=0, hold_score=0, exit_score=0)
        a = Account(100000)
        session(a, self.market, cfg, "2024-05-01")
        fills, _ = execute(a, self.market, cfg, "2024-05-02")
        self.assertTrue(fills)
        prices = {s: self.market.prices[s].on("2024-05-02")[0] for s in a.positions}
        nav = a.cash + sum(p[0]*prices[s] for s, p in a.positions.items())
        sectors = {}
        for s, p in a.positions.items():
            weight = p[0]*prices[s]/nav
            self.assertLessEqual(weight, cfg["max_stock"])
            sec = self.market.universe[s].sector
            sectors[sec] = sectors.get(sec, 0) + weight
        self.assertLessEqual(max(sectors.values()), cfg["max_sector"])
        self.assertLessEqual(len(prices), cfg["target_holdings"])
        self.assertGreaterEqual(a.cash, 0)

    def test_daily_thesis_exit(self):
        a = Account(5000, {"NVDA": [2, 25]})
        cfg = dict(self.cfg, exit_score=99, hold_score=99, entry_score=99, strong_buy_score=100)
        session(a, self.market, cfg, "2024-05-01")
        _, fills, _ = session(a, self.market, cfg, "2024-05-02")
        self.assertEqual([(f["action"], f["reason"]) for f in fills], [("CLOSE", "daily thesis exit")])
        self.assertFalse(a.positions)

    def test_deferred_exit_never_fills_at_stale_price(self):
        """A held instrument stays on the books while its opening quote is missing."""
        market = SimpleNamespace(prices={"X": Series([("2024-01-02", (14, 15)), ("2024-01-04", (10, 12))])},
                                 universe={"X": Company("X", "A", "US", "2020-01-01", "")})
        a = Account(100, {"X": [2, 12]}, exits={"X": ["2024-01-02", "daily thesis exit"]}, last_day="2024-01-02")
        fills, notices = execute(a, market, self.cfg, "2024-01-03")
        self.assertEqual(fills, [])
        self.assertTrue(notices and a.exits)
        fills, _ = execute(a, market, self.cfg, "2024-01-04")
        self.assertEqual(fills[0]["open_price"], 10)
        self.assertFalse(a.positions or a.exits)

    def test_holding_horizon_and_young_incumbent_priority(self):
        day = "2024-05-01"
        rated = rank(self.market, self.cfg, day)
        top, second = rated[:2]
        cfg = dict(self.cfg, target_holdings=1)
        a = Account(100000, {second.symbol: [2, 100]}, opened_on={second.symbol: "2024-04-01"})
        self.assertIn(second.symbol, allocation(rated, a, cfg, self.market, day)[0])
        a.opened_on[second.symbol] = "2023-05-01"
        self.assertIn(top.symbol, allocation(rated, a, cfg, self.market, day)[0])
        cfg["max_hold_months"] = 12
        session(a, self.market, cfg, day)
        self.assertEqual(a.exits[second.symbol], [day, "holding horizon reached"])
        _, fills, _ = session(a, self.market, cfg, "2024-05-02")
        self.assertTrue(any(f["symbol"] == second.symbol and f["action"] == "CLOSE" for f in fills))

    def test_missing_opening_buy_is_skipped(self):
        market = SimpleNamespace(prices={"X": Series([("2024-01-02", (14, 15))])},
                                 universe={"X": Company("X", "A", "US", "2020-01-01", "")})
        a = Account(1000, pending={"targets": {"X": .05}, "frozen": [], "day": "2024-01-02"})
        fills, notes = execute(a, market, self.cfg, "2024-01-03")
        self.assertTrue(notes)
        self.assertFalse(fills or a.positions or a.pending)

    def test_realized_pnl_includes_both_costs(self):
        acct = Account(10000)
        cfg = dict(self.cfg, fee_bps=10, slippage_bps=20)
        for day, sig, qty, px in [("2024-01-03","2024-01-02",10,50), ("2024-01-04","2024-01-03",5,60)]:
            trade(acct, cfg, day, sig, "X", qty, px, "test")
        sale = trade(acct, cfg, "2024-01-05", "2024-01-04", "X", -15, 75, "test")
        self.assertAlmostEqual(sale["realized_pnl"], acct.cash-10000)
        self.assertEqual(sale["action"], "CLOSE")
        self.assertFalse(acct.positions)

    def test_metrics_drawdown_and_undefined_ratios(self):
        days = ["2020-01-01","2020-07-01","2021-01-01"]
        values = performance(days, [100, 125, 100])
        self.assertAlmostEqual(values["max_drawdown"], -.2)
        self.assertEqual(values["total_return"], 0)
        self.assertTrue(math.isfinite(values["sharpe"]))
        self.assertIsNone(performance(days, [100]*3)["sortino"])

    def test_paper_resume_matches_backtest_to_the_cent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, out = Path(tmp)/"account.sqlite3", Path(tmp)/"results"
            start, mid, end = "2024-03-01", "2024-03-15", "2024-04-05"
            paper(self.market, self.cfg, start, mid, db)
            final = paper(self.market, self.cfg, None, end, db)
            report = backtest(self.market, self.cfg, start, end, out)
            self.assertAlmostEqual(report["ending_equity"], final["equity"], places=8)
            self.assertEqual(paper(self.market, self.cfg, None, end, db)["sessions_added"], 0)
            logs = inspect_account(db, True, 1000)
            self.assertEqual(len(logs), report["fills"])
            with (out/"trades.csv").open(newline="") as f:
                rows = list(csv.DictReader(f))
            for sim, actual in zip(rows, reversed(logs)):
                self.assertEqual(sim["symbol"], actual["symbol"])
                self.assertEqual(sim["action"], actual["action"])
                self.assertAlmostEqual(float(sim["quantity"]), actual["quantity"], places=6)
                self.assertAlmostEqual(float(sim["fill_price"]), actual["fill_price"])
            self.assertEqual(len(inspect_account(db)["positions"]), final["holdings"])

    def test_paper_failure_rolls_back_all_partial_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"paper.db"
            start = "2024-04-01"
            paper(self.market, self.cfg, start, start, db)
            def failure(account, data, cfg, day):
                if day == "2024-04-03":
                    raise ValueError("interrupted")
                return session(account, data, cfg, day)
            with patch("stocktrader_longterm.runner.session", side_effect=failure), self.assertRaisesRegex(ValueError, "interrupted"):
                paper(self.market, self.cfg, None, "2024-04-03", db)
            self.assertEqual(inspect_account(db)["date"], start)
            self.assertEqual(inspect_account(db, True), [])

    def test_parallel_same_day_has_single_fill_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"paper.db"
            def advance():
                return paper(self.market, self.cfg, "2024-04-01", "2024-04-03", db)
            with ThreadPoolExecutor(2) as pool:
                futures = [pool.submit(advance) for _ in range(2)]
                results = [f.result() for f in futures]
            self.assertEqual(sorted(r["sessions_added"] for r in results), [0, 3])
            self.assertEqual(len(inspect_account(db, True, 1000)), sum(r["fills_added"] for r in results))

    def test_refuse_wrong_dataset_or_unrelated_db(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/"paper.db"
            paper(self.market, self.cfg, "2024-02-01", "2024-02-01", db)
            with self.assertRaisesRegex(ValueError, "settings changed"):
                paper(self.market, dict(self.cfg, fee_bps=1), None, "2024-02-02", db)
            other = Path(tmp)/"other.db"
            con = sqlite3.connect(other)
            con.execute("CREATE TABLE unrelated (value TEXT)")
            con.close()
            with self.assertRaisesRegex(ValueError, "expected a StockTrader"):
                paper(self.market, self.cfg, "2024-02-01", "2024-02-01", other)

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"cfg.json"
            for bad in (dict(self.cfg, max_stock=-.1), dict(self.cfg, exit_score=95),
                        dict(self.cfg, weights=dict(self.cfg["weights"], trend=.9))):
                path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ValueError):
                    settings(path)

