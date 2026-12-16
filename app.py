from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from getpass import getpass
import os
from dashboard_auth import install as install_auth
from pathlib import Path
from dotenv import load_dotenv

from fastapi import FastAPI, HTTPException
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from pydantic import BaseModel, Field

from trading_service import TradingService
from longterm_dashboard import longterm_router
from daily_simulator import DailySimulator
from daily_production import DailyProduction

APP_DIR = Path(__file__).resolve().parent
load_dotenv(APP_DIR / "dashboard.env")
load_dotenv(APP_DIR / "finnhub.env")
load_dotenv(APP_DIR / "tastytrade.env")
load_dotenv(APP_DIR / "massive.env")
service = TradingService(APP_DIR / "trading_dashboard.sqlite3")
daily_sim = DailySimulator(APP_DIR / "daily_news_paper.sqlite3")
daily_live = DailyProduction(service, daily_sim)
refresh_lock = asyncio.Lock()


async def refresh_worker():
    while True:
        started = asyncio.get_running_loop().time()
        try:
            async with refresh_lock:
                try:
                    await asyncio.to_thread(service.ensure_automation)
                except Exception as exc:
                    service.last_error = f"Automatic connection failed: {exc}"
                await asyncio.to_thread(service.refresh)
        except Exception as exc:
            service.last_error = f"Refresh failed: {exc}"
        await asyncio.sleep(max(0, 5 - (asyncio.get_running_loop().time() - started)))


async def sentiment_worker():
    while True:
        try:
            from sentiment_scheduler import run_due_sentiment
            await asyncio.to_thread(run_due_sentiment, APP_DIR / "trading_dashboard.sqlite3")
        except Exception as exc:
            service.last_error = f"Scheduled sentiment analysis failed: {exc}"
        await asyncio.sleep(30)


async def daily_worker():
    while True:
        try:
            await asyncio.to_thread(daily_sim.step)
        except Exception as exc:
            daily_sim.message = f"Daily simulator will retry in one minute. {exc}"
            await asyncio.sleep(60)
        else:
            await asyncio.sleep(5)


async def longterm_connection_worker():
    while not service.longterm_client:
        try:
            def connect():
                with service.capital.guard():
                    client, account, _ = service.broker_connection("Production")
                    service.longterm_client, service.longterm_account = client, account
            await asyncio.to_thread(connect)
        except Exception as exc:
            service.longterm_connection_error = str(exc)
            await asyncio.sleep(30)


async def daily_production_worker():
    while True:
        try:
            await asyncio.to_thread(daily_live.run)
        except Exception as exc:
            daily_live.error = str(exc)
        await asyncio.sleep(15)


@asynccontextmanager
async def lifespan(_app):
    if not os.getenv("STOCKTRADER_PASSWORD"):
        raise RuntimeError("Set STOCKTRADER_PASSWORD before starting the server.")
    environment = os.getenv("STOCKTRADER_ENVIRONMENT", "Production")
    service.configure({"environment": environment})
    service.snapshot["environment"] = environment
    tasks = [asyncio.create_task(worker()) for worker in
             (service.finnhub_feed.run, service.finnhub_feed.backfill_minutes,
              *(feed.run for feed in service.dxlink_feeds.values()), refresh_worker, sentiment_worker,
              daily_worker, daily_production_worker, longterm_connection_worker)]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="StockTrader", docs_url=None, redoc_url=None, lifespan=lifespan)


def signed_in(request: Request):
    return request.state.authenticated


install_auth(app)
app.include_router(longterm_router(signed_in, service))


class Controls(BaseModel):
    settings: dict = Field(default_factory=dict)
    action: str = "refresh"
    production_ack: bool = False
    virtual_equity: float | None = None
    symbol: str | None = None
    target_environment: str | None = None
    target_account: str | None = None


class SentimentRequest(BaseModel):
    symbols: list[str]
    per_symbol: int = 3
    lookback_days: int = 1


@app.get("/", response_class=HTMLResponse)
def home():
    return HTMLResponse((APP_DIR / "stocktrader.html").read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/favicon.ico")
def get_favicon():
    return FileResponse("favicon.ico")

@app.get("/api/daily-simulator")
def daily_simulator_state():
    return daily_sim.snapshot()


class DailyControl(BaseModel):
    action: str
    account: str | None = None
    reserve: float | None = None
    confirmation: str = ""


@app.get("/api/daily-trader/production")
def daily_production_state():
    return {**daily_live.state, "error": daily_live.error}


@app.post("/api/daily-trader/production")
def daily_production_control(request: DailyControl):
    try:
        return daily_live.control(request.action, request.account, request.reserve, request.confirmation)
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/state")
def get_state(request: Request, view: str | None = None):
    if view is not None and view not in {"Production", "Sandbox"}:
        raise HTTPException(400, "Unknown dashboard view.")
    return {**service.dashboard_view(view or service.settings["environment"]), "period_options": service.settings["periods"],
            "data_provider": service.settings["data_provider"], "selected_interval": service.settings["interval"],
            "access_mode": "authenticated"}


@app.post("/api/settings")
async def update_settings(request: Controls):
    async with refresh_lock:
        previous_environment = service.settings["environment"]
        try:
            service.configure(request.settings)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if service.settings["environment"] != previous_environment:
            snapshot = await asyncio.to_thread(service.refresh)
            return {"ok": True, "snapshot": snapshot}
    return {"ok": True}


@app.post("/api/controls")
async def controls(request: Controls):
    try:
        async with refresh_lock:
            if request.action in {"close_position", "close_all_positions"}:
                if (request.target_environment != service.settings["environment"] or
                        request.target_account != service.account_number):
                    raise HTTPException(409, "The selected account changed. Refresh the dashboard.")
                symbol = (request.symbol or "").strip() if request.action == "close_position" else None
                if symbol == "":
                    raise HTTPException(400, "Choose an open position.")
                result = await asyncio.to_thread(service.close_all_positions, symbol, confirm_live=request.production_ack)
                snapshot = await asyncio.to_thread(service.refresh)
                return {"result": result, "snapshot": snapshot}
            service.configure(request.settings)
            if request.action == "set_virtual_equity":
                if request.virtual_equity is None:
                    raise HTTPException(400, "Enter a virtual equity amount.")
                await asyncio.to_thread(service.set_virtual_equity, request.virtual_equity)
                result = {"virtual_equity": request.virtual_equity}
            elif request.action != "refresh":
                raise HTTPException(400, "Unknown action.")
            else:
                result = None
            snapshot = await asyncio.to_thread(service.refresh)
        return {"result": result, "snapshot": snapshot}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.get("/api/sentiment/universe")
def sentiment_universe():
    symbols = list(service.observed_symbols or [])
    return {"symbols": symbols}


@app.post("/api/sentiment")
def sentiment(request: SentimentRequest):
    from article_sentiment import fetch_stock_articles, score_articles
    from sentiment_store import save_sentiment_snapshot
    symbols = list(dict.fromkeys(s.strip().upper() for s in request.symbols if s.strip()))
    if not symbols:
        raise HTTPException(400, "Choose at least one stock.")
    try:
        articles, errors = fetch_stock_articles(symbols, per_symbol=max(1, min(8, request.per_symbol)),
                                                lookback_days=max(1, min(30, request.lookback_days)))
    except Exception as exc:
        raise HTTPException(502, f"Finnhub article fetch failed: {exc}") from exc
    scores, scoring_error = {}, ""
    if articles:
        try:
            scores = score_articles(articles)
        except Exception as exc:
            scoring_error = str(exc)
    saved = save_sentiment_snapshot(APP_DIR / "trading_dashboard.sqlite3", articles, scores) if scores else 0
    grouped={}
    for article in articles:
        score=scores.get(article["article_id"])
        if score: grouped.setdefault(article["symbol"],[]).append(score)
    summary=[]
    for symbol, values in grouped.items():
        mean=sum(v["score"] for v in values)/len(values)
        confidence=sum(v["confidence"] for v in values)/len(values)
        summary.append({"symbol":symbol,"average_score":round(mean,1),
                        "mean_confidence":round(confidence,1),"articles":len(values),
                        "tone":"Positive" if mean>=20 else "Negative" if mean<=-20 else "Neutral"})
    return {"articles": [{**article, **scores.get(article["article_id"], {})} for article in articles],
            "summary":summary,"fetch_errors": errors,"scoring_error":scoring_error,"saved_symbols": saved,
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


if __name__ == "__main__":
    if not os.getenv("STOCKTRADER_PASSWORD"):
        os.environ["STOCKTRADER_PASSWORD"] = getpass("Choose a StockTrader dashboard password: ")
    import uvicorn
    uvicorn.run(app, 
                host=os.getenv("STOCKTRADER_HOST", "0.0.0.0"),
                port=int(os.getenv("STOCKTRADER_PORT", "8000")),
                timeout_keep_alive=6000,
                timeout_graceful_shutdown=30,
                workers=1,
                reload=False,
                access_log=False)
