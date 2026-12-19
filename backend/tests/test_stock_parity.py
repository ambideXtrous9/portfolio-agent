"""Parity & edge-case tests guaranteeing /api/stock/scan and /api/stock/analysis agree."""

import time

import pandas as pd

from backend.app.api.endpoints import stock as stock_mod


def _reset_caches():
    stock_mod._analysis_cache.clear()
    stock_mod._live_info_cache.clear()
    stock_mod._market_data_cache.clear()
    stock_mod._symbol_market_cache.clear()


def _make_hist(close: float = 2540.0, vol: int = 4418554, avg20: int = 4000000) -> pd.DataFrame:
    dates = pd.date_range("2026-10-01", periods=30, freq="D")
    closes = [close - 10 + i * 0.5 for i in range(29)] + [close]
    opens = [c - 0.5 for c in closes]
    highs = [c + 1.0 for c in closes]
    lows = [c - 1.0 for c in closes]
    # Last 20 volumes average to exact target (19 days at base + 1 last day at vol)
    base_v = int((avg20 * 20 - vol) / 19)
    vols = [base_v] * 29 + [vol]
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=dates,
    )


def _stub_external(monkeypatch, live_by_sym, hist_by_sym=None, screener_by_sym=None):
    import yfinance as yf

    class FakeTicker:
        def __init__(self, sym):
            self.sym = sym

        @property
        def info(self):
            val = live_by_sym.get(self.sym)
            if isinstance(val, Exception):
                raise val
            return dict(val) if val is not None else {}

        def history(self, period="1y", interval="1d"):
            if hist_by_sym and self.sym in hist_by_sym:
                return hist_by_sym[self.sym]
            return _make_hist()

        @property
        def quarterly_income_stmt(self):
            return pd.DataFrame()

        @property
        def income_stmt(self):
            return pd.DataFrame()

    monkeypatch.setattr(yf, "Ticker", FakeTicker)

    def fake_screener(clean_ticker):
        if screener_by_sym and clean_ticker in screener_by_sym:
            return screener_by_sym[clean_ticker]
        return None, None

    monkeypatch.setattr(stock_mod, "scrape_screener_in", fake_screener)
    # Stub GNews and Google RSS in /analysis so tests stay offline and fast
    import gnews as gnews_mod
    import requests as req_mod

    class FakeResp:
        status_code = 404
        content = b""

    class FakeGNews:
        def __init__(self, *args, **kwargs):
            pass

        def get_news(self, _query):
            return []

    monkeypatch.setattr(req_mod, "get", lambda *a, **kw: FakeResp())
    monkeypatch.setattr(gnews_mod, "GNews", FakeGNews)


def test_normalize_yahoo_debt_to_equity_always_divides_percentage_by_100():
    assert stock_mod._normalize_yahoo_debt_to_equity(0.468) == 0.0
    assert stock_mod._normalize_yahoo_debt_to_equity(2.784) == 0.03
    assert stock_mod._normalize_yahoo_debt_to_equity(9.83) == 0.1
    assert stock_mod._normalize_yahoo_debt_to_equity(54.887) == 0.55
    assert stock_mod._normalize_yahoo_debt_to_equity(564.683) == 5.65
    assert stock_mod._normalize_yahoo_debt_to_equity(0.0) == 0.0
    assert stock_mod._normalize_yahoo_debt_to_equity(None) is None
    assert stock_mod._normalize_yahoo_debt_to_equity(float("nan")) is None
    assert stock_mod._normalize_yahoo_debt_to_equity(float("inf")) is None
    assert stock_mod._normalize_yahoo_debt_to_equity(True) is None


def test_multibagger_scan_and_analysis_match_exactly_even_with_stale_cache(client, monkeypatch):
    _reset_caches()
    # Stale cache has completely different values AND wrong pre-fix D/E
    stale_cache = {
        "TCS.NS": {
            "current_price": 2097.64,
            "pe": 15.25,
            "roe": 0.4774,
            "debt_to_equity": 0.10,
            "eps": 137.55,
            "current_ratio": 2.28,
            "market_cap": 753828.5,
            "peg_ratio": 2.75,
            "revenue_growth": 0.22,
            "earnings_growth": 0.28,
            "ebitda_margin": 0.25,
            "net_margin": 0.18,
        },
        "CASTROLIND.NS": {
            "current_price": 197.29,
            "pe": 18.37,
            "roe": 0.57,
            "debt_to_equity": 2.78,  # stale un-divided percentage in old cache
            "eps": 10.74,
            "current_ratio": 1.51,
            "market_cap": 19280.0,
            "peg_ratio": None,
            "revenue_growth": 0.21,
            "earnings_growth": 0.30,
            "ebitda_margin": 0.22,
            "net_margin": 0.15,
        },
    }
    live_data = {
        "TCS.NS": {
            "longName": "Tata Consultancy Services",
            "currentPrice": 2540.0,
            "trailingPE": 17.4895,
            "returnOnEquity": 0.45573,
            "debtToEquity": 9.83,
            "trailingEps": 145.23,
            "currentRatio": 2.479,
            "marketCap": 9189942362112,
            "pegRatio": 2.27,
            "revenueGrowth": 0.112,
            "earningsGrowth": 0.15,
            "ebitdaMargins": 0.2572,
            "profitMargins": 0.1822,
        },
        "CASTROLIND.NS": {
            "longName": "Castrol India Limited",
            "currentPrice": 191.1,
            "trailingPE": 18.69863,
            "returnOnEquity": None,  # missing live -> falls back identically to cache 0.57
            "debtToEquity": 2.784,  # -> 0.03 (NOT 2.78!)
            "trailingEps": 10.22,
            "currentRatio": None,  # missing live -> falls back identically to cache 1.51
            "marketCap": 189021290496,
            "pegRatio": 3.14,
            "revenueGrowth": 0.273,
            "earningsGrowth": -0.226,
            "ebitdaMargins": 0.21783,
            "profitMargins": 0.15324,
        },
    }
    # Screener returns wildly different PE & ROE — must NOT override or leak into Yahoo snapshot
    screener_data = {
        "TCS": (
            {"Company Name": "TCS Ltd", "PE": "16.6", "ROE": "65.2", "ROCE": "N/A", "Market Cap": "9,18,994"},
            {},
        )
    }

    monkeypatch.setattr(stock_mod, "get_fundamentals_cache", lambda: stale_cache)
    _stub_external(monkeypatch, live_data, screener_by_sym=screener_data)

    r_scan = client.post(
        "/api/stock/scan",
        json={"universe": "NIFTY500", "mode": "multibagger", "min_multibagger_green": 4, "limit": 10},
    )
    assert r_scan.status_code == 200, r_scan.text
    scan_json = r_scan.json()
    assert scan_json["data_source"] == "live"
    assert scan_json["cached_fallback_count"] == 0
    rows_by_sym = {r["Symbol"]: r for r in scan_json["stocks"]}
    assert set(rows_by_sym.keys()) == {"TCS.NS", "CASTROLIND.NS"}

    for sym, row in rows_by_sym.items():
        r_detail = client.get(f"/api/stock/analysis/{sym}")
        assert r_detail.status_code == 200, r_detail.text
        detail = r_detail.json()

        assert row["Current Price"] == detail["current_price"]
        assert row["P/E"] == detail["pe_ratio"] == detail["valuation"]["P/E (TTM)"]
        assert row["ROE"] == detail["roe"] == detail["financials"]["ROE"]
        assert row["Debt/Equity"] == detail["financials"]["Debt/Equity"]

        green_in_detail = [m["parameter"] for m in detail["multibagger_table"] if m["verdict_type"] == "positive"]
        assert row["Score"] == f"{len(green_in_detail)}/9 Green 🟢"

    # Castrol's Debt/Equity MUST be 0.03 (not 2.78!) and TCS's ROCE must NOT be "N/A%"
    assert rows_by_sym["CASTROLIND.NS"]["Debt/Equity"] == "0.03"
    assert rows_by_sym["CASTROLIND.NS"]["ROE"] == "57.00%"
    tcs_detail = client.get("/api/stock/analysis/TCS.NS").json()
    assert tcs_detail["roce"] == "N/A"
    assert tcs_detail["pe_ratio"] == "17.49"
    assert tcs_detail["roe"] == "45.57%"


def test_highest_eps_and_low_debt_re_filter_and_match_analysis(client, monkeypatch):
    _reset_caches()
    cache = {
        "TCS.NS": {"eps": 137.55, "pe": 15.25, "debt_to_equity": 0.10, "current_ratio": 2.28, "market_cap": 753828.5},
        "INFY.NS": {"eps": 200.0, "pe": 13.0, "debt_to_equity": 0.05, "current_ratio": 1.86, "market_cap": 409287.2},
        "RELIANCE.NS": {"eps": 55.2, "pe": 22.0, "debt_to_equity": 0.02, "current_ratio": 1.1, "market_cap": 1660163.7},
    }
    live = {
        # INFY turned loss-making live -> must drop out of highest_eps and not show phantom cached PE
        "INFY.NS": {"trailingEps": -4.5, "trailingPE": None, "debtToEquity": 65.0, "currentRatio": 1.4, "marketCap": 4000000000000},
        # TCS live values differ from cache
        "TCS.NS": {"trailingEps": 145.23, "trailingPE": 17.49, "debtToEquity": 0.0, "currentRatio": 0.0, "marketCap": 9189942362112},
        # RELIANCE stays low debt (48.5% -> 0.48)
        "RELIANCE.NS": {"trailingEps": 61.1, "trailingPE": 20.39, "debtToEquity": 48.5, "currentRatio": 1.25, "marketCap": 16800000000000},
    }
    monkeypatch.setattr(stock_mod, "get_fundamentals_cache", lambda: cache)
    _stub_external(monkeypatch, live)

    r_eps = client.post("/api/stock/scan", json={"universe": "NIFTY500", "mode": "highest_eps", "limit": 10})
    assert r_eps.status_code == 200
    eps_rows = r_eps.json()["stocks"]
    assert [r["Symbol"] for r in eps_rows] == ["TCS.NS", "RELIANCE.NS"]  # INFY dropped!
    for row in eps_rows:
        d = client.get(f"/api/stock/analysis/{row['Symbol']}").json()
        assert row["EPS"] == d["eps_ttm"]
        assert row["P/E"] == d["pe_ratio"]
        assert row["Mkt Cap (Cr)"] == d["market_cap"]

    # INFY loss-making -> no phantom cached P/E
    infy_d = client.get("/api/stock/analysis/INFY.NS").json()
    assert infy_d["eps_ttm"] == "₹-4.50"
    assert infy_d["pe_ratio"] == "N/A"

    # Low debt: INFY rose to 0.65 -> dropped! TCS falsy-0 D/E & Current Ratio preserved as "0.00"
    r_debt = client.post("/api/stock/scan", json={"universe": "NIFTY500", "mode": "low_debt", "limit": 10})
    assert r_debt.status_code == 200
    debt_rows = r_debt.json()["stocks"]
    assert [r["Symbol"] for r in debt_rows] == ["TCS.NS", "RELIANCE.NS"]
    assert debt_rows[0]["Debt/Equity"] == "0.00"
    assert debt_rows[0]["Current Ratio"] == "0.00"
    for row in debt_rows:
        d = client.get(f"/api/stock/analysis/{row['Symbol']}").json()
        assert row["Debt/Equity"] == d["financials"]["Debt/Equity"]
        assert row["Current Ratio"] == d["financials"]["Current Ratio"]
        assert row["P/E"] == d["pe_ratio"]
        assert row["Mkt Cap (Cr)"] == d["market_cap"]


def test_screener_pe_roe_does_not_leak_when_yahoo_and_cache_both_lack_field(client, monkeypatch):
    _reset_caches()
    monkeypatch.setattr(stock_mod, "get_fundamentals_cache", lambda: {"TCS.NS": {"current_price": 2500.0}})
    _stub_external(
        monkeypatch,
        {"TCS.NS": {"currentPrice": 2540.0, "trailingPE": None, "returnOnEquity": None}},
        screener_by_sym={"TCS": ({"Company Name": "TCS", "PE": "16.6", "ROE": "65.2", "ROCE": "76.7"}, {})},
    )
    d = client.get("/api/stock/analysis/TCS.NS").json()
    assert d["pe_ratio"] == "N/A"
    assert d["roe"] == "N/A"
    assert d["roce"] == "76.70%"


def test_volume_and_avg_volume_in_analysis_match_20d_scan_not_3m_info(client, monkeypatch):
    _reset_caches()
    hist = _make_hist(close=2540.0, vol=4418554, avg20=4060985)
    live = {
        "TCS.NS": {
            "currentPrice": 2540.0,
            "volume": 9999999,
            "averageVolume": 4308255,  # 3-month avg from Yahoo info — must NOT override 20d avg
        }
    }
    monkeypatch.setattr(stock_mod, "get_fundamentals_cache", lambda: {})
    _stub_external(monkeypatch, live, hist_by_sym={"TCS.NS": hist})

    async def fake_market(_u, _syms):
        return {"TCS.NS": hist}

    monkeypatch.setattr(stock_mod, "get_market_data", fake_market)

    # Calculate expected exact 20d avg from the constructed hist
    expected_avg20 = int(hist["Volume"].tail(20).mean())
    d = client.get("/api/stock/analysis/TCS.NS").json()
    assert d["volume"] == "4,418,554"
    assert d["avg_volume"] == f"{expected_avg20:,}"


def test_fetch_live_info_batch_deadline_and_partial_cache_fallback(client, monkeypatch):
    _reset_caches()
    cache = {
        "TCS.NS": {"eps": 137.55, "pe": 15.25, "market_cap": 753828.5},
        "INFY.NS": {"eps": 77.0, "pe": 13.11, "market_cap": 409287.2},
    }

    def slow_fetch(sym):
        if sym == "INFY.NS":
            time.sleep(1.5)
            return {"trailingEps": 99.0}
        return {"trailingEps": 145.23, "trailingPE": 17.49, "marketCap": 9189942362112}

    monkeypatch.setattr(stock_mod, "get_fundamentals_cache", lambda: cache)
    monkeypatch.setattr(stock_mod, "_fetch_single_live_info", slow_fetch)
    monkeypatch.setattr(stock_mod, "LIVE_INFO_VERCEL_BUDGET_SECONDS", 0.3)
    monkeypatch.setenv("VERCEL", "1")

    t0 = time.monotonic()
    r = client.post("/api/stock/scan", json={"universe": "NIFTY500", "mode": "highest_eps", "limit": 10})
    elapsed = time.monotonic() - t0
    assert r.status_code == 200
    assert elapsed < 1.0
    body = r.json()
    assert body["data_source"] == "mixed"
    assert body["cached_fallback_count"] == 1
    by_sym = {row["Symbol"]: row for row in body["stocks"]}
    assert by_sym["TCS.NS"]["EPS"] == "₹145.23"
    assert by_sym["TCS.NS"]["_data_source"] == "live"
    assert by_sym["INFY.NS"]["EPS"] == "₹77.00"
    assert by_sym["INFY.NS"]["_data_source"] == "cache"


def test_store_live_info_invalidates_stale_analysis_cache(monkeypatch):
    _reset_caches()
    stock_mod._analysis_cache["TCS.NS"] = {"time": time.time(), "data": {"stale": True}}
    stock_mod._store_live_info("TCS.NS", {"currentPrice": 2540.0})
    assert "TCS.NS" not in stock_mod._analysis_cache
    assert stock_mod._get_cached_live_info("TCS.NS") == {"currentPrice": 2540.0}
