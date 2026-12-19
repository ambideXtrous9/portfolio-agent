"""Regression tests for Vercel 504 timeout prevention in /api/stock/scan."""

import asyncio
import json
import time
from pathlib import Path

import pandas as pd

from backend.app.api.endpoints import stock as stock_mod


def _make_ohlcv_df(close_base: float = 100.0, vol_last: int = 500000, vol_prev: int = 100000) -> pd.DataFrame:
    dates = pd.date_range("2026-11-01", periods=22, freq="D")
    closes = [close_base + i * 0.5 for i in range(22)]
    opens = [c - 0.8 for c in closes]
    highs = [c + 0.5 for c in closes]
    lows = [c - 1.0 for c in closes]
    vols = [vol_prev] * 21 + [vol_last]
    # Make previous candle bearish and last candle bullish engulfing
    opens[-2] = closes[-2] + 1.5
    opens[-1] = closes[-2] - 0.5
    closes[-1] = opens[-2] + 1.0
    highs[-1] = closes[-1] + 0.2
    return pd.DataFrame(
        {"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vols},
        index=dates,
    )


def _make_multi_df(symbols: list[str]) -> pd.DataFrame:
    frames = {sym: _make_ohlcv_df(100.0 + idx) for idx, sym in enumerate(symbols)}
    return pd.concat(frames, axis=1)


def _reset_stock_cache():
    stock_mod._market_data_cache.clear()
    if hasattr(stock_mod, "_symbol_market_cache"):
        stock_mod._symbol_market_cache.clear()


def test_market_data_deadline_is_under_vercel_max_duration():
    vercel_cfg = json.loads((Path(__file__).resolve().parents[2] / "vercel.json").read_text())
    max_duration = vercel_cfg["functions"]["api/index.py"]["maxDuration"]
    assert hasattr(stock_mod, "VERCEL_SCAN_BUDGET_SECONDS")
    assert hasattr(stock_mod, "MARKET_DOWNLOAD_CHUNK_SIZE")
    assert hasattr(stock_mod, "MARKET_DOWNLOAD_THREADS")
    assert stock_mod.VERCEL_SCAN_BUDGET_SECONDS <= max_duration - 15
    assert stock_mod.MARKET_DOWNLOAD_THREADS >= 16


def test_get_market_data_uses_chunks_explicit_threads_and_timeout(monkeypatch):
    import yfinance as yf

    _reset_stock_cache()
    calls = []

    def fake_download(tickers, **kwargs):
        calls.append((list(tickers), kwargs))
        return _make_multi_df(list(tickers))

    monkeypatch.setattr(yf, "download", fake_download)
    monkeypatch.setattr(stock_mod, "MARKET_DOWNLOAD_CHUNK_SIZE", 2)

    symbols = ["AAA.NS", "BBB.NS", "CCC.NS", "DDD.NS", "EEE.NS"]
    result = asyncio.run(stock_mod.get_market_data("test_u", symbols))

    assert len(calls) == 3  # 2 + 2 + 1
    for _tickers, kwargs in calls:
        assert kwargs["threads"] == min(stock_mod.MARKET_DOWNLOAD_THREADS, len(_tickers))
        assert kwargs["threads"] is not True
        assert kwargs["timeout"] <= 8
    assert isinstance(result, dict)
    assert set(result.keys()) == set(symbols)


def test_get_market_data_respects_wall_clock_deadline_and_returns_partial(monkeypatch):
    import yfinance as yf

    _reset_stock_cache()
    call_idx = {"n": 0}

    def fake_download(tickers, **kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 2:
            time.sleep(1.5)
        return _make_multi_df(list(tickers))

    monkeypatch.setattr(yf, "download", fake_download)
    monkeypatch.setattr(stock_mod, "MARKET_DOWNLOAD_CHUNK_SIZE", 2)
    monkeypatch.setattr(stock_mod, "VERCEL_SCAN_BUDGET_SECONDS", 0.35)
    monkeypatch.setenv("VERCEL", "1")

    async def _run():
        t0 = time.monotonic()
        res = await stock_mod.get_market_data("partial_u", ["A.NS", "B.NS", "C.NS", "D.NS"])
        return res, time.monotonic() - t0

    result, elapsed = asyncio.run(_run())

    assert elapsed < 0.9
    assert isinstance(result, dict)
    assert set(result.keys()) == {"A.NS", "B.NS"}


def test_get_market_data_reuses_per_symbol_cache_across_universes(monkeypatch):
    import yfinance as yf

    _reset_stock_cache()
    downloaded = []

    def fake_download(tickers, **kwargs):
        downloaded.extend(tickers)
        return _make_multi_df(list(tickers))

    monkeypatch.setattr(yf, "download", fake_download)

    res1 = asyncio.run(stock_mod.get_market_data("nifty500", ["AAA.NS", "BBB.NS"]))
    assert set(res1.keys()) == {"AAA.NS", "BBB.NS"}
    assert downloaded == ["AAA.NS", "BBB.NS"]

    # Scanning "all" only downloads the missing symbol CCC.NS
    downloaded.clear()
    res2 = asyncio.run(stock_mod.get_market_data("all", ["AAA.NS", "BBB.NS", "CCC.NS"]))
    assert set(res2.keys()) == {"AAA.NS", "BBB.NS", "CCC.NS"}
    assert downloaded == ["CCC.NS"]


def test_volume_breakout_and_bullish_engulfing_scan_with_dict_market_data(client, monkeypatch):
    _reset_stock_cache()

    async def fake_get_market_data(universe_name, symbols):
        return {sym: _make_ohlcv_df() for sym in symbols[:3]}

    monkeypatch.setattr(stock_mod, "get_market_data", fake_get_market_data)

    r_vol = client.post(
        "/api/stock/scan",
        json={"universe": "ALL", "mode": "volume_breakout", "min_volume_ratio": 1.4, "limit": 10},
    )
    assert r_vol.status_code == 200, r_vol.text
    assert r_vol.json()["matches_found"] == 3
    assert len(r_vol.json()["stocks"]) == 3

    r_bull = client.post(
        "/api/stock/scan",
        json={"universe": "ALL", "mode": "bullish_engulfing", "limit": 10},
    )
    assert r_bull.status_code == 200, r_bull.text
    assert r_bull.json()["matches_found"] == 3
    assert len(r_bull.json()["stocks"]) == 3
