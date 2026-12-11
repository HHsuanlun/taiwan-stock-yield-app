"""Zero-dependency local server for previewing the valuation MVP."""

from __future__ import annotations

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

from backend.data.providers import COMMON_STOCKS, FixtureProvider, LiveStockProvider
from backend.ranking import RankingService
from backend.valuation.valuation_engine import calculate, classify
from backend.valuation.annualized_eps import calculate_references

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
PROVIDER = LiveStockProvider(cache_seconds=21600)
FIXTURE = FixtureProvider()
RANKING_SNAPSHOT = ROOT / "backend" / "data" / "ranking_snapshot.json"
REFERENCE_SNAPSHOT = json.loads(RANKING_SNAPSHOT.with_name("valuation_reference_snapshot.json").read_text(encoding="utf-8"))
_closing_cache = (0, {})
_stock_closing_cache = {}


def stock_close(ticker, force=False):
    cached = _stock_closing_cache.get(ticker)
    now = time.monotonic()
    if cached and now - cached[0] < (10 if force else 300):
        return cached[1]
    today = datetime.now(timezone(timedelta(hours=8))).date()
    month = today.replace(day=1)
    for target in (month, month - timedelta(days=1)):
        query = urlencode({"date": target.strftime("%Y%m01"), "stockNo": ticker, "response": "json"})
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?{query}"
        try:
            with urlopen(Request(url, headers={"User-Agent": "TaiwanStockValuation/3.1"}), timeout=3) as response:
                body = json.load(response)
            if body.get("stat") != "OK":
                continue
            quotes = []
            for row in body.get("data", []):
                try:
                    year, month_number, day = map(int, row[0].split("/"))
                    trade_date = date(year + 1911, month_number, day)
                    close = float(row[6].replace(",", ""))
                    if trade_date <= today and close > 0:
                        quotes.append((trade_date, close))
                except (IndexError, ValueError, TypeError):
                    continue
            if quotes:
                trade_date, close = max(quotes)
                result = {"ticker": ticker, "close": close, "date": trade_date.isoformat(), "stale": False}
                _stock_closing_cache[ticker] = (time.monotonic(), result)
                return result
        except (OSError, ValueError):
            continue
    return {**cached[1], "stale": True} if cached else None


def closing_quotes(force=False):
    global _closing_cache
    fetched, quotes = _closing_cache
    if fetched and time.monotonic() - fetched < (10 if force else 300):
        return quotes
    try:
        request = Request("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL",
                          headers={"User-Agent": "TaiwanStockValuation/3.1"})
        with urlopen(request, timeout=3) as response:
            rows = json.load(response)
        latest = {}
        for row in rows:
            try:
                day = str(row["Date"])
                price = float(row["ClosingPrice"].replace(",", ""))
                if len(day) == 7 and price > 0:
                    latest[row["Code"]] = (price, date(int(day[:3]) + 1911, int(day[3:5]), int(day[5:])).isoformat())
            except (KeyError, ValueError, TypeError):
                continue
        quotes = latest or quotes
    except Exception:
        pass
    _closing_cache = (time.monotonic(), quotes)
    return quotes


def refresh_ranking_prices(payload):
    quotes = closing_quotes()
    rows = payload["rows"]
    today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    def latest_quote(row):
        ticker = str(row["ticker"])
        bulk = quotes.get(ticker)
        if bulk and bulk[1] == today:
            return bulk
        direct = stock_close(ticker)
        if direct and (not bulk or direct["date"] >= bulk[1]):
            return direct["close"], direct["date"]
        return bulk

    with ThreadPoolExecutor(max_workers=4) as pool:
        latest = list(pool.map(latest_quote, rows))
    for row, quote in zip(rows, latest):
        if quote:
            price, day = quote
            fair = row["fair_value"]
            row.update(current_price=price, price_date=day,
                       upside_pct=round((fair / price - 1) * 100, 2),
                       classification=classify(price / fair))
    payload["rows"].sort(key=lambda row: row["upside_pct"], reverse=True)
    for rank, row in enumerate(payload["rows"], 1):
        row["rank"] = rank
    return payload


def load_stock(query):
    ticker = PROVIDER.resolve(str(query))
    try:
        return ticker, PROVIDER.get_snapshot(ticker), PROVIDER.get_history(ticker), PROVIDER.get_forecasts(ticker)
    except Exception:
        if ticker == "2881":
            return ticker, FIXTURE.get_snapshot(ticker), FIXTURE.get_history(ticker), FIXTURE.get_forecasts(ticker)
        raise


def ranking_valuation(ticker):
    _, snapshot, history, forecast = load_stock(ticker)
    return calculate(snapshot, history, forecast, {})


RANKING = RankingService(
    ranking_valuation,
    cache_seconds=86400,
    market_candidate_loader=PROVIDER.market_screen_candidates,
    snapshot_path=ROOT / "backend" / "data" / "ranking_snapshot.json",
)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(FRONTEND), **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, max-age=0")
        if self.headers.get("Origin") == "https://private-taiwan-stock-valuation.huang820414de.chatgpt.site":
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Vary", "Origin")
        super().end_headers()

    def send_json(self, payload, status=200):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        path = url.path
        if path.startswith("/api/valuation-reference/"):
            ticker = path.rsplit("/", 1)[-1]
            if ticker not in REFERENCE_SNAPSHOT:
                return self.send_json({"detail": "尚未建立這檔股票的公告資料"}, 404)
            eps, annual_eps, dividend, multiples = REFERENCE_SNAPSHOT[ticker]
            monthly = ticker == "2891"
            result = calculate_references(
                year=2026, announced_month=11 if monthly else 9, cumulative_eps=eps,
                dividend_year=2025, annual_eps=annual_eps, cash_dividend=dividend,
                year_end_pe=dict(zip(range(2021, 2026), multiples)),
            )
            # Use only realized FVOCI from the exact same cumulative period.
            realized = {
                "2881": (8.76, "https://www.fubon.com/financialholdings/news/news_1261207_610047.htm"),
                "2882": (8.07, "https://www.cathayholdings.com/holdings/-/media/75fa4b959889480e8513e30cbf2340ad.pdf?sc_lang=zh-tw#page=64"),
                "2891": (3.73, "https://money.udn.com/money/story/5613/9932804"),
            }.get(ticker)
            if realized:
                fvoci, source = realized
                annualized_fvoci = fvoci * 12 / result["announced_month"]
                projected = result["projected_cash_dividend"] + annualized_fvoci * result["actual_payout_rate"]
                result["fvoci"] = {"cumulative_per_share": fvoci, "source": source, "projected_cash_dividend": projected,
                                   "yield_reference_price": projected / result["yield_target"]}
            return self.send_json({
                **result, "ticker": ticker, "company_name": COMMON_STOCKS[ticker],
                "eps_publication_date": "2026-12-10" if monthly else None,
                "eps_kind": "月度自結" if monthly else "第三季財報",
                "inputs_as_of": "2026-12-11",
                "sources": {
                    "monthly_eps": "https://mops.twse.com.tw/mops/web/t05st01" if monthly else "https://openapi.twse.com.tw/v1/opendata/t187ap06_L_fh",
                    "annual_eps": "https://mopsov.twse.com.tw/mops/web/ajax_t163sb04?encodeURIComponent=1&step=1&firstin=1&TYPEK=sii&year=114&season=04",
                    "cash_dividend": "https://openapi.twse.com.tw/v1/opendata/t187ap45_L",
                    "historical_pe": "https://www.twse.com.tw/zh/trading/historical/bwibbu.html",
                },
            })
        if path.startswith("/api/quote/"):
            ticker = path.removeprefix("/api/quote/")
            if not ticker.isascii() or not ticker.isdigit() or not 4 <= len(ticker) <= 6:
                return self.send_json({"detail": "股票代號格式錯誤"}, 400)
            quote = stock_close(ticker, force=parse_qs(url.query).get("refresh") == ["1"])
            if quote:
                return self.send_json(quote)
            return self.send_json({"detail": "官方上市收盤價暫時無法取得"}, 503)
        if path == "/":
            self.path = "/index.html"
            return super().do_GET()
        if path.startswith("/static/"):
            self.path = path.removeprefix("/static")
            return super().do_GET()
        if path == "/api/ranking":
            try:
                if RANKING_SNAPSHOT.exists():
                    return self.send_json(refresh_ranking_prices(json.loads(RANKING_SNAPSHOT.read_text(encoding="utf-8"))))
                return self.send_json(RANKING.get())
            except Exception as exc:
                return self.send_json({"detail": f"排行榜暫時無法載入：{exc}"}, 503)
        if path.startswith("/api/stocks/"):
            parts = path.strip("/").split("/")
            try:
                ticker, snapshot, history, forecast = load_stock(parts[2])
                force = parse_qs(url.query).get("refresh") == ["1"]
                direct = stock_close(ticker, force=force)
                quote = (direct["close"], direct["date"]) if direct else None
                if not direct or direct["stale"]:
                    bulk = closing_quotes(force=force).get(ticker)
                    if bulk and (not quote or bulk[1] > quote[1]):
                        quote = bulk
                if quote:
                    snapshot = {**snapshot, "current_price": quote[0], "as_of": quote[1], "price_source": "TWSE 官方收盤"}
                if parts[3] == "snapshot": return self.send_json(snapshot)
                if parts[3] == "history": return self.send_json(history)
                if parts[3] == "valuation": return self.send_json(calculate(snapshot, history, forecast, {}))
            except Exception as exc:
                return self.send_json({"detail": str(exc)}, 422)
        if path.startswith("/api/"):
            return self.send_json({"detail": "MVP 目前僅提供 2881 富邦金固定測試資料"}, 404)
        return super().do_GET()

    def do_POST(self):
        if urlparse(self.path).path != "/api/valuation":
            return self.send_json({"detail": "找不到此 API"}, 404)
        try:
            size = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(size) or b"{}")
            return self.send_json(self.valuation(payload))
        except (ValueError, json.JSONDecodeError) as exc:
            return self.send_json({"detail": str(exc)}, 400)

    @staticmethod
    def valuation(overrides):
        _, snapshot, history, forecast = load_stock(overrides.get("ticker", "2881"))
        return calculate(
            snapshot, history, forecast,
            overrides,
        )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    print(f"台股估值比較：http://127.0.0.1:{port}")
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
