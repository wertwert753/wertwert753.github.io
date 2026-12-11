import os
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from dashboard_auth import install
from longterm_dashboard import longterm_router, ROOT


class DashboardAccessTests(unittest.TestCase):
    def test_login_required_for_backtest_from_every_address(self):
        app = FastAPI()
        install(app)
        app.include_router(longterm_router(lambda: True))
        dates = {"start": "2024-05-01", "end": "2024-05-03"}
        path = "/api/longterm/backtest"
        with patch.dict(os.environ, STOCKTRADER_PASSWORD="test-password",
                        STOCKTRADER_LONGTERM_DATA=str(ROOT / "sample")):
            for address in ("127.0.0.1", "192.0.2.10"):
                with self.subTest(address=address), TestClient(
                    app, client=(address, 5000), base_url="https://dashboard.test",
                    follow_redirects=False
                ) as client:
                    self.assertEqual(client.get("/").headers["location"], "/login")
                    self.assertEqual(client.post(path, json=dates).status_code, 401)
                    self.assertEqual(client.post("/login", data={"password": "bad"}).status_code, 401)
                    login = client.post("/login", data={"password": "test-password"})
                    self.assertEqual(login.status_code, 303)
                    self.assertIn("HttpOnly", login.headers["set-cookie"])
                    self.assertIn("Secure", login.headers["set-cookie"])
                    rejected = client.post(path, json=dates, headers={"Origin": "https://other.test"})
                    self.assertEqual(rejected.status_code, 403)
                    result = client.post(path, json=dates)
                    self.assertEqual(result.json()["curve"][-1]["date"], dates["end"])
                    client.post("/logout")
                    self.assertEqual(client.post(path, json=dates).status_code, 401)
