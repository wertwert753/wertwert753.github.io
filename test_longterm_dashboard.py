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
