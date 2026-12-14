"""Dashboard API checks that use a disposable long-term paper ledger."""
import os
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from longterm_dashboard import longterm_router
from stocktrader_longterm.data import ROOT


class LongTermTabTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.account = Path(self.temp.name) / "paper.sqlite3"
        env = patch.dict(os.environ, STOCKTRADER_LONGTERM_ACCOUNT=str(self.account),
                         STOCKTRADER_LONGTERM_CONFIG=str(ROOT / "config.json"),
                         STOCKTRADER_LONGTERM_DATA=str(ROOT / "sample"))
        env.start()
        self.addCleanup(env.stop)
        self.local = True
        app = FastAPI()
        app.include_router(longterm_router(lambda: self.local))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_read_only_rankings_use_last_session(self):
        self.local = False
        res = self.client.get("/api/longterm/rankings?as_of=2024-05-05")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertFalse(data["can_run"])
        self.assertEqual(data["as_of"], "2024-05-03")
        self.assertEqual(len(data["ratings"]), 34)
        self.assertIn("Synthetic", data["dataset"]["name"])
        self.assertEqual(self.client.get("/api/longterm/portfolio").json(), {"account": None, "journal": []})
        self.assertFalse(self.account.exists())

    def test_remote_client_can_backtest_and_paper_writes_require_local_access(self):
        self.local = False
        dates = {"start": "2024-05-01", "end": "2024-05-03"}
        result = self.client.post("/api/longterm/backtest", json=dates)
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()["curve"][-1]["date"], dates["end"])
        paper = self.client.post("/api/longterm/paper", json={"through": dates["end"]})
        self.assertEqual(paper.status_code, 403)
        self.assertFalse(self.account.exists())

    def test_research_matches_rankings_and_reports_risk_at_selected_close(self):
        day = "2024-05-05"
        params = {"symbol": " nvda ", "as_of": day}
        result = self.client.get("/api/longterm/research", params=params)
        result.raise_for_status()
        data = result.json()
        rankings = self.client.get("/api/longterm/rankings", params={"as_of": day}).json()
        ranked = next(r for r in rankings["ratings"] if r["symbol"] == "NVDA")
        self.assertEqual(data["rating"]["total"], ranked["total"])
        self.assertEqual(data["signal"], ranked["signal"])
        self.assertEqual(data["as_of"], "2024-05-03")
        forecast = data["forecast"]
        self.assertEqual(forecast["origin"], data["as_of"])
        self.assertEqual(forecast["sessions"], list(range(1, 21)))
        self.assertAlmostEqual(forecast["volatility"][0], data["risks"][0]["annualized_volatility"])
        self.assertAlmostEqual(forecast["stress"][0], data["risks"][0]["next_stress_probability"])
        price = forecast["price"]
        self.assertTrue(all(lo <= mid <= hi for lo, mid, hi in zip(price["low"], price["median"], price["high"])))
        self.assertAlmostEqual(max(0, 1 - price["low"][-1] / price["close"]), data["risks"][0]["downside_20d"])
        self.assertEqual([r["symbol"] for r in data["risks"]], ["NVDA", "ACWI"])
        for risk in data["risks"]:
            self.assertEqual(risk["quote_day"], data["as_of"])
            self.assertGreater(risk["annualized_volatility"], 0)
            self.assertGreaterEqual(risk["downside_20d"], 0)
            self.assertTrue(0 <= risk["next_stress_probability"] <= 1)
        params["as_of"] = rankings["first"]
        early = self.client.get("/api/longterm/research", params=params).json()
        self.assertIsNone(early["rating"]["total"])
        self.assertIsNone(early["forecast"]["price"])
        self.assertIsNone(early["forecast"]["stress"])
        self.assertIsNone(early["risks"][0]["downside_20d"])
        self.assertFalse(self.account.exists())

    @patch("longterm_dashboard.yf.Ticker")
    def test_research_unlisted_symbol_uses_provider_and_handles_missing_history(self, ticker):
        import pandas as pd
        days = pd.bdate_range(end="2015-02-20", periods=300)
        close = [50 + i * .1 for i in range(len(days))]
        frame = pd.DataFrame({k: close for k in ("Open", "Close", "High", "Low")}, index=days)
        ticker.return_value.history.return_value = frame
        ticker.return_value.get_earnings_dates.return_value = pd.DataFrame(
            {"Reported EPS": [1, 1.2, 99], "EPS Estimate": [1, 1.2, 1]},
            index=pd.to_datetime(["2014-02-10", "2015-02-10", "2015-02-23"]))
        ticker.return_value.get_news.return_value = [
            {"content": {"title": "Company raises guidance", "pubDate": "2015-02-18T14:00:00Z"}},
            {"content": {"title": "Company cuts guidance", "pubDate": "2015-02-23T14:00:00Z"}}]
        params = {"symbol": " shop.to ", "as_of": "2015-02-22"}
        response = self.client.post("/api/longterm/research", params=params)
        response.raise_for_status()
        data = response.json()
        self.assertEqual(data["as_of"], "2015-02-20")
        for name in data["weights"]:
            self.assertTrue(0 <= data["rating"][name] <= 100)
            self.assertIn(name, data["factor_sources"])
        self.assertIn("2015-02-10", data["factor_sources"]["fundamentals"])
        self.assertIn("1 unique headlines", data["factor_sources"]["news"])
        self.assertEqual(len(data["forecast"]["price"]["median"]), 20)
        self.assertTrue(data["universe_added"])
        again = self.client.post("/api/longterm/research", params=params)
        self.assertFalse(again.json()["universe_added"])
        from longterm_dashboard import model_inputs
        market, _ = model_inputs()
        self.assertTrue(market.universe["SHOP.TO"].active(date.today().isoformat()))
        self.assertFalse(market.universe["SHOP.TO"].active("2015-02-22"))
        self.assertIsNotNone(data["rating"]["trend"])
        self.assertAlmostEqual(data["rating"]["total"], sum(
            data["rating"][name] * w for name, w in data["weights"].items()))
        ticker.return_value.get_news.side_effect = RuntimeError("feed unavailable")
        partial = self.client.get("/api/longterm/research", params=params).json()
        self.assertIsNone(partial["rating"]["news"])
        self.assertIsNone(partial["rating"]["total"])
        self.assertIsNotNone(partial["rating"]["fundamentals"])
        self.assertEqual([r["symbol"] for r in data["risks"]], ["SHOP.TO", "ACWI"])
        self.assertIsNotNone(data["risks"][0]["downside_20d"])
        ticker.return_value.history.return_value = frame.iloc[:0]
        params["symbol"] = "UNKNOWN"
        self.assertEqual(self.client.post("/api/longterm/research", params=params).status_code, 404)
        self.assertNotIn("UNKNOWN", model_inputs()[0].universe)
        self.assertFalse(self.account.exists())

    def test_backtest_and_resumed_paper_portfolio_match(self):
        start, end = "2024-05-01", "2024-05-08"
        replay = self.client.post("/api/longterm/backtest", json={"start": start, "end": end}).json()
        self.assertFalse(self.account.exists())
        self.assertEqual(replay["curve"][-1]["date"], end)
        self.assertEqual(set(replay["report"]["benchmarks"]), {replay["benchmark"], replay["comparison"]})
        self.client.post("/api/longterm/paper", json={"start": start, "through": "2024-05-02"}).raise_for_status()
        self.client.post("/api/longterm/paper", json={"through": end}).raise_for_status()
        state = self.client.get("/api/longterm/portfolio").json()
        self.assertAlmostEqual(state["account"]["equity"], replay["report"]["ending_equity"])
        self.assertTrue(state["journal"])
        self.assertEqual(self.client.post("/api/longterm/paper", json={"through": end}).json()["fills_added"], 0)

    def test_invalid_dates_report_an_error_without_creating_account(self):
        self.assertEqual(self.client.get("/api/longterm/rankings?as_of=2100-01-01").status_code, 400)
        bad = self.client.post("/api/longterm/paper", json={"start":"2024-05-03", "through":"2024-05-01"})
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(self.account.exists())

    def test_current_date_replays_only_available_sessions(self):
        today = date.today()
        meta = self.client.get("/api/longterm/rankings").json()
        self.assertEqual(meta["backtest_end"], today.isoformat())
        dates = {"start": meta["last"], "end": meta["backtest_end"]}
        result = self.client.post("/api/longterm/backtest", json=dates)
        result.raise_for_status()
        self.assertEqual(result.json()["report"]["requested_end"], today.isoformat())
        self.assertEqual(result.json()["report"]["end"], meta["last"])
        dates["end"] = (today + timedelta(days=1)).isoformat()
        self.assertEqual(self.client.post("/api/longterm/backtest", json=dates).status_code, 400)
