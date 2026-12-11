# StockTrader

The standalone long-term paper investment program runs with `python -m stocktrader_longterm rank`. Its [README](stocktrader_longterm/README.md) covers the five-factor model, configurable universe, historical replay, paper account and test suite.

This repository contains the StockTrader FastAPI application. See [README_StockTrader.md](README_StockTrader.md) for setup and operating details.

Install dependencies with `python -m pip install -r requirements.txt`, then run `python app.py`. Enter a dashboard password at the terminal prompt or configure `STOCKTRADER_PASSWORD` before launch. The dashboard listens on port `8000` by default.
