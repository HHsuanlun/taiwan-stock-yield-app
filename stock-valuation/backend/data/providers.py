from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from statistics import mean, median
from threading import Lock
from typing import Protocol
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class StockDataProvider(Protocol):
    def get_snapshot(self, ticker: str) -> dict: ...

    def get_history(self, ticker: str) -> list[dict]: ...

    def get_forecasts(self, ticker: str) -> dict: ...


FINMIND_API = "https://api.finmindtrade.com/api/v4/data"
NAME_SOURCES = (
    "https://openapi.twse.com.tw/v1/opendata/t187ap03_L",
    "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O",
)
MARKET_MULTIPLE_SOURCES = (
    "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL",
    "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis",
)
COMMON_STOCKS = {
    "2880": "華南金", "2881": "富邦金", "2882": "國泰金", "2883": "凱基金",
    "2884": "玉山金", "2885": "元大金", "2886": "兆豐金", "2887": "台新新光金",
    "2890": "永豐金", "2891": "中信金", "2892": "第一金", "5880": "合庫金",
    "0050": "元大台灣50", "0056": "元大高股息",
}
ETF_TICKERS = {"0050", "0056"}
FVOCI_DISTRIBUTION_ASSUMPTIONS = {
    "2881": {
        "as_of": "2026-09",
        "reported_eps_ytd": 8.80,
        "adjusted_retained_earnings_per_share_ytd": 17.56,
        "fvoci_per_share_ytd": 8.76,
        "fvoci_per_share_low": 8.76,
        "fvoci_per_share_base": 10.22,
        "fvoci_per_share_high": 11.68,
        "payout_rate": 0.508,
        "payout_basis": "採富邦金最近一年度普通股現金股利／正式EPS約50.8%，並假設FVOCI採相同配發率",
        "source": "富邦金2026年前9月：正式EPS 8.80元；含已實現FVOCI對保留盈餘影響每股17.56元；年度情境由9個月實績至直線年化",
    },
    "2882": {
        "as_of": "2026-09",
        "reported_eps_ytd": 6.94,
        "adjusted_retained_earnings_per_share_ytd": 15.01,
        "fvoci_per_share_ytd": 8.07,
        "fvoci_per_share_low": 8.07,
        "fvoci_per_share_base": 9.42,
        "fvoci_per_share_high": 10.76,
        "payout_rate": 0.496,
        "payout_basis": "採國泰金2026年現金股利3.5元／2025正式EPS7.06元約49.6%，並假設FVOCI採相同配發率",
        "source": "國泰金2026年前9月：正式EPS 6.94元；含已實現FVOCI對保留盈餘影響每股15.01元；年度情境由9個月實績至直線年化",
    },
    "2883": {
        "as_of": "2026-10",
        "reported_eps_ytd": 2.29,
        "adjusted_retained_earnings_per_share_ytd": 5.79,
        "fvoci_per_share_ytd": 3.50,
        "fvoci_per_share_low": 3.50,
        "fvoci_per_share_base": 3.85,
        "fvoci_per_share_high": 4.20,
        "payout_rate": 0.57,
        "payout_basis": "採凱基金公司公告最近一年度普通股現金股息配發率57%，並假設FVOCI採相同配發率",
        "source": "凱基金2026年前10月：正式EPS 2.29元；FVOCI處分利益602.57億元，依公告獲利與EPS換算每股約3.50元；年度情境由10個月實績至直線年化",
    },
    "2891": {
        "as_of": "2026-10",
        "reported_eps_ytd": 3.45,
        "adjusted_retained_earnings_per_share_ytd": 7.57,
        "fvoci_per_share_ytd": 4.12,
        "fvoci_per_share_low": 4.12,
        "fvoci_per_share_base": 4.53,
        "fvoci_per_share_high": 4.94,
        "payout_rate": 0.632,
        "payout_basis": "假設 FVOCI 與近年正式 EPS 採相同 63.2% 配發率",
        "source": "中信金2026年前10月自結：正式EPS 3.45元；含已實現FVOCI對保留盈餘影響每股7.57元",
    }
}
PEER_GROUPS = {
    "bank": ("2880", "2884", "2886", "2887", "2890", "2891", "2892", "5880"),
    "insurance": ("2881", "2882"),
    "securities": ("2883", "2885"),
}
PEER_GROUP_BY_TICKER = {ticker: group for group, tickers in PEER_GROUPS.items() for ticker in tickers}
MAINSTREAM_RECOMMENDATION_TICKERS = {
    "1102", "1301", "1303", "2002", "2303", "2324", "2356", "2357",
    "2382", "2603", "2801", "2880", "2881", "2882", "2883", "2884",
    "2885", "2886", "2887", "2890", "2891", "2892", "5876", "5880",
    "6505", "9904", "9910", "9921", "9945",
}


class LiveStockProvider:
    """No-cost provider: TWSE/TPEx official multiples and Yahoo prices."""

    def __init__(self, cache_seconds: int = 900):
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, dict]] = {}
        self._names: tuple[float, dict[str, dict]] | None = None
        self._peer_cache: dict[str, tuple[float, dict]] = {}
        self._peer_locks = {group: Lock() for group in PEER_GROUPS}
        self._peer_executor = ThreadPoolExecutor(max_workers=1)
        self._peer_jobs = {}
        self._official_cache: dict[tuple[str, str], dict[str, list[dict]]] = {}
        self._history_diagnostics: dict[str, dict] = {}
        self._lock = Lock()

    @staticmethod
    def _json(url: str, timeout: int = 20):
        last_error = None
        for attempt in range(4):
            request = Request(url, headers={"User-Agent": "TaiwanStockValuation/3.1"})
            try:
                with urlopen(request, timeout=timeout) as response:
                    return json.loads(response.read().decode("utf-8"))
            except HTTPError as exc:
                last_error = exc
                if exc.code != 429 and exc.code < 500:
                    raise
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                delay = min(float(retry_after), 6.0) if retry_after and retry_after.replace(".", "", 1).isdigit() else min(0.75 * (2 ** attempt), 6.0)
            except (URLError, TimeoutError) as exc:
                last_error = exc
                delay = min(0.75 * (2 ** attempt), 6.0)
            if attempt < 3:
                time.sleep(delay)
        raise last_error

    @staticmethod
    def _bundled_history(ticker: str) -> list[dict]:
        try:
            payload = json.loads(Path(__file__).with_name("annual_history_snapshot.json").read_text(encoding="utf-8"))
            return payload.get(ticker, {}).get("rows", [])
        except (OSError, ValueError, TypeError):
            return []

    def _api(self, dataset: str, ticker: str, start_date: str) -> list[dict]:
        # Official exchange data is primary and requires no API key. FinMind is
        # retained only as a last fallback for temporary exchange interruptions.
        try:
            rows = self._official_history(ticker, start_date).get(dataset, [])
            if rows:
                return rows
        except Exception:
            pass
        try:
            query = urlencode({"dataset": dataset, "data_id": ticker, "start_date": start_date})
            payload = self._json(f"{FINMIND_API}?{query}")
            rows = payload.get("data")
            if payload.get("status") == 200 and isinstance(rows, list) and rows:
                return rows
        except Exception:
            pass
        raise ValueError(f"證交所／櫃買中心未回傳 {ticker} 的 {dataset}")

    def _yahoo_monthly_history(self, ticker: str, start_date: str) -> tuple[list[dict], str]:
        start = int(datetime.fromisoformat(start_date).timestamp())
        query = urlencode({"period1": start, "period2": int(time.time()) + 86400, "interval": "1mo", "events": "history"})
        candidates = []
        for suffix in (".TW", ".TWO"):
            try:
                payload = self._json(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}{suffix}?{query}", 20)
                result = payload.get("chart", {}).get("result", [None])[0]
                timestamps = result.get("timestamp", []) if result else []
                quote = result.get("indicators", {}).get("quote", [{}])[0] if result else {}
                closes, volumes = quote.get("close", []), quote.get("volume", [])
                rows = []
                for index, stamp in enumerate(timestamps):
                    close = self._positive(closes[index] if index < len(closes) else None)
                    if close:
                        monthly_volume = volumes[index] if index < len(volumes) else None
                        rows.append({"date": date.fromtimestamp(stamp).isoformat(), "close": close, "Trading_Volume": monthly_volume / 20 if monthly_volume else None})
                if rows:
                    candidates.append((rows, suffix))
            except Exception:
                continue
        if candidates:
            return max(candidates, key=lambda item: len(item[0]))
        raise ValueError(f"Yahoo Finance 未回傳 {ticker} 的免費歷史月價")

    def _twse_year_multiple(self, ticker: str, year: int) -> dict | None:
        query_month = date.today().month if year == date.today().year else 12
        url = f"https://www.twse.com.tw/exchangeReport/BWIBBU?response=json&date={year:04d}{query_month:02d}01&stockNo={ticker}"
        payload = self._json(url, 20)
        fields = payload.get("fields", [])
        try:
            pe_index, pb_index = fields.index("本益比"), fields.index("股價淨值比")
            yield_index = fields.index("殖利率(%)")
        except ValueError:
            return None
        valid = []
        for row in payload.get("data", []):
            if len(row) <= max(pe_index, pb_index, yield_index):
                continue
            pe, pb = self._positive(row[pe_index]), self._positive(row[pb_index])
            if pe and pb:
                valid.append({"PER": pe, "PBR": pb, "dividend_yield": self._positive(row[yield_index]), "official_date": str(row[0])})
        return valid[-1] if valid else None

    def _twse_year_price(self, ticker: str, year: int) -> dict | None:
        query_month = date.today().month if year == date.today().year else 12
        url = f"https://www.twse.com.tw/exchangeReport/STOCK_DAY?response=json&date={year:04d}{query_month:02d}01&stockNo={ticker}"
        payload = self._json(url, 20)
        valid = []
        for row in payload.get("data", []):
            close = self._positive(str(row[6]).replace(",", ""))
            if close:
                volume = self._positive(str(row[1]).replace(",", ""))
                valid.append({"close": close, "Trading_Volume": volume})
        return valid[-1] if valid else None

    def _tpex_year_multiple(self, ticker: str, year: int) -> dict | None:
        target = date.today() if year == date.today().year else date(year, 12, 31)
        while target.weekday() >= 5:
            target -= timedelta(days=1)
        for _ in range(3):
            url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/peQryDate?date={target.isoformat().replace('-', '/')}&id=&response=json"
            payload = self._json(url, 25)
            tables = payload.get("tables", [])
            rows = tables[0].get("data", []) if tables else []
            match = next((row for row in rows if str(row[0]).strip() == ticker), None)
            if match:
                pe, pb = self._positive(match[2]), self._positive(match[6])
                if pe and pb:
                    return {"PER": pe, "PBR": pb, "dividend_yield": self._positive(match[5]), "official_date": tables[0].get("date")}
            target -= timedelta(days=1)
            while target.weekday() >= 5:
                target -= timedelta(days=1)
        return None

    def _tpex_year_price(self, ticker: str, year: int) -> dict | None:
        query_month = date.today().month if year == date.today().year else 12
        url = f"https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock?code={ticker}&date={year:04d}/{query_month:02d}/01&id=&response=json"
        payload = self._json(url, 25)
        tables = payload.get("tables", [])
        rows = tables[0].get("data", []) if tables else []
        valid = []
        for row in rows:
            close = self._positive(str(row[6]).replace(",", ""))
            if close:
                lots = self._positive(str(row[1]).replace(",", ""))
                valid.append({"close": close, "Trading_Volume": lots * 1000 if lots else None})
        return valid[-1] if valid else None

    def _official_history(self, ticker: str, start_date: str) -> dict[str, list[dict]]:
        cache_key = (ticker, start_date[:4])
        if cache_key in self._official_cache:
            return self._official_cache[cache_key]
        years = list(range(int(start_date[:4]), date.today().year + 1))
        try:
            listed = self._twse_year_multiple(ticker, date.today().year) is not None
        except Exception:
            listed = False
        price_loader = self._twse_year_price if listed else self._tpex_year_price
        multiple_loader = self._twse_year_multiple if listed else self._tpex_year_multiple
        prices_by_year, multiples_by_year = {}, {}
        transient_failures = set()

        # TWSE/TPEx currently rejects simultaneous requests from some shared
        # Render IPs. Load one year at a time and retry once so one temporary
        # 429/5xx response cannot erase the stock's entire history.
        for year in years:
            for kind, loader, target in (
                ("price", price_loader, prices_by_year),
                ("multiple", multiple_loader, multiples_by_year),
            ):
                try:
                    value = loader(ticker, year)
                    if value:
                        target[year] = value
                except Exception:
                    transient_failures.add((year, kind))
            time.sleep(0.12)

        # Yahoo is a free, independent price channel. It can replace missing
        # year-end STOCK_DAY observations while official P/E/P/B remains the
        # accounting anchor.
        missing_price_years = [year for year in years if year not in prices_by_year]
        if missing_price_years:
            try:
                yahoo_rows, _ = self._yahoo_monthly_history(ticker, start_date)
                yahoo_by_year = {}
                for row in yahoo_rows:
                    yahoo_by_year[int(row["date"][:4])] = row
                for year in missing_price_years:
                    row = yahoo_by_year.get(year)
                    if row:
                        prices_by_year[year] = {"close": row["close"], "Trading_Volume": row.get("Trading_Volume")}
            except Exception:
                pass

        # A bundled last-known-good official snapshot survives Render restarts
        # and prevents a temporary 429 from being mislabelled as missing data.
        for row in self._bundled_history(ticker):
            year = int(row["year"])
            prices_by_year.setdefault(year, {"close": row["close"], "Trading_Volume": None})
            multiples_by_year.setdefault(year, {
                "PER": row["pe"], "PBR": row["pb"],
                "dividend_yield": row.get("dividend_yield"), "official_date": str(year),
            })

        annual = {
            year: (prices_by_year[year], multiples_by_year[year])
            for year in years if year in prices_by_year and year in multiples_by_year
        }
        unresolved = [year for year in years if year not in annual]
        self._history_diagnostics[ticker] = {
            "transient_failures": sorted({year for year, _ in transient_failures}),
            "unresolved_years": unresolved,
            "complete_years": sorted(annual),
        }
        price_rows, multiple_rows = [], []
        for year in sorted(annual):
            price, multiple = annual[year]
            synthetic_date = (date.today() if year == date.today().year else date(year, 12, 31)).isoformat()
            price_rows.append({"date": synthetic_date, "close": price["close"], "Trading_Volume": price.get("Trading_Volume")})
            multiple_rows.append({"date": synthetic_date, "PER": multiple["PER"], "PBR": multiple["PBR"], "dividend_yield": multiple.get("dividend_yield")})
        result = {"TaiwanStockPrice": price_rows, "TaiwanStockPER": multiple_rows}
        self._official_cache[cache_key] = result
        return result

    def _yahoo_latest_price(self, ticker: str) -> tuple[float, str] | None:
        period1 = int(time.time()) - 14 * 86400
        for suffix in (".TW", ".TWO"):
            query = urlencode({"period1": period1, "period2": int(time.time()) + 86400, "interval": "1d"})
            try:
                payload = self._json(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}{suffix}?{query}", 10)
                result = payload.get("chart", {}).get("result", [None])[0]
                timestamps = result.get("timestamp", []) if result else []
                closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", []) if result else []
                valid = [(stamp, self._positive(close)) for stamp, close in zip(timestamps, closes) if self._positive(close)]
                if valid:
                    stamp, close = valid[-1]
                    return close, date.fromtimestamp(stamp).isoformat()
            except Exception:
                continue
        return None

    def stock_catalog(self) -> dict[str, dict]:
        if self._names and time.time() - self._names[0] < 86400:
            return self._names[1]
        with self._lock:
            if self._names and time.time() - self._names[0] < 86400:
                return self._names[1]
            result: dict[str, dict] = {code: {"name": name, "industry": "ETF" if code in ETF_TICKERS else "金融"} for code, name in COMMON_STOCKS.items()}
            for url in NAME_SOURCES:
                try:
                    for row in self._json(url, 8):
                        code = str(row.get("公司代號", row.get("SecuritiesCompanyCode", row.get("Code", "")))).strip()
                        name = str(row.get("公司簡稱", row.get("CompanyAbbreviation", row.get("Name", "")))).strip()
                        industry = str(row.get("產業別", row.get("SecuritiesIndustryCode", row.get("產業類別", "台股")))).strip()
                        if code and name:
                            result[code] = {"name": name, "industry": industry or "台股"}
                except Exception:
                    continue
            if not result:
                raise ValueError("目前無法取得證交所／櫃買中心股票名單")
            self._names = (time.time(), result)
            return result

    def resolve(self, query: str) -> str:
        value = query.strip().upper().removesuffix(".TW").removesuffix(".TWO")
        catalog = self.stock_catalog()
        if value in catalog:
            return value
        exact = [code for code, item in catalog.items() if item["name"].casefold() == value.casefold()]
        if len(exact) == 1:
            return exact[0]
        partial = [code for code, item in catalog.items() if value and value.casefold() in item["name"].casefold()]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            choices = "、".join(f"{code} {catalog[code]['name']}" for code in partial[:6])
            raise ValueError(f"名稱符合多檔股票，請輸入代號：{choices}")
        raise ValueError(f"找不到台股代號或名稱：{query}")

    def market_screen_candidates(self, per_bucket: int = 8) -> dict:
        """Free two-stage market screen using official latest P/E and P/B data.

        All positive-multiple listed/OTC common stocks enter the broad screen.
        The cheapest P/E, P/B and blended buckets advance to the expensive
        ten-year valuation pass, keeping the public API workload practical.
        """
        rows, dates = [], []
        for index, url in enumerate(MARKET_MULTIPLE_SOURCES):
            payload = self._json(url, 20)
            for item in payload:
                if index == 0:
                    code, name = str(item.get("Code", "")), str(item.get("Name", ""))
                    pe, pb, report_date = item.get("PEratio"), item.get("PBratio"), item.get("Date")
                    current_yield = item.get("DividendYield")
                else:
                    code, name = str(item.get("SecuritiesCompanyCode", "")), str(item.get("CompanyName", ""))
                    pe, pb, report_date = item.get("PriceEarningRatio"), item.get("PriceBookRatio"), item.get("Date")
                    current_yield = item.get("YieldRatio")
                pe, pb, current_yield = self._positive(pe), self._positive(pb), self._positive(current_yield)
                if not (code.isdigit() and len(code) == 4 and pe and pb):
                    continue
                if code not in MAINSTREAM_RECOMMENDATION_TICKERS:
                    continue
                if not (3 <= pe <= 50 and 0.2 <= pb <= 8):
                    continue
                rows.append({"ticker": code, "name": name, "pe": pe, "pb": pb, "current_yield": current_yield or 0})
                if report_date:
                    dates.append(str(report_date))
        finalists = sorted(rows, key=lambda row: (row["pe"] / 20 + row["pb"] / 2, -row["current_yield"]))
        return {
            "universe_total": len(rows),
            "eligible_total": len(rows),
            "finalists": finalists,
            "as_of": max(dates) if dates else None,
            "method": "大型常見且具流動性的台股池，經正 P/E／正 P/B 初篩，再以十年 P/E＋P/B 模型及配息／成交量條件精算",
        }

    @staticmethod
    def _positive(value):
        try:
            number = float(value)
            return number if number > 0 else None
        except (TypeError, ValueError):
            return None

    def _peer_pb_series(self, ticker: str, start_date: str) -> dict:
        cached = self._official_cache.get((ticker, start_date[:4]), {}).get("TaiwanStockPER")
        rows = cached or [
            {**row, "date": str(year)}
            for year in range(int(start_date[:4]), date.today().year + 1)
            if (row := self._twse_year_multiple(ticker, year))
        ]
        yearly = {}
        latest = None
        for row in rows:
            pb = self._positive(row.get("PBR"))
            if pb:
                latest = pb
                yearly[int(row["date"][:4])] = pb
        return {"ticker": ticker, "latest": latest, "yearly": yearly}

    def peer_regime(self, ticker: str) -> dict | None:
        group = PEER_GROUP_BY_TICKER.get(ticker)
        if not group:
            return None
        cached = self._peer_cache.get(group)
        if cached and time.time() - cached[0] < 3600:
            return cached[1]
        with self._peer_locks[group]:
            cached = self._peer_cache.get(group)
            if cached and time.time() - cached[0] < 3600:
                return cached[1]
            start = str(date.today() - timedelta(days=365 * 7))
            series = []
            with ThreadPoolExecutor(max_workers=4) as pool:
                futures = {pool.submit(self._peer_pb_series, code, start): code for code in PEER_GROUPS[group]}
                for future in as_completed(futures):
                    try:
                        series.append(future.result())
                    except Exception:
                        continue
            current_values = [item["latest"] for item in series if item["latest"]]
            years = range(date.today().year - 5, date.today().year)
            annual_medians = []
            for year in years:
                values = [item["yearly"].get(year) for item in series if item["yearly"].get(year)]
                if values:
                    annual_medians.append(median(values))
            if len(current_values) < 2 or len(annual_medians) < 3:
                return None
            current_median = median(current_values)
            historical_median = median(annual_medians)
            ratio = current_median / historical_median if historical_median else 1.0
            above_history = 0
            for item in series:
                history = list(item["yearly"].values())[-5:]
                if item["latest"] and history and item["latest"] > median(history):
                    above_history += 1
            breadth = above_history / len(series)
            confirmed = len(series) >= max(2, len(PEER_GROUPS[group]) // 2) and breadth >= 0.60
            raw_factor = 0.70 + 0.30 * ratio if confirmed else 1.0
            factor = min(1.10, max(0.90, raw_factor))
            result = {"group": group, "peer_count": len(series), "current_median_pb": current_median, "historical_5y_median_pb": historical_median, "regime_ratio": ratio, "breadth": breadth, "confirmed": confirmed, "adjustment_factor": factor, "confidence": "Medium" if confirmed else "Low"}
            self._peer_cache[group] = (time.time(), result)
            return result

    def _load(self, ticker: str) -> dict:
        cached = self._cache.get(ticker)
        if cached and time.time() - cached[0] < self.cache_seconds:
            return cached[1]
        if ticker in ETF_TICKERS:
            raise ValueError(f"{ticker} 是 ETF，沒有公司 EPS、BPS、ROE，因此不適用本頁的 P/E／P/B 股票估值模型；可至殖利率網站查詢配息與殖利率。")
        start = str(date.today() - timedelta(days=365 * 11))
        prices = self._api("TaiwanStockPrice", ticker, start)
        multiples = self._api("TaiwanStockPER", ticker, start)
        price_by_date = {row.get("date"): self._positive(row.get("close")) for row in prices}
        observations = []
        for row in multiples:
            close = price_by_date.get(row.get("date"))
            pe, pb = self._positive(row.get("PER")), self._positive(row.get("PBR"))
            if close and pe and pb:
                observations.append({"date": row["date"], "close": close, "pe": pe, "pb": pb, "eps": close / pe, "bps": close / pb})
        if not observations:
            raise ValueError("缺少可對齊的股價、P/E 與 P/B 資料")
        yearly: dict[int, dict] = {}
        for row in observations:
            yearly[int(row["date"][:4])] = row
        current_year = date.today().year
        complete = [
            {"year": year, "eps": row["eps"], "pe": row["pe"], "bps": row["bps"], "pb": row["pb"]}
            for year, row in sorted(yearly.items()) if year < current_year
        ][-10:]
        if len(complete) < 5:
            diagnostic = self._history_diagnostics.get(ticker, {})
            if diagnostic.get("transient_failures"):
                years = "、".join(map(str, diagnostic["transient_failures"]))
                raise ValueError(f"免費資料來源暫時限流或逾時（受影響年度：{years}），已停止更新並保留最近成功資料；這不代表公司資料不足")
            raise ValueError(f"確認只有 {len(complete)} 個完整年度有效資料，模型至少需要 5 年")
        latest = observations[-1]
        yahoo_price = self._yahoo_latest_price(ticker)
        current_price, price_date = yahoo_price if yahoo_price else (latest["close"], latest["date"])
        recent = observations[-504:]
        quarterly = [recent[index] for index in range(max(0, len(recent) - 63), -1, -63)][:8]
        quarterly.reverse()
        catalog = self.stock_catalog()
        info = catalog.get(ticker, {"name": ticker, "industry": "台股"})
        recent_eps = [row["eps"] for row in complete[-4:]]
        growth_rates = [recent_eps[i] / recent_eps[i - 1] - 1 for i in range(1, len(recent_eps)) if recent_eps[i - 1] > 0]
        growth_rates.sort()
        trend = growth_rates[len(growth_rates) // 2] if growth_rates else 0
        trend = min(max(trend, -0.15), 0.15)
        base_eps = latest["eps"] * (1 + trend * 0.5)
        dispersion = min(0.18, max(0.08, (max(recent_eps) - min(recent_eps)) / max(sum(recent_eps) / len(recent_eps), 0.01) * 0.20))
        forecast_bps = latest["bps"]
        eps_improving = len(recent_eps) >= 2 and recent_eps[-1] >= recent_eps[-2]
        bps_improving = len(complete) >= 2 and complete[-1]["bps"] >= complete[-2]["bps"]
        completed_years = list(range(current_year - 5, current_year))
        dividend_yields_by_year = {}
        for year in completed_years:
            values = [self._positive(row.get("dividend_yield")) for row in multiples if str(row.get("date", "")).startswith(str(year))]
            values = [value for value in values if value is not None]
            if values:
                dividend_yields_by_year[year] = median(values)
        paid_five_years = len(dividend_yields_by_year) == 5 and all(value > 0 for value in dividend_yields_by_year.values())
        average_dividend_yield = mean(dividend_yields_by_year.values()) if len(dividend_yields_by_year) == 5 else None
        recent_volumes = [self._positive(row.get("Trading_Volume")) for row in prices[-20:]]
        recent_volumes = [value for value in recent_volumes if value is not None]
        average_volume_lots = mean(recent_volumes) / 1000 if recent_volumes else None
        recommendation_qualification = {
            "paid_dividend_five_years": paid_five_years,
            "dividend_years": completed_years,
            "annual_dividend_yields": {str(year): round(dividend_yields_by_year[year], 2) for year in completed_years if year in dividend_yields_by_year},
            "average_dividend_yield_pct": None if average_dividend_yield is None else round(average_dividend_yield, 2),
            "average_volume_lots_20d": None if average_volume_lots is None else round(average_volume_lots),
            "passes_all": bool(paid_five_years and average_dividend_yield is not None and average_dividend_yield > 5 and average_volume_lots is not None and average_volume_lots >= 10000),
            "rules": "最近 5 個完整年度每年有現金殖利率、5 年平均殖利率 > 5%、近 20 交易日平均成交量 >= 10,000 張",
        }
        bundle = {
            "snapshot": {"ticker": ticker, "company_name": info["name"], "sector": info["industry"], "current_price": current_price, "as_of": price_date, "price_source": "Yahoo Finance" if yahoo_price else "TWSE／TPEx"},
            "history": complete,
            "forecast": {
                "analyst_eps_low": base_eps * (1 - dispersion), "analyst_eps_median": base_eps, "analyst_eps_high": base_eps * (1 + dispersion),
                "forecast_bps": forecast_bps, "adjusted_bps": forecast_bps,
                "recent_quarterly_pb": [row["pb"] for row in quarterly], "recent_pb_source": "TWSE／TPEx official observations",
                "recent_quarterly_pe": [row["pe"] for row in quarterly], "recent_pe_source": "TWSE／TPEx official observations",
                "pb_fundamental_flags": {"roe_stable_or_improving": eps_improving, "bps_positive_trend": bps_improving, "dividend_stable_or_improving": False, "capital_or_asset_quality_acceptable": True},
                "fundamental_flags": {"eps_stable_or_improving": eps_improving, "bps_improving": bps_improving, "roe_stable_or_improving": eps_improving, "dividend_stable_or_improving": False},
                "book_value_quality_score": 0.65, "book_value_quality_note": "免費公開資料自動估算", "accounting_comparability_score": 0.8,
                "normalized_roe": complete[-1]["eps"] / ((complete[-2]["bps"] + complete[-1]["bps"]) / 2),
                "normalized_roe_basis": "traditional", "adjusted_bps_basis": "traditional", "sustainable_roe_basis": "traditional",
                "long_term_growth_rate": 0.025, "roe_pb_confidence": 0.5, "accounting_regime_change": False,
                "as_of": latest["date"], "data_method": "證交所／櫃買中心免費官方資料提供歷史股價、P/E與P/B；Yahoo僅在可用時補最新股價。EPS=股價/P/E，BPS=股價/P/B；FinMind僅為最後備援。",
                "recommendation_qualification": recommendation_qualification,
            },
        }
        bundle["forecast"]["fvoci_distribution"] = FVOCI_DISTRIBUTION_ASSUMPTIONS.get(ticker)
        self._cache[ticker] = (time.time(), bundle)
        return bundle

    def get_snapshot(self, ticker: str) -> dict:
        return dict(self._load(ticker)["snapshot"])

    def get_history(self, ticker: str) -> list[dict]:
        return [dict(row) for row in self._load(ticker)["history"]]

    def get_forecasts(self, ticker: str) -> dict:
        result = dict(self._load(ticker)["forecast"])
        group = PEER_GROUP_BY_TICKER.get(ticker)
        cached = self._peer_cache.get(group)
        self._start_peer_refresh(ticker)
        result["sector_peer_regime"] = cached[1] if cached else None
        return result

    def _start_peer_refresh(self, ticker: str) -> None:
        group = PEER_GROUP_BY_TICKER.get(ticker)
        if not group:
            return
        with self._lock:
            cached = self._peer_cache.get(group)
            if cached and time.time() - cached[0] < 3600:
                return
            job = self._peer_jobs.get(group)
            if job is None or job.done():
                self._peer_jobs[group] = self._peer_executor.submit(self.peer_regime, ticker)


class FixtureProvider:
    """Milestone 1 deterministic data provider. Values are illustrative fixtures."""

    _snapshot = {
        "ticker": "2881",
        "company_name": "富邦金",
        "sector": "金融",
        "current_price": 150.50,
        "as_of": "2026-09-04",
    }
    _forecast = {
        "analyst_eps_low": 9.94,
        "analyst_eps_median": 10.95,
        "analyst_eps_high": 11.86,
        "forecast_bps": 83.7,
        "adjusted_bps": 109.3,
        "recent_quarterly_pb": [1.45, 1.49, 1.52, 1.55, 1.56, 1.59, 1.62, 1.66],
        "recent_pb_source": "recent_8q",
        "pb_fundamental_flags": {
            "roe_stable_or_improving": False,
            "bps_positive_trend": True,
            "dividend_stable_or_improving": False,
            "capital_or_asset_quality_acceptable": True,
        },
        "book_value_quality_score": 1.0,
        "book_value_quality_note": "資料不足，MVP 預設假設",
        "accounting_comparability_score": 0.6,
        "normalized_roe": 0.11,
        "normalized_roe_basis": "adjusted",
        "adjusted_bps_basis": "adjusted",
        "long_term_growth_rate": 0.03,
        "roe_pb_confidence": 0.55,
        "recent_quarterly_pe": [12.0, 12.3, 12.5, 12.7, 13.0, 13.2, 13.4, 13.6],
        "recent_pe_source": "recent_8q",
        "fundamental_flags": {
            "eps_stable_or_improving": True,
            "bps_improving": True,
            "roe_stable_or_improving": False,
            "dividend_stable_or_improving": False,
        },
        "accounting_regime_change": True,
        "as_of": "2026-09-04",
    }
    _history = [
        {"year": 2016, "eps": 4.73, "pe": 10.78, "bps": 44.1, "pb": 1.29},
        {"year": 2017, "eps": 5.19, "pe": 9.77, "bps": 47.2, "pb": 1.12},
        {"year": 2018, "eps": 4.52, "pe": 10.41, "bps": 48.7, "pb": 1.18},
        {"year": 2019, "eps": 5.46, "pe": 8.50, "bps": 52.6, "pb": 0.88},
        {"year": 2020, "eps": 8.54, "pe": 5.47, "bps": 56.8, "pb": 0.70},
        {"year": 2021, "eps": 12.49, "pe": 6.11, "bps": 66.3, "pb": 1.08},
        {"year": 2022, "eps": 3.54, "pe": 15.9, "bps": 50.1, "pb": 1.39},
        {"year": 2023, "eps": 4.80, "pe": 13.50, "bps": 54.9, "pb": 1.18},
        {"year": 2024, "eps": 10.77, "pe": 8.38, "bps": 65.4, "pb": 1.45},
        {"year": 2025, "eps": 8.37, "pe": 11.48, "bps": 72.2, "pb": 1.53},
    ]

    def _ensure(self, ticker: str) -> None:
        if ticker != "2881":
            raise KeyError("MVP 目前僅提供 2881 富邦金固定測試資料")

    def get_snapshot(self, ticker: str) -> dict:
        self._ensure(ticker)
        return dict(self._snapshot)

    def get_history(self, ticker: str) -> list[dict]:
        self._ensure(ticker)
        return [dict(row) for row in self._history]

    def get_forecasts(self, ticker: str) -> dict:
        self._ensure(ticker)
        return dict(self._forecast)
