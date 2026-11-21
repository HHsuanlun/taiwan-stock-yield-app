"""Zero-dependency local server for previewing the valuation MVP."""

from __future__ import annotations

import json
import os
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from backend.data.providers import FixtureProvider, LiveStockProvider
from backend.ranking import RankingService
from backend.valuation.valuation_engine import calculate

ROOT = Path(__file__).resolve().parent
FRONTEND = ROOT / "frontend"
PROVIDER = LiveStockProvider(cache_seconds=21600)
FIXTURE = FixtureProvider()
RANKING_SNAPSHOT = ROOT / "backend" / "data" / "ranking_snapshot.json"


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
        path = urlparse(self.path).path
        if path == "/":
            self.path = "/index.html"
            return super().do_GET()
        if path.startswith("/static/"):
            self.path = path.removeprefix("/static")
            return super().do_GET()
        if path == "/api/ranking":
            try:
                if RANKING_SNAPSHOT.exists():
                    return self.send_json(json.loads(RANKING_SNAPSHOT.read_text(encoding="utf-8")))
                return self.send_json(RANKING.get())
            except Exception as exc:
                return self.send_json({"detail": f"排行榜暫時無法載入：{exc}"}, 503)
        if path.startswith("/api/stocks/"):
            parts = path.strip("/").split("/")
            try:
                _, snapshot, history, forecast = load_stock(parts[2])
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
