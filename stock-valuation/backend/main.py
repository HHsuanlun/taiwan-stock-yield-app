from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .data.providers import FixtureProvider, LiveStockProvider
from .models.schemas import HistoricalPoint, ValuationRequest, ValuationResult
from .ranking import RankingService
from .valuation.valuation_engine import calculate

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
provider = LiveStockProvider(cache_seconds=21600)
fixture_provider = FixtureProvider()
app = FastAPI(title="台股估值實驗室 API", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://private-taiwan-stock-valuation.huang820414de.chatgpt.site"],
    allow_methods=["GET"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


def require_ticker(ticker: str) -> str:
    try:
        return provider.resolve(ticker)
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


def stock_data(query: str):
    ticker = require_ticker(query)
    try:
        return ticker, provider.get_snapshot(ticker), provider.get_history(ticker), provider.get_forecasts(ticker)
    except Exception as error:
        if ticker == "2881":
            return ticker, fixture_provider.get_snapshot(ticker), fixture_provider.get_history(ticker), fixture_provider.get_forecasts(ticker)
        raise HTTPException(status_code=422, detail=f"{ticker} 資料不足，暫時無法完成估值：{error}") from error


def ranking_valuation(ticker: str):
    _, snapshot_data, history_data, forecast_data = stock_data(ticker)
    return calculate(snapshot_data, history_data, forecast_data, {})


# Keep interactive stock lookup responsive on free public data sources. A full
# market scan runs only after the user presses the dedicated button.
ranking_service = RankingService(
    ranking_valuation,
    cache_seconds=86400,
    snapshot_path=ROOT / "backend" / "data" / "ranking_snapshot.json",
)
market_reference_service = RankingService(
    ranking_valuation,
    tickers=(),
    cache_seconds=86400,
    market_candidate_loader=provider.market_screen_candidates,
    snapshot_path=ROOT / "backend" / "data" / "market_reference_snapshot.json",
)


@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


@app.get("/api/ranking")
def ranking():
    return ranking_service.get()


@app.get("/api/ranking/market")
def market_ranking():
    """Run the broader market screen only after an explicit user request."""
    return market_reference_service.get()


@app.get("/api/stocks/{ticker}/snapshot")
def snapshot(ticker: str):
    return stock_data(ticker)[1]


@app.get("/api/stocks/{ticker}/history", response_model=list[HistoricalPoint])
def history(ticker: str):
    return stock_data(ticker)[2]


@app.get("/api/stocks/{ticker}/valuation", response_model=ValuationResult)
def valuation(ticker: str):
    _, snapshot_data, history_data, forecast_data = stock_data(ticker)
    return calculate(snapshot_data, history_data, forecast_data, {})


@app.post("/api/valuation", response_model=ValuationResult)
def custom_valuation(request: ValuationRequest):
    ticker, snapshot_data, history_data, forecast_data = stock_data(request.ticker)
    return calculate(
        snapshot_data,
        history_data,
        forecast_data,
        request.model_dump(),
    )
