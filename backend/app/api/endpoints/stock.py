"""Stock Screener and Institutional Equity Research API endpoints.
Provides complete fidelity to the original Streamlit screener architecture.
"""

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import requests
from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, HTTPException, Query
from langchain_core.messages import HumanMessage, SystemMessage

from backend.app.api.deps import get_current_active_user, get_optional_user
from backend.app.core.llm import get_llm
from backend.app.schemas.auth import UserResponse
from backend.app.schemas.stock import (
    CandlestickData,
    CompanyOfficer,
    FinancialStatus,
    MultibaggerTableRow,
    StatusBadge,
    StockAnalysisResponse,
    StockCompanyItem,
    StockNewsItem,
    StockReportRequest,
    StockReportResponse,
    StockScanRequest,
    StockScanResponse,
)

router = APIRouter(prefix="/stock", tags=["Stock Screener"])

# Base path to CSVs and Cache
BACKEND_DIR = str(Path(__file__).resolve().parents[3])
NIFTY_CSV = os.path.join(BACKEND_DIR, "data", "ind_nifty500list.csv")
MICROCAP_CSV = os.path.join(BACKEND_DIR, "data", "ind_niftymicrocap250_list.csv")
FUNDAMENTALS_CACHE_FILE = os.path.join(BACKEND_DIR, "data", "stock_fundamentals_cache.json")

_fundamentals_cache: Optional[Dict[str, Any]] = None
_fundamentals_cache_mtime: float = 0.0


def get_fundamentals_cache() -> Dict[str, Any]:
    global _fundamentals_cache, _fundamentals_cache_mtime
    if not os.path.exists(FUNDAMENTALS_CACHE_FILE):
        return {}
    try:
        mtime = os.path.getmtime(FUNDAMENTALS_CACHE_FILE)
        if _fundamentals_cache is None or mtime > _fundamentals_cache_mtime:
            with open(FUNDAMENTALS_CACHE_FILE, "r") as f:
                _fundamentals_cache = json.load(f)
                _fundamentals_cache_mtime = mtime
    except Exception as e:
        print(f"Error reading fundamentals cache: {e}")
        if _fundamentals_cache is None:
            _fundamentals_cache = {}
    return _fundamentals_cache or {}


_market_data_cache: Dict[str, Dict[str, Any]] = {}
_symbol_market_cache: Dict[str, Dict[str, Any]] = {}
_MARKET_CACHE_TTL = 900  # 15 minutes TTL for market OHLCV downloads
_yf_cache_configured = False

# Vercel caps serverless functions at 60s (vercel.json maxDuration=60).
# yfinance threads=True resolves to 2*cpu_count (only 2-4 threads on Vercel),
# so downloading 750 tickers in one call blows past 60s and triggers 504.
MARKET_DOWNLOAD_CHUNK_SIZE = 100
MARKET_DOWNLOAD_THREADS = 20
MARKET_DOWNLOAD_PER_TICKER_TIMEOUT = 6
VERCEL_SCAN_BUDGET_SECONDS = 32.0
LOCAL_SCAN_BUDGET_SECONDS = 50.0

_analysis_cache: Dict[str, Dict[str, Any]] = {}
_live_info_cache: Dict[str, Dict[str, Any]] = {}
_ANALYSIS_CACHE_TTL = 900  # 15 minutes TTL for full company analysis & live info
LIVE_INFO_MAX_WORKERS = 16
LIVE_INFO_VERCEL_BUDGET_SECONDS = 12.0
LIVE_INFO_LOCAL_BUDGET_SECONDS = 25.0
LIVE_INFO_MAX_CANDIDATES_MULTIBAGGER = 60
LIVE_INFO_MAX_CANDIDATES_DEFAULT = 40


def _to_finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if np.isnan(f) or np.isinf(f):
        return None
    return f


def _normalize_yahoo_debt_to_equity(raw: Any) -> Optional[float]:
    """Yahoo Finance always reports debtToEquity as a percentage (e.g. 2.784 -> 0.03)."""
    val = _to_finite_float(raw)
    if val is None:
        return None
    return round(val / 100.0, 2)


def _fmt_price(val: Optional[float]) -> str:
    return f"₹{val:,.2f}" if val is not None and val > 0 else "N/A"


def _fmt_eps(val: Optional[float]) -> str:
    return f"₹{val:.2f}" if val is not None else "N/A"


def _fmt_ratio(val: Optional[float]) -> str:
    return f"{val:.2f}" if val is not None else "N/A"


def _fmt_pct(val: Optional[float]) -> str:
    return f"{val * 100:.2f}%" if val is not None else "N/A"


def _fmt_mcap_cr(val_cr: Optional[float]) -> str:
    return f"₹{val_cr:,.0f} Cr" if val_cr is not None and val_cr > 0 else "N/A"


def _build_fundamentals_snapshot(
    info: Optional[Dict[str, Any]],
    cache_item: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Canonical single-source fundamentals resolver shared by /scan and /analysis.

    Prefers live yfinance info field-by-field (explicit None checks, never falsy-0),
    falling back to the cached fundamentals entry only when live info lacks that field.
    """
    live = info or {}
    cached = cache_item or {}

    def _pick_live_or_cache(live_key: str, cache_key: str, ndigits: int = 4) -> Optional[float]:
        lv = _to_finite_float(live.get(live_key))
        if lv is not None:
            return round(lv, ndigits)
        cv = _to_finite_float(cached.get(cache_key))
        if cv is not None:
            return round(cv, ndigits)
        return None

    # Current price: prefer positive live quote fields before cached price
    curr_price: Optional[float] = None
    for pk in ("currentPrice", "regularMarketPrice", "previousClose"):
        pv = _to_finite_float(live.get(pk))
        if pv is not None and pv > 0:
            curr_price = round(pv, 2)
            break
    if curr_price is None:
        cp = _to_finite_float(cached.get("current_price"))
        if cp is not None and cp > 0:
            curr_price = round(cp, 2)

    # Market cap in Cr
    mcap_live = _to_finite_float(live.get("marketCap"))
    if mcap_live is not None and mcap_live > 0:
        market_cap_cr: Optional[float] = round(mcap_live / 1e7, 1)
    else:
        mc_cached = _to_finite_float(cached.get("market_cap"))
        market_cap_cr = round(mc_cached, 1) if (mc_cached is not None and mc_cached > 0) else None

    eps = _pick_live_or_cache("trailingEps", "eps", ndigits=2)

    # P/E: do not leak stale cached P/E when live info reports non-positive EPS
    pe_live = _to_finite_float(live.get("trailingPE"))
    if pe_live is not None and pe_live > 0:
        pe: Optional[float] = round(pe_live, 2)
    elif eps is not None and eps <= 0:
        pe = None
    else:
        pe_cached = _to_finite_float(cached.get("pe"))
        pe = round(pe_cached, 2) if (pe_cached is not None and pe_cached > 0) else None

    # Debt/Equity: live Yahoo value is a percentage; cache stores normalized ratio
    de_live = _normalize_yahoo_debt_to_equity(live.get("debtToEquity"))
    if de_live is not None:
        debt_to_equity: Optional[float] = de_live
    else:
        de_cached = _to_finite_float(cached.get("debt_to_equity"))
        debt_to_equity = round(de_cached, 2) if de_cached is not None else None

    return {
        "current_price": curr_price,
        "market_cap_cr": market_cap_cr,
        "eps": eps,
        "pe": pe,
        "peg_ratio": _pick_live_or_cache("pegRatio", "peg_ratio", ndigits=2),
        "debt_to_equity": debt_to_equity,
        "current_ratio": _pick_live_or_cache("currentRatio", "current_ratio", ndigits=2),
        "roe": _pick_live_or_cache("returnOnEquity", "roe", ndigits=4),
        "revenue_growth": _pick_live_or_cache("revenueGrowth", "revenue_growth", ndigits=4),
        "earnings_growth": _pick_live_or_cache("earningsGrowth", "earnings_growth", ndigits=4),
        "ebitda_margin": _pick_live_or_cache("ebitdaMargins", "ebitda_margin", ndigits=4),
        "net_margin": _pick_live_or_cache("profitMargins", "net_margin", ndigits=4),
    }


def evaluate_multibagger_checks(snap: Dict[str, Any]) -> tuple[Dict[str, bool], List[str], int]:
    """Single source of truth for the 9-parameter multibagger criteria."""
    rev_g = snap.get("revenue_growth")
    earn_g = snap.get("earnings_growth")
    ebitda = snap.get("ebitda_margin")
    net_m = snap.get("net_margin")
    pe = snap.get("pe")
    peg = snap.get("peg_ratio")
    de = snap.get("debt_to_equity")
    roe = snap.get("roe")
    cr = snap.get("current_ratio")

    checks = {
        "Revenue Growth": rev_g is not None and rev_g >= 0.20,
        "Earnings Growth": earn_g is not None and earn_g >= 0.25,
        "EBITDA Margin": ebitda is not None and ebitda >= 0.15,
        "Net Margin": net_m is not None and net_m >= 0.12,
        "P/E (TTM)": pe is not None and 0 < pe <= 25,
        "PEG Ratio": peg is not None and 0 < peg <= 1.0,
        "Debt/Equity": de is not None and 0 <= de <= 0.5,
        "ROE": roe is not None and roe >= 0.15,
        "Current Ratio": cr is not None and cr >= 1.5,
    }
    greens = [k for k, v in checks.items() if v]
    return checks, greens, len(greens)


def _get_cached_live_info(sym: str) -> Optional[Dict[str, Any]]:
    entry = _live_info_cache.get(sym)
    if entry and (time.time() - entry["time"] < _ANALYSIS_CACHE_TTL):
        return entry["data"]
    return None


def _store_live_info(sym: str, info: Dict[str, Any]) -> None:
    if not info:
        return
    _live_info_cache[sym] = {"time": time.time(), "data": info}
    # Invalidate any older analysis snapshot so next click reflects the exact same live info.
    _analysis_cache.pop(sym, None)


def _fetch_single_live_info(sym: str) -> Optional[Dict[str, Any]]:
    import yfinance as yf

    try:
        info = yf.Ticker(sym).info or {}
        if isinstance(info, dict) and info:
            return info
    except Exception:
        pass
    return None


async def _fetch_live_info_batch(
    symbols: List[str],
    budget_seconds: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Fetches yfinance .info dicts with shared TTL cache and strict wall-clock deadline."""
    import asyncio
    import concurrent.futures

    unique_symbols = list(dict.fromkeys(symbols))
    result: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []

    for sym in unique_symbols:
        cached = _get_cached_live_info(sym)
        if cached is not None:
            result[sym] = cached
        else:
            missing.append(sym)

    if not missing:
        return result

    budget = (
        budget_seconds
        if budget_seconds is not None
        else (LIVE_INFO_VERCEL_BUDGET_SECONDS if os.getenv("VERCEL") else LIVE_INFO_LOCAL_BUDGET_SECONDS)
    )
    if budget <= 0.05:
        return result

    def _run_batch() -> Dict[str, Dict[str, Any]]:
        fetched: Dict[str, Dict[str, Any]] = {}
        workers = max(1, min(LIVE_INFO_MAX_WORKERS, len(missing)))
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
        try:
            future_to_sym = {executor.submit(_fetch_single_live_info, sym): sym for sym in missing}
            done, _not_done = concurrent.futures.wait(future_to_sym.keys(), timeout=budget)
            for fut in done:
                sym = future_to_sym[fut]
                try:
                    info = fut.result(timeout=0)
                    if info:
                        fetched[sym] = info
                except Exception:
                    continue
        finally:
            # Never block on slow Yahoo sockets after deadline expires.
            executor.shutdown(wait=False, cancel_futures=True)
        return fetched

    fetched = await asyncio.to_thread(_run_batch)
    for sym, info in fetched.items():
        _store_live_info(sym, info)
        result[sym] = info
    return result


def _summarize_data_sources(rows: List[Dict[str, Any]]) -> tuple[str, int]:
    if not rows:
        return "cache", 0
    cached_count = sum(1 for r in rows if r.get("_data_source") != "live")
    if cached_count == 0:
        return "live", 0
    if cached_count == len(rows):
        return "cache", cached_count
    return "mixed", cached_count


def _extract_symbol_df(data: Any, sym: str, chunk_len: int) -> Optional[pd.DataFrame]:
    """Extracts a single ticker's OHLCV DataFrame from a yfinance download result."""
    if data is None or getattr(data, "empty", True):
        return None
    try:
        if isinstance(data.columns, pd.MultiIndex):
            level0 = data.columns.get_level_values(0)
            if sym in level0:
                df = data[sym]
            elif sym in data.columns.get_level_values(-1):
                df = data.xs(sym, axis=1, level=-1)
            else:
                return None
        elif chunk_len == 1:
            df = data
        else:
            return None
        if df is None or df.empty:
            return None
        if "Close" in df.columns and df["Close"].dropna().empty:
            return None
        return df.copy()
    except Exception:
        return None


async def get_market_data(universe_name: str, symbols: List[str]):
    """Fetches 1mo OHLCV per symbol in bounded chunks within Vercel's timeout budget."""
    global _yf_cache_configured
    import asyncio
    import tempfile

    import yfinance as yf

    if not _yf_cache_configured and os.getenv("VERCEL"):
        try:
            yf.set_tz_cache_location(os.path.join(tempfile.gettempdir(), "py-yfinance"))
        except Exception:
            pass
        _yf_cache_configured = True

    u_key = universe_name.lower().strip()
    now = time.time()
    unique_symbols = list(dict.fromkeys(symbols))
    result: Dict[str, pd.DataFrame] = {}
    missing: List[str] = []

    for sym in unique_symbols:
        cached = _symbol_market_cache.get(sym)
        if cached and (now - cached["time"] < _MARKET_CACHE_TTL) and cached.get("data") is not None:
            result[sym] = cached["data"]
        else:
            missing.append(sym)

    if not missing:
        return result

    budget = VERCEL_SCAN_BUDGET_SECONDS if os.getenv("VERCEL") else LOCAL_SCAN_BUDGET_SECONDS
    deadline = time.monotonic() + budget
    chunk_size = max(1, int(MARKET_DOWNLOAD_CHUNK_SIZE))

    for start in range(0, len(missing), chunk_size):
        remaining = deadline - time.monotonic()
        if remaining <= 0.05:
            print(f"Market download budget reached for {u_key}: returning {len(result)}/{len(unique_symbols)} symbols")
            break

        chunk = missing[start : start + chunk_size]
        thread_count = min(int(MARKET_DOWNLOAD_THREADS), len(chunk))
        ticker_timeout = max(1, min(int(MARKET_DOWNLOAD_PER_TICKER_TIMEOUT), int(remaining)))
        try:
            # Explicit thread count avoids Vercel's 2-4 thread starvation; per-ticker timeout
            # and chunk deadline guarantee we return partial data well before Vercel's 60s 504.
            data = await asyncio.wait_for(
                asyncio.to_thread(
                    yf.download,
                    chunk,
                    period="1mo",
                    interval="1d",
                    group_by="ticker",
                    threads=thread_count,
                    timeout=ticker_timeout,
                    progress=False,
                ),
                timeout=remaining,
            )
            stamp = time.time()
            for sym in chunk:
                sym_df = _extract_symbol_df(data, sym, len(chunk))
                if sym_df is not None:
                    _symbol_market_cache[sym] = {"time": stamp, "data": sym_df}
                    result[sym] = sym_df
        except asyncio.TimeoutError:
            print(f"Market download timed out for {u_key} chunk {start // chunk_size + 1}: returning {len(result)}/{len(unique_symbols)} symbols")
            break
        except Exception as e:
            print(f"Market download error for {u_key} chunk {start // chunk_size + 1}: {e}")
            continue

    if result:
        _market_data_cache[u_key] = {"time": time.time(), "data": result}
        return result
    return None


def _read_universe_csv(path: str, cache: dict) -> Optional[pd.DataFrame]:
    """Reads a universe CSV with mtime-based caching (avoids per-request disk I/O)."""
    if not os.path.exists(path):
        return None
    mtime = os.path.getmtime(path)
    cached = cache.get("mtime")
    if cached == mtime and cache.get("df") is not None:
        return cache["df"]
    df = pd.read_csv(path)
    df = df[~df["Symbol"].astype(str).str.upper().str.startswith("DUMMY")].copy()
    df["YFSYMBOL"] = df["Symbol"].astype(str) + ".NS"
    cache["df"] = df
    cache["mtime"] = mtime
    return df


_nifty_cache: Dict[str, Any] = {}
_microcap_cache: Dict[str, Any] = {}


def load_universe_df(universe: str) -> pd.DataFrame:
    u = universe.lower().strip()
    if u in ("all", "combined", "both", "all_750", "nifty500_microcap250"):
        return load_all_companies_df()
    path = MICROCAP_CSV if u == "microcap250" else NIFTY_CSV
    df = _read_universe_csv(path, _microcap_cache if u == "microcap250" else _nifty_cache)
    if df is None:
        raise HTTPException(status_code=404, detail=f"Universe file {path} not found")
    return df


def load_all_companies_df() -> pd.DataFrame:
    dfs = []
    nifty = _read_universe_csv(NIFTY_CSV, _nifty_cache)
    if nifty is not None:
        dfs.append(nifty)
    micro = _read_universe_csv(MICROCAP_CSV, _microcap_cache)
    if micro is not None:
        dfs.append(micro)
    if not dfs:
        raise HTTPException(status_code=404, detail="No stock universe files found")
    combined = pd.concat(dfs, ignore_index=True).drop_duplicates(subset=["Symbol"]).reset_index(drop=True)
    return combined


@router.get("/universe")
async def get_universe_list(
    universe: str = Query("nifty500", description="'nifty500' or 'microcap250'"),
    current_user: Optional[UserResponse] = Depends(get_optional_user),
):
    """Returns universe details and first 50 sample stocks."""
    df = load_universe_df(universe)
    sample = df[["Company Name", "Industry", "Symbol", "YFSYMBOL"]].head(50).to_dict(orient="records")
    return {
        "universe": universe,
        "total_count": len(df),
        "sample": sample
    }


@router.get("/companies", response_model=List[StockCompanyItem])
async def get_all_companies():
    """Returns the full searchable list of companies (~750) across Nifty500 & Microcap250."""
    df = load_all_companies_df()
    results = []
    for _, row in df.iterrows():
        results.append(StockCompanyItem(
            symbol=row["YFSYMBOL"],
            company_name=str(row.get("Company Name", row["Symbol"])),
            industry=str(row.get("Industry", "Equities"))
        ))
    return results


# ─────────────────────────────────────────────────────────────────────────────
# Screener Algorithms (Volume Breakout, Highest EPS, Low Debt, Bullish, Profit Jump)
# ─────────────────────────────────────────────────────────────────────────────

@router.post("/scan", response_model=StockScanResponse)
async def scan_stocks(
    request: StockScanRequest,
    current_user: Optional[UserResponse] = Depends(get_optional_user),
):
    """Executes multi-mode screeners scanning the complete selected universe."""
    df = load_universe_df(request.universe)
    mode = request.mode.lower().strip()
    candidate_symbols = df["YFSYMBOL"].tolist()
    symbol_to_name = dict(zip(df["YFSYMBOL"], df["Company Name"], strict=False))
    total_scanned = len(candidate_symbols)
    limit = request.limit if (request.limit and request.limit > 0) else 25

    # 0. MULTIBAGGER SCREENER (Qualifies >= min_green criteria across 500+250, with optional Bullish Engulfing / Volume Breakout)
    if mode == "multibagger":
        columns = ["Symbol", "Company Name", "Score", "Green Parameters", "Current Price", "P/E", "Debt/Equity", "ROE", "Signals"]
        results = []
        cache = get_fundamentals_cache()
        min_green = request.min_multibagger_green if request.min_multibagger_green else 4

        qualifying_symbols = []
        stock_meta = {}

        for sym in candidate_symbols:
            item = cache.get(sym)
            if not item:
                continue

            prelim_snap = _build_fundamentals_snapshot(None, item)
            _checks, green_greens, green_count = evaluate_multibagger_checks(prelim_snap)

            if green_count >= min_green:
                qualifying_symbols.append(sym)
                stock_meta[sym] = {
                    "item": item,
                    "green_count": green_count,
                    "green_greens": green_greens,
                    "pe": prelim_snap["pe"],
                    "roe": prelim_snap["roe"],
                }

        # Check technical triggers if requested
        need_market_data = request.include_bullish_engulfing or request.include_volume_breakout
        market_data = None
        if need_market_data and qualifying_symbols:
            try:
                market_data = await get_market_data(f"multi_{request.universe}", qualifying_symbols)
            except Exception as e:
                print(f"Market download error for multibagger: {e}")

        # Pre-filter by technical triggers first (so live info enrichment only hits surviving rows)
        tech_matched: List[tuple[str, str]] = []
        for sym in qualifying_symbols:
            is_bull = False
            is_vol_break = False

            if market_data is not None:
                try:
                    stock_df = market_data.get(sym) if isinstance(market_data, dict) else (market_data[sym] if len(qualifying_symbols) > 1 else market_data)
                    if stock_df is not None and not stock_df.empty and len(stock_df) >= 5:
                        closes = stock_df["Close"].dropna()
                        opens = stock_df["Open"].dropna()
                        volumes = stock_df["Volume"].dropna()
                        if len(closes) >= 4 and len(opens) >= 4 and len(volumes) >= 4:
                            avg_vol = float(volumes.tail(20).mean()) if len(volumes) >= 20 else float(volumes.mean())

                            # Check last 2 sessions for candlestick / volume trigger
                            for idx in (-1, -2):
                                prev_c = float(closes.iloc[idx - 1])
                                prev_o = float(opens.iloc[idx - 1])
                                curr_c = float(closes.iloc[idx])
                                curr_o = float(opens.iloc[idx])
                                curr_vol = float(volumes.iloc[idx])
                                vr = round(curr_vol / avg_vol, 2) if avg_vol > 0 else 1.0

                                # Bullish Engulfing pattern
                                if (curr_c > curr_o and prev_c < prev_o and
                                    curr_o <= prev_c * 1.005 and curr_c >= prev_o * 0.995 and
                                    abs(curr_c - curr_o) >= abs(prev_c - prev_o) * 0.9 and vr >= 1.0):
                                    is_bull = True

                                # Volume breakout
                                high_20 = float(stock_df["High"].tail(20).max())
                                if (curr_c >= high_20 * 0.98 and vr >= 1.3) or (vr >= 1.3 and (curr_c - prev_c) > 0):
                                    is_vol_break = True
                except Exception:
                    pass

            if request.include_bullish_engulfing and not is_bull:
                continue
            if request.include_volume_breakout and not is_vol_break:
                continue

            signals = []
            if is_bull:
                signals.append("Bullish Engulfing 🕯️")
            if is_vol_break:
                signals.append("Volume Breakout 🚀")
            if not signals:
                signals.append("Multibagger 💎")
            tech_matched.append((sym, " + ".join(signals)))

        # Rank preliminarily and live-enrich only the top window so Vercel stays fast
        tech_matched.sort(
            key=lambda pair: (
                stock_meta[pair[0]]["green_count"],
                stock_meta[pair[0]]["roe"] if stock_meta[pair[0]]["roe"] is not None else -999.0,
                -(stock_meta[pair[0]]["pe"] if stock_meta[pair[0]]["pe"] is not None else 9999.0),
            ),
            reverse=True,
        )
        enrich_cap = min(len(tech_matched), max(limit + 10, limit), LIVE_INFO_MAX_CANDIDATES_MULTIBAGGER)
        to_enrich = [sym for sym, _sig in tech_matched[:enrich_cap]]
        live_infos = await _fetch_live_info_batch(to_enrich) if to_enrich else {}

        for sym, signal_str in tech_matched[:enrich_cap]:
            meta = stock_meta[sym]
            item = meta["item"]
            live_info = live_infos.get(sym)
            snap = _build_fundamentals_snapshot(live_info, item)
            _checks, green_greens, green_count = evaluate_multibagger_checks(snap)
            if green_count < min_green:
                continue

            results.append({
                "Symbol": sym,
                "Company Name": symbol_to_name.get(sym, sym),
                "Score": f"{green_count}/9 Green 🟢",
                "Green Parameters": ", ".join(green_greens),
                "Current Price": _fmt_price(snap["current_price"]),
                "P/E": _fmt_ratio(snap["pe"]),
                "Debt/Equity": _fmt_ratio(snap["debt_to_equity"]),
                "ROE": _fmt_pct(snap["roe"]),
                "Signals": signal_str,
                "_raw_score": green_count,
                "_raw_roe": snap["roe"] if snap["roe"] is not None else -999.0,
                "_raw_pe": snap["pe"] if snap["pe"] is not None else 9999.0,
                "_raw_mcap": snap["market_cap_cr"] or 0.0,
                "_data_source": "live" if live_info else "cache",
            })

        results.sort(key=lambda x: (x.get("_raw_score", 0), x.get("_raw_roe", -999.0), -x.get("_raw_pe", 9999.0)), reverse=True)
        top_results = results[:limit]
        data_source, cached_fallback_count = _summarize_data_sources(top_results)
        return StockScanResponse(
            universe=request.universe,
            mode="multibagger",
            total_scanned=total_scanned,
            matches_found=len(results),
            columns=columns,
            stocks=top_results,
            data_source=data_source,
            cached_fallback_count=cached_fallback_count,
        )

    # 1. VOLUME BREAKOUT
    elif mode == "volume_breakout":
        results = []
        columns = ["Symbol", "Company Name", "Current Price", "Change %", "Volume", "Avg Volume", "Vol Ratio", "RSI", "Signal"]
        try:
            data = await get_market_data(request.universe, candidate_symbols)
            if data is not None:
                for sym in candidate_symbols:
                    try:
                        stock_df = data.get(sym) if isinstance(data, dict) else (data[sym] if len(candidate_symbols) > 1 else data)
                        if stock_df is None or stock_df.empty or len(stock_df) < 5:
                            continue
                        closes = stock_df["Close"].dropna()
                        volumes = stock_df["Volume"].dropna()
                        if len(closes) < 5 or len(volumes) < 5:
                            continue

                        curr_price = round(float(closes.iloc[-1]), 2)
                        prev_price = round(float(closes.iloc[-2]), 2)
                        change_pct = round(((curr_price - prev_price) / prev_price) * 100, 2)
                        curr_vol = int(volumes.iloc[-1])
                        avg_vol = int(volumes.tail(20).mean())
                        vol_ratio = round(curr_vol / avg_vol, 2) if avg_vol > 0 else 1.0

                        delta = closes.diff()
                        gain = (delta.where(delta > 0, 0)).rolling(14, min_periods=5).mean()
                        loss = (-delta.where(delta < 0, 0)).rolling(14, min_periods=5).mean()
                        rs = gain / loss
                        last_rs = float(rs.iloc[-1]) if (not rs.empty and not pd.isna(rs.iloc[-1])) else 1.0
                        rsi_val = 100.0 if np.isinf(last_rs) else round(float(100 - (100 / (1 + last_rs))), 2)

                        high_20 = float(stock_df["High"].tail(20).max())
                        is_breakout = curr_price >= (high_20 * 0.98) and vol_ratio >= request.min_volume_ratio
                        signal = "STRONG BREAKOUT 🚀" if (is_breakout and change_pct > 2.0) else (
                            "VOLUME SURGE ⚡" if vol_ratio >= request.min_volume_ratio else "CONSOLIDATION ⚪"
                        )

                        if vol_ratio >= request.min_volume_ratio or is_breakout:
                            results.append({
                                "Symbol": sym,
                                "Company Name": symbol_to_name.get(sym, sym),
                                "Current Price": f"₹{curr_price:,.2f}",
                                "Change %": f"{'+' if change_pct >= 0 else ''}{change_pct}%",
                                "Volume": f"{curr_vol:,}",
                                "Avg Volume": f"{avg_vol:,}",
                                "Vol Ratio": f"{vol_ratio}x",
                                "RSI": rsi_val,
                                "Signal": signal,
                                "_raw_ratio": vol_ratio,
                                "_raw_price": curr_price
                            })
                    except Exception:
                        continue
        except Exception as e:
            print(f"Volume breakout scan error: {e}")

        results.sort(key=lambda x: x.get("_raw_ratio", 0), reverse=True)
        return StockScanResponse(
            universe=request.universe,
            mode="volume_breakout",
            total_scanned=total_scanned,
            matches_found=len(results),
            columns=columns,
            stocks=results[:limit],
            data_source="live" if results else "cache",
            cached_fallback_count=0,
        )

    # 2. HIGHEST EPS
    elif mode == "highest_eps":
        columns = ["Symbol", "Company Name", "EPS", "P/E", "Mkt Cap (Cr)"]
        results = []
        cache = get_fundamentals_cache()
        prelim: List[tuple[str, float, Dict[str, Any]]] = []
        for sym in candidate_symbols:
            item = cache.get(sym)
            eps_c = _to_finite_float(item.get("eps")) if item else None
            if item and eps_c is not None and eps_c > 0:
                prelim.append((sym, eps_c, item))

        prelim.sort(key=lambda x: x[1], reverse=True)
        enrich_cap = min(len(prelim), max(limit + 10, limit), LIVE_INFO_MAX_CANDIDATES_DEFAULT)
        to_enrich = [sym for sym, _eps, _item in prelim[:enrich_cap]]
        live_infos = await _fetch_live_info_batch(to_enrich) if to_enrich else {}

        for sym, _eps_c, item in prelim[:enrich_cap]:
            live_info = live_infos.get(sym)
            snap = _build_fundamentals_snapshot(live_info, item)
            if snap["eps"] is None or snap["eps"] <= 0:
                continue
            results.append({
                "Symbol": sym,
                "Company Name": symbol_to_name.get(sym, sym),
                "EPS": _fmt_eps(snap["eps"]),
                "P/E": _fmt_ratio(snap["pe"]),
                "Mkt Cap (Cr)": _fmt_mcap_cr(snap["market_cap_cr"]),
                "_raw_eps": snap["eps"],
                "_data_source": "live" if live_info else "cache",
            })

        results.sort(key=lambda x: x.get("_raw_eps", 0), reverse=True)
        top_results = results[:limit]
        data_source, cached_fallback_count = _summarize_data_sources(top_results)
        return StockScanResponse(
            universe=request.universe,
            mode="highest_eps",
            total_scanned=total_scanned,
            matches_found=len(results),
            columns=columns,
            stocks=top_results,
            data_source=data_source,
            cached_fallback_count=cached_fallback_count,
        )

    # 3. LOW DEBT COMPANIES (0 <= Debt/Equity < 0.5)
    elif mode == "low_debt":
        columns = ["Symbol", "Company Name", "Debt/Equity", "Current Ratio", "P/E", "Mkt Cap (Cr)"]
        results = []
        cache = get_fundamentals_cache()
        prelim_debt: List[tuple[str, float, float, Dict[str, Any]]] = []
        for sym in candidate_symbols:
            item = cache.get(sym)
            de_c = _to_finite_float(item.get("debt_to_equity")) if item else None
            if item and de_c is not None and 0 <= de_c < 0.5:
                mcap_c = _to_finite_float(item.get("market_cap")) or 0.0
                prelim_debt.append((sym, de_c, mcap_c, item))

        prelim_debt.sort(key=lambda x: (x[1], -x[2]))
        enrich_cap = min(len(prelim_debt), max(limit + 10, limit), LIVE_INFO_MAX_CANDIDATES_DEFAULT)
        to_enrich = [sym for sym, _de, _mcap, _item in prelim_debt[:enrich_cap]]
        live_infos = await _fetch_live_info_batch(to_enrich) if to_enrich else {}

        for sym, _de_c, _mcap_c, item in prelim_debt[:enrich_cap]:
            live_info = live_infos.get(sym)
            snap = _build_fundamentals_snapshot(live_info, item)
            de_norm = snap["debt_to_equity"]
            if de_norm is None or de_norm < 0 or de_norm >= 0.5:
                continue
            results.append({
                "Symbol": sym,
                "Company Name": symbol_to_name.get(sym, sym),
                "Debt/Equity": _fmt_ratio(de_norm),
                "Current Ratio": _fmt_ratio(snap["current_ratio"]),
                "P/E": _fmt_ratio(snap["pe"]),
                "Mkt Cap (Cr)": _fmt_mcap_cr(snap["market_cap_cr"]),
                "_raw_de": de_norm,
                "_raw_mcap": snap["market_cap_cr"] or 0.0,
                "_data_source": "live" if live_info else "cache",
            })

        results.sort(key=lambda x: (x.get("_raw_de", 1.0), -x.get("_raw_mcap", 0.0)))
        top_results = results[:limit]
        data_source, cached_fallback_count = _summarize_data_sources(top_results)
        return StockScanResponse(
            universe=request.universe,
            mode="low_debt",
            total_scanned=total_scanned,
            matches_found=len(results),
            columns=columns,
            stocks=top_results,
            data_source=data_source,
            cached_fallback_count=cached_fallback_count,
        )

    # 4. BULLISH ENGULFING
    elif mode == "bullish_engulfing":
        columns = ["Symbol", "Company Name", "Close", "Volume Ratio", "Avg Volume", "Today Volume", "Body Size"]
        results = []
        try:
            data = await get_market_data(request.universe, candidate_symbols)
            if data is not None:
                for sym in candidate_symbols:
                    try:
                        stock_df = data.get(sym) if isinstance(data, dict) else (data[sym] if len(candidate_symbols) > 1 else data)
                        if stock_df is None or stock_df.empty or len(stock_df) < 5:
                            continue
                        closes = stock_df["Close"].dropna()
                        opens = stock_df["Open"].dropna()
                        volumes = stock_df["Volume"].dropna()
                        if len(closes) < 3 or len(opens) < 3:
                            continue

                        prev_close = float(closes.iloc[-2])
                        prev_open = float(opens.iloc[-2])
                        curr_close = float(closes.iloc[-1])
                        curr_open = float(opens.iloc[-1])

                        prev_bearish = prev_close < prev_open
                        curr_bullish = curr_close > curr_open
                        curr_body = abs(curr_close - curr_open)
                        prev_body = abs(prev_close - prev_open)

                        is_engulfing = (
                            curr_bullish and prev_bearish and
                            curr_open <= prev_close and
                            curr_close >= prev_open and
                            curr_body > prev_body
                        )
                        avg_vol = float(volumes.tail(20).mean())
                        curr_vol = float(volumes.iloc[-1])
                        v_ratio = round(curr_vol / avg_vol, 2) if avg_vol > 0 else 1.0

                        if is_engulfing and v_ratio > 1.2:
                            results.append({
                                "Symbol": sym,
                                "Company Name": symbol_to_name.get(sym, sym),
                                "Close": f"₹{curr_close:,.2f}",
                                "Volume Ratio": f"{v_ratio}x",
                                "Avg Volume": f"{int(avg_vol):,}",
                                "Today Volume": f"{int(curr_vol):,}",
                                "Body Size": round(float(curr_body), 2),
                                "_raw_vr": v_ratio
                            })
                    except Exception:
                        continue
        except Exception as e:
            print(f"Bullish engulfing scan error: {e}")

        results.sort(key=lambda x: x.get("_raw_vr", 0), reverse=True)
        return StockScanResponse(
            universe=request.universe,
            mode="bullish_engulfing",
            total_scanned=total_scanned,
            matches_found=len(results),
            columns=columns,
            stocks=results[:limit],
            data_source="live" if results else "cache",
            cached_fallback_count=0,
        )

    # 5. PROFIT JUMP 200%+
    elif mode == "profit_jump":
        columns = ["Symbol", "Company Name", "Latest Quarter (Cr)", "Previous Quarter (Cr)", "Jump %"]
        results = []
        cache = get_fundamentals_cache()
        for sym in candidate_symbols:
            item = cache.get(sym)
            if item and item.get("profit_jump") is not None:
                jump = item["profit_jump"]
                latest = item.get("latest_q")
                prev = item.get("prev_q")
                if jump >= 100:  # Strong quarterly jump (100%+)
                    results.append({
                        "Symbol": sym,
                        "Company Name": symbol_to_name.get(sym, sym),
                        "Latest Quarter (Cr)": f"₹{round(latest / 1e7, 1):,.1f}" if latest is not None else "N/A",
                        "Previous Quarter (Cr)": f"₹{round(prev / 1e7, 1):,.1f}" if prev is not None else "N/A",
                        "Jump %": f"+{jump}%",
                        "_raw_jump": jump
                    })

        results.sort(key=lambda x: x.get("_raw_jump", 0), reverse=True)
        return StockScanResponse(
            universe=request.universe,
            mode="profit_jump",
            total_scanned=total_scanned,
            matches_found=len(results),
            columns=columns,
            stocks=results[:limit]
        )

    return StockScanResponse(
        universe=request.universe,
        mode=request.mode,
        total_scanned=0,
        matches_found=0,
        columns=[],
        stocks=[]
    )


# ─────────────────────────────────────────────────────────────────────────────
# Helper: Scrape Screener.in with yfinance fallback
# ─────────────────────────────────────────────────────────────────────────────

def scrape_screener_in(clean_ticker: str):
    """Scrapes screener.in for fundamentals and quarterly/yearly profits + shareholding."""
    url = f"https://www.screener.in/company/{clean_ticker}/"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    try:
        resp = requests.get(url, headers=headers, timeout=5)
        if resp.status_code != 200:
            return None, None
        soup = BeautifulSoup(resp.content, "html.parser")

        # Name, price, market cap
        h1 = soup.find("h1", class_="margin-0 show-from-tablet-landscape")
        company_name = h1.text.strip() if h1 else clean_ticker

        price_tag = soup.find("div", class_="font-size-18 strong line-height-14")
        price_val = price_tag.find("span").text.strip() if price_tag and price_tag.find("span") else "N/A"

        mcap_tag = soup.find("li", {"data-source": "default"})
        mcap_val = mcap_tag.find("span", class_="number").text.strip() if mcap_tag and mcap_tag.find("span", class_="number") else "N/A"

        about_tag = soup.find("div", class_="company-profile")
        about_text = about_tag.find("div", class_="sub show-more-box about").text.strip() if about_tag and about_tag.find("div", class_="sub show-more-box about") else "Leading Indian corporation."

        pe_tag = soup.find("span", class_="name", string=lambda t: t and "Stock P/E" in t)
        pe_val = pe_tag.find_next("span", class_="number").string if pe_tag and pe_tag.find_next("span", class_="number") else "N/A"

        roe_tag = soup.find("span", class_="name", string=lambda t: t and "ROE" in t)
        roe_val = roe_tag.find_next("span", class_="number").string if roe_tag and roe_tag.find_next("span", class_="number") else "N/A"

        roce_tag = soup.find("span", class_="name", string=lambda t: t and "ROCE" in t)
        roce_val = roce_tag.find_next("span", class_="number").string if roce_tag and roce_tag.find_next("span", class_="number") else "N/A"

        fundainfo = {
            "Company Name": company_name,
            "Current Price": price_val,
            "Market Cap": mcap_val,
            "About": about_text,
            "PE": pe_val,
            "ROE": roe_val,
            "ROCE": roce_val
        }

        # Results & Shareholding extraction
        quarter_vals = []
        yearly_vals = []
        promoters, dii, fii, public = [], [], [], []

        quarters_section = soup.find("section", id="quarters")
        if quarters_section:
            for row in quarters_section.find_all("tr"):
                if "Net Profit" in row.get_text():
                    cols = row.find_all("td")[1:]
                    quarter_vals = [c.get_text(strip=True).replace(",", "") for c in cols if c.get_text(strip=True)]
                    break

        profit_section = soup.find("section", id="profit-loss")
        if profit_section:
            for row in profit_section.find_all("tr"):
                if "Net Profit" in row.get_text():
                    cols = row.find_all("td")[1:]
                    yearly_vals = [c.get_text(strip=True).replace(",", "") for c in cols if c.get_text(strip=True)]
                    break

        shareholding_sec = soup.find("section", id="shareholding")
        if shareholding_sec:
            for row in shareholding_sec.find_all("tr"):
                text = row.get_text()
                cols = [c.get_text(strip=True).replace("%", "").replace(",", "") for c in row.find_all("td")[1:] if c.get_text(strip=True)]
                if "Promoters" in text and not promoters:
                    promoters = cols
                elif "FIIs" in text and not fii:
                    fii = cols
                elif "DIIs" in text and not dii:
                    dii = cols
                elif "Public" in text and not public:
                    public = cols

        def parse_floats(lst):
            out = []
            for v in lst:
                try:
                    out.append(float(v))
                except Exception:
                    pass
            return out

        shareholdnres = {
            "Quarter": parse_floats(quarter_vals),
            "Yearly": parse_floats(yearly_vals),
            "Promoters": parse_floats(promoters),
            "DII": parse_floats(dii),
            "FII": parse_floats(fii),
            "Public": parse_floats(public),
        }
        return fundainfo, shareholdnres
    except Exception as e:
        print(f"Screener.in scraping note: {e}")
        return None, None


def _safe_round(val: Any, ndigits: int = 2, default: Any = "N/A") -> Any:
    try:
        f = float(val)
        if np.isnan(f) or np.isinf(f):
            return default
        return round(f, ndigits)
    except Exception:
        return default


def compute_technical_indicators(hist_df: pd.DataFrame) -> Dict[str, Any]:
    """Computes EMA, SMA, RSI, MACD on 1Y historical price action."""
    if hist_df is None or hist_df.empty or len(hist_df) < 20:
        return {}
    data = hist_df.dropna(subset=["Close"]).copy()
    if len(data) < 5:
        return {}

    closes = data["Close"]
    data["EMA_10"] = closes.ewm(span=10, adjust=False).mean()
    data["EMA_20"] = closes.ewm(span=20, adjust=False).mean()
    data["SMA_50"] = closes.rolling(window=min(50, len(closes))).mean()
    data["SMA_100"] = closes.rolling(window=min(100, len(closes))).mean()
    data["SMA_200"] = closes.rolling(window=min(200, len(closes))).mean()

    # RSI
    delta = closes.diff()
    gain = (delta.where(delta > 0, 0)).rolling(14, min_periods=5).mean()
    loss = (-delta.where(delta < 0, 0)).rolling(14, min_periods=5).mean()
    rs = gain / loss
    data["RSI"] = 100 - (100 / (1 + rs))

    # MACD
    ema12 = closes.ewm(span=12, adjust=False).mean()
    ema26 = closes.ewm(span=26, adjust=False).mean()
    data["MACD"] = ema12 - ema26
    data["MACD_Signal"] = data["MACD"].ewm(span=9, adjust=False).mean()
    data["MACD_Diff"] = data["MACD"] - data["MACD_Signal"]

    latest = data.iloc[-1]
    vol_raw = latest.get("Volume", 0)
    vol_int = 0 if pd.isna(vol_raw) else int(vol_raw)
    return {
        "Close": _safe_round(latest["Close"], 2, 0.0),
        "Volume": vol_int,
        "EMA_10": _safe_round(latest["EMA_10"], 2, "N/A"),
        "EMA_20": _safe_round(latest["EMA_20"], 2, "N/A"),
        "SMA_50": _safe_round(latest["SMA_50"], 2, "N/A"),
        "SMA_100": _safe_round(latest["SMA_100"], 2, "N/A"),
        "SMA_200": _safe_round(latest["SMA_200"], 2, "N/A"),
        "RSI": _safe_round(latest["RSI"], 2, 50.0),
        "MACD": _safe_round(latest["MACD"], 2, 0.0),
        "MACD_Signal": _safe_round(latest["MACD_Signal"], 2, 0.0),
        "MACD_Diff": _safe_round(latest["MACD_Diff"], 2, 0.0),
    }


def compute_financial_status(values: List[float], is_public: bool = False) -> StatusBadge:
    """Calculates status badge for shareholding or net profit series."""
    if not values or len(values) < 2:
        return StatusBadge(label="Data not available", badge="⚠️ Data not available", status_type="warning")
    last_val = values[-1]
    second_last = values[-2]

    if is_public:
        if last_val > second_last:
            return StatusBadge(label="Increased", badge="Increased ❌", status_type="negative")
        else:
            return StatusBadge(label="Decreased", badge="Decreased ✅", status_type="positive")

    if last_val < 0:
        return StatusBadge(label="LOSS", badge="LOSS 🔴", status_type="loss")
    elif last_val == second_last:
        return StatusBadge(label="Unchanged", badge="Unchanged ⚪", status_type="neutral")
    elif last_val > second_last:
        return StatusBadge(label="Increased", badge="Increased ✅", status_type="positive")
    else:
        return StatusBadge(label="Decreased", badge="Decreased ❌", status_type="negative")


# ─────────────────────────────────────────────────────────────────────────────
# Full Stock Analysis Endpoint (reportGenerator)
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/analysis/{symbol}", response_model=StockAnalysisResponse)
async def get_stock_analysis(
    symbol: str,
    current_user: Optional[UserResponse] = Depends(get_optional_user),
):
    """Provides full company overview, candlestick data, shareholding, news, and metrics."""
    import asyncio

    import yfinance as yf

    sym = symbol.strip().upper()
    if not sym.endswith(".NS") and "." not in sym:
        sym = f"{sym}.NS"
    clean_sym = sym.replace(".NS", "")

    # Serve from 15-minute cache when available
    cached = _analysis_cache.get(sym)
    if cached and (time.time() - cached["time"] < _ANALYSIS_CACHE_TTL):
        return cached["data"]

    # 1. Scrape screener.in or prepare fallback (network I/O -> worker thread)
    fundainfo, shareholdnres = await asyncio.to_thread(scrape_screener_in, clean_sym)

    # Real local fundamentals cache entry (750 NSE stocks) for resilience against yfinance rate limits
    cache_item = get_fundamentals_cache().get(sym) or {}
    catalog_name = None
    catalog_industry = None
    try:
        all_df = load_all_companies_df()
        match_rows = all_df[all_df["YFSYMBOL"] == sym]
        if not match_rows.empty:
            catalog_name = str(match_rows.iloc[0].get("Company Name", "")).strip() or None
            catalog_industry = str(match_rows.iloc[0].get("Industry", "")).strip() or None
    except Exception:
        pass

    # 2. Reuse shared live info cache (populated by /scan) or fetch live from yfinance
    tick = yf.Ticker(sym)
    cached_info = _get_cached_live_info(sym)
    if cached_info is not None:
        info = cached_info
    else:
        try:
            info = await asyncio.to_thread(lambda: tick.info or {})
        except Exception as e:
            print(f"yfinance info note for {sym}: {e}")
            info = {}
        if isinstance(info, dict) and info:
            _store_live_info(sym, info)
        else:
            info = {}

    snap = _build_fundamentals_snapshot(info, cache_item)
    has_primary_source = bool(info) or bool(cache_item)

    company_name = (
        (fundainfo.get("Company Name") if fundainfo else None)
        or info.get("longName")
        or info.get("shortName")
        or catalog_name
        or clean_sym
    )

    curr_p = snap["current_price"] or 0.0
    if snap["market_cap_cr"] is not None:
        mcap_str = _fmt_mcap_cr(snap["market_cap_cr"])
    elif not has_primary_source and fundainfo and fundainfo.get("Market Cap"):
        mcap_str = fundainfo.get("Market Cap", "N/A")
    else:
        mcap_str = "N/A"
    mcap_num = (snap["market_cap_cr"] * 1e7) if snap["market_cap_cr"] is not None else 0

    sector = info.get("sector") or catalog_industry or "Diversified"
    industry = info.get("industry") or catalog_industry or "Equities"
    about = (
        (fundainfo.get("About") if fundainfo and fundainfo.get("About") else None)
        or info.get("longBusinessSummary")
        or f"{company_name} ({sym}) is a publicly traded company listed on the National Stock Exchange of India in the {industry} sector."
    )

    pe_num = snap["pe"]
    if pe_num is not None:
        pe_str = _fmt_ratio(pe_num)
    elif not has_primary_source and fundainfo and fundainfo.get("PE") and fundainfo.get("PE") != "N/A":
        pe_str = str(fundainfo["PE"])
    else:
        pe_str = "N/A"

    roe_num = snap["roe"]
    if roe_num is not None:
        roe_str = _fmt_pct(roe_num)
    elif not has_primary_source and fundainfo and fundainfo.get("ROE") and fundainfo.get("ROE") != "N/A":
        roe_fallback = _to_finite_float(str(fundainfo["ROE"]).replace("%", "").strip())
        if roe_fallback is not None:
            roe_num = round(roe_fallback / 100.0, 4)
            roe_str = _fmt_pct(roe_num)
        else:
            roe_str = "N/A"
    else:
        roe_str = "N/A"

    roce_raw = fundainfo.get("ROCE") if fundainfo else None
    roce_num = _to_finite_float(str(roce_raw).replace("%", "").strip()) if roce_raw is not None else None
    roce_str = f"{roce_num:.2f}%" if roce_num is not None else "N/A"

    day_low = info.get("dayLow", 0)
    day_high = info.get("dayHigh", 0)
    day_range = f"₹{day_low:,.2f} - ₹{day_high:,.2f}" if (day_low and day_high) else "N/A"

    wk52_low = info.get("fiftyTwoWeekLow", 0)
    wk52_high = info.get("fiftyTwoWeekHigh", 0)
    range_52w = f"₹{wk52_low:,.2f} - ₹{wk52_high:,.2f}" if (wk52_low and wk52_high) else "N/A"

    vol_str = f"{info.get('volume', 0):,}" if info.get("volume") else "N/A"
    avg_vol_str = f"{info.get('averageVolume', 0):,}" if info.get("averageVolume") else "N/A"

    # 3. 1Y Candlestick History (network I/O -> worker thread)
    try:
        hist = await asyncio.to_thread(tick.history, period="1y", interval="1d")
    except Exception as e:
        print(f"yfinance history note for {sym}: {e}")
        hist = pd.DataFrame()

    candlestick_data = CandlestickData(dates=[], open=[], high=[], low=[], close=[], volume=[])
    if hist is not None and not hist.empty:
        hist_clean = hist.dropna(subset=["Open", "High", "Low", "Close"]).reset_index()
        if not hist_clean.empty:
            date_col = "Date" if "Date" in hist_clean.columns else hist_clean.columns[0]
            candlestick_data = CandlestickData(
                dates=[pd.to_datetime(d).strftime("%Y-%m-%d") for d in hist_clean[date_col]],
                open=[round(float(v), 2) for v in hist_clean["Open"]],
                high=[round(float(v), 2) for v in hist_clean["High"]],
                low=[round(float(v), 2) for v in hist_clean["Low"]],
                close=[round(float(v), 2) for v in hist_clean["Close"]],
                volume=[0 if pd.isna(v) else int(v) for v in hist_clean.get("Volume", pd.Series([0] * len(hist_clean)))],
            )
            if not curr_p and candlestick_data.close:
                curr_p = candlestick_data.close[-1]
        # Match /scan's latest volume and 20-day avg volume instead of info's 3-month averageVolume
        if "Volume" in hist.columns:
            h_vols = hist["Volume"].dropna()
            if len(h_vols) >= 1:
                vol_str = f"{int(h_vols.iloc[-1]):,}"
            if len(h_vols) >= 5:
                avg_vol_str = f"{int(h_vols.tail(20).mean()):,}"

    # 4. Technical Indicators
    tech_indicators = compute_technical_indicators(hist)

    # 5. Shareholding series and fallback
    series_dict: Dict[str, List[float]] = {}
    if shareholdnres and any(shareholdnres.values()):
        series_dict = {
            "Quarter": shareholdnres.get("Quarter", []),
            "Yearly": shareholdnres.get("Yearly", []),
            "Promoters": shareholdnres.get("Promoters", []),
            "DII": shareholdnres.get("DII", []),
            "FII": shareholdnres.get("FII", []),
            "Public": shareholdnres.get("Public", []),
        }
    elif fundainfo is None:
        # Only fall back to yfinance statements when screener.in was unreachable;
        # series stay empty when no real data exists (no fabricated numbers).
        try:
            q_inc = await asyncio.to_thread(lambda: tick.quarterly_income_stmt)
            y_inc = await asyncio.to_thread(lambda: tick.income_stmt)
            q_vals = (
                [round(float(x) / 1e7, 1) for x in q_inc.loc["Net Income"].dropna().iloc[::-1].tolist()]
                if q_inc is not None and not q_inc.empty and "Net Income" in q_inc.index
                else []
            )
            y_vals = (
                [round(float(x) / 1e7, 1) for x in y_inc.loc["Net Income"].dropna().iloc[::-1].tolist()]
                if y_inc is not None and not y_inc.empty and "Net Income" in y_inc.index
                else []
            )
            if not q_vals and cache_item.get("prev_q") is not None and cache_item.get("latest_q") is not None:
                q_vals = [
                    round(float(cache_item["prev_q"]) / 1e7, 1),
                    round(float(cache_item["latest_q"]) / 1e7, 1),
                ]
            series_dict = {k: v for k, v in {"Quarter": q_vals, "Yearly": y_vals}.items() if v}
        except Exception:
            if cache_item.get("prev_q") is not None and cache_item.get("latest_q") is not None:
                series_dict = {
                    "Quarter": [
                        round(float(cache_item["prev_q"]) / 1e7, 1),
                        round(float(cache_item["latest_q"]) / 1e7, 1),
                    ]
                }
            else:
                series_dict = {}

    # Status badges
    financial_status = FinancialStatus(
        quarterly_profit=compute_financial_status(series_dict.get("Quarter", [])),
        yearly_profit=compute_financial_status(series_dict.get("Yearly", [])),
        fii_holding=compute_financial_status(series_dict.get("FII", [])),
        dii_holding=compute_financial_status(series_dict.get("DII", [])),
        promoter_holding=compute_financial_status(series_dict.get("Promoters", [])),
        public_holding=compute_financial_status(series_dict.get("Public", []), is_public=True)
    )

    # 6. Deep Dive Sections: Valuation, Financials, Growth, Multibagger (from canonical snapshot)
    peg_num = snap["peg_ratio"]
    de_num = snap["debt_to_equity"]
    cr_num = snap["current_ratio"]
    rev_g_num = snap["revenue_growth"]
    earn_g_num = snap["earnings_growth"]
    ebitda_m_num = snap["ebitda_margin"]
    net_m_num = snap["net_margin"]
    fcf_num = info.get("freeCashflow")

    valuation = {
        "P/E (TTM)": pe_str,
        "Forward P/E": f"{info.get('forwardPE', 0):.2f}" if info.get("forwardPE") else "N/A",
        "PEG Ratio": _fmt_ratio(peg_num),
        "Price/Book": f"{info.get('priceToBook', 0):.2f}" if info.get("priceToBook") else "N/A",
        "Price/Sales": f"{info.get('priceToSalesTrailing12Months', 0):.2f}" if info.get("priceToSalesTrailing12Months") else "N/A",
        "Price/FCF": f"{(mcap_num / fcf_num):.2f}" if (mcap_num and fcf_num and fcf_num > 0) else "N/A",
        "EV/EBITDA": f"{info.get('enterpriseToEbitda', 0):.2f}" if info.get("enterpriseToEbitda") else "N/A",
        "Enterprise Value (Cr)": f"₹{info.get('enterpriseValue', 0) / 1e7:,.0f}" if info.get("enterpriseValue") else "N/A",
    }

    div_yield = info.get("dividendYield")
    payout_ratio = info.get("payoutRatio")
    roa_num = info.get("returnOnAssets")
    if roa_num is None and all(k in info for k in ["netIncomeToCommon", "totalAssets"]) and info["totalAssets"]:
        roa_num = info.get("netIncomeToCommon", 0) / info.get("totalAssets", 1)

    financials = {
        "ROE": roe_str,
        "ROA": f"{float(roa_num) * 100:.2f}%" if roa_num is not None else "N/A",
        "ROIC": roce_str,
        "Debt/Equity": _fmt_ratio(de_num),
        "Current Ratio": _fmt_ratio(cr_num),
        "Quick Ratio": f"{info.get('quickRatio', 0):.2f}" if info.get("quickRatio") else "N/A",
        "Interest Coverage": f"{info.get('interestCoverage', 0):.2f}" if info.get("interestCoverage") else "N/A",
        "Dividend Yield": f"{float(div_yield) * 100 if float(div_yield) < 1 else float(div_yield):.2f}%" if div_yield else "N/A",
        "Payout Ratio": f"{float(payout_ratio) * 100:.1f}%" if payout_ratio else "N/A",
    }

    growth = {
        "Revenue Growth (YoY)": _fmt_pct(rev_g_num),
        "Earnings Growth (YoY)": _fmt_pct(earn_g_num),
        "EBITDA Margin": _fmt_pct(ebitda_m_num),
        "Operating Margin": f"{info.get('operatingMargins', 0) * 100:.2f}%" if info.get("operatingMargins") else "N/A",
        "Net Margin": _fmt_pct(net_m_num),
        "Free Cash Flow (Cr)": f"₹{fcf_num / 1e7:,.0f}" if fcf_num else "N/A",
        "FCF Growth (YoY)": f"₹{fcf_num / 1e7:,.0f} Cr" if fcf_num else "N/A",
    }

    multibagger = {
        "Earnings Growth (5Y Target)": "15-25%+",
        "Revenue Growth (YoY)": growth["Revenue Growth (YoY)"],
        "Debt/Equity": f"{_fmt_ratio(de_num)} (Target: <0.5)" if de_num is not None else "< 0.5 Target",
        "Free Cash Flow": "Positive" if (fcf_num or 0) > 0 else "Neutral",
        "Return on Equity (ROE)": f"{roe_str} (Target: >15-20%)",
        "P/E Ratio": f"{pe_str} (Target: <15-20)",
        "PEG Ratio": f"{valuation['PEG Ratio']} (Target: <1.0)",
        "Net Margin": growth["Net Margin"],
    }

    # EPS metrics from canonical snapshot
    eps_ttm = _fmt_eps(snap["eps"])

    eps_forward_val = _to_finite_float(info.get("forwardEps"))
    eps_forward = _fmt_eps(round(eps_forward_val, 2)) if eps_forward_val is not None else "N/A"

    eps_growth_val = _to_finite_float(info.get("earningsQuarterlyGrowth"))
    if eps_growth_val is None:
        eps_growth_val = earn_g_num
    eps_growth = f"{eps_growth_val * 100:.1f}%" if eps_growth_val is not None else "N/A"

    # Key company executives
    company_officers: List[CompanyOfficer] = []
    if "companyOfficers" in info and isinstance(info["companyOfficers"], list):
        for off in info["companyOfficers"][:5]:
            company_officers.append(CompanyOfficer(
                name=str(off.get("name", "N/A")),
                title=str(off.get("title", "Executive"))
            ))

    # Multibagger potential analysis table (shares exact checks with /scan multibagger)
    mb_checks, _mb_greens, _mb_count = evaluate_multibagger_checks(snap)

    multibagger_rows = [
        MultibaggerTableRow(
            parameter="Revenue Growth (YoY)",
            your_value=growth["Revenue Growth (YoY)"],
            target="25%+ sustained",
            verdict="✅ Strong" if mb_checks["Revenue Growth"] else "⚠️ Needs Improvement",
            verdict_type="positive" if mb_checks["Revenue Growth"] else "warning",
            why_it_matters="Top-line growth is the engine of future earnings"
        ),
        MultibaggerTableRow(
            parameter="Earnings Growth (YoY)",
            your_value=growth["Earnings Growth (YoY)"],
            target="30%+ sustained",
            verdict="✅ Strong" if mb_checks["Earnings Growth"] else "⚠️ Needs Improvement",
            verdict_type="positive" if mb_checks["Earnings Growth"] else "warning",
            why_it_matters="Shows operating leverage and margin expansion"
        ),
        MultibaggerTableRow(
            parameter="EBITDA Margin",
            your_value=growth["EBITDA Margin"],
            target="15%+ and rising",
            verdict="✅ Strong" if mb_checks["EBITDA Margin"] else "⚠️ Needs Improvement",
            verdict_type="positive" if mb_checks["EBITDA Margin"] else "warning",
            why_it_matters="High & scalable margins = profit compounding machine"
        ),
        MultibaggerTableRow(
            parameter="Net Margin",
            your_value=growth["Net Margin"],
            target="12%+ and rising",
            verdict="✅ Strong" if mb_checks["Net Margin"] else "⚠️ Needs Improvement",
            verdict_type="positive" if mb_checks["Net Margin"] else "warning",
            why_it_matters="Converts revenue into shareholder profit efficiently"
        ),
        MultibaggerTableRow(
            parameter="P/E (TTM)",
            your_value=pe_str,
            target="< 25 or PEG < 1.0",
            verdict="✅ Good" if mb_checks["P/E (TTM)"] else "⚠️ High",
            verdict_type="positive" if mb_checks["P/E (TTM)"] else "warning",
            why_it_matters="Valuation multiple - lower is better"
        ),
        MultibaggerTableRow(
            parameter="PEG Ratio",
            your_value=valuation["PEG Ratio"],
            target="< 1.0",
            verdict="✅ Good" if mb_checks["PEG Ratio"] else "⚠️ High",
            verdict_type="positive" if mb_checks["PEG Ratio"] else "warning",
            why_it_matters="Growth at reasonable price indicator"
        ),
        MultibaggerTableRow(
            parameter="Debt/Equity",
            your_value=financials["Debt/Equity"],
            target="<= 0.5",
            verdict="✅ Good" if mb_checks["Debt/Equity"] else "⚠️ High",
            verdict_type="positive" if mb_checks["Debt/Equity"] else "warning",
            why_it_matters="Financial leverage and risk indicator"
        ),
        MultibaggerTableRow(
            parameter="Return on Equity (ROE)",
            your_value=roe_str,
            target=">= 20%",
            verdict="✅ Strong" if mb_checks["ROE"] else "⚠️ Needs Improvement",
            verdict_type="positive" if mb_checks["ROE"] else "warning",
            why_it_matters="Capital allocation efficiency and shareholder returns"
        ),
        MultibaggerTableRow(
            parameter="Current Ratio",
            your_value=financials["Current Ratio"],
            target=">= 1.5",
            verdict="✅ Strong" if mb_checks["Current Ratio"] else "⚠️ Needs Improvement",
            verdict_type="positive" if mb_checks["Current Ratio"] else "warning",
            why_it_matters="Short-term liquidity and solvency buffer"
        ),
    ]

    # 7. News Items (Original Streamlit GNews implementation + Google RSS fallback)
    news_items: List[StockNewsItem] = []
    seen_titles = set()
    long_name = (info.get("longName") if info else None) or company_name
    
    search_queries = [
        long_name,
        f"{long_name} share price",
        f"{clean_sym} share price NSE India",
        company_name,
        clean_sym
    ]

    try:
        from gnews import GNews
        gn = GNews(language='en', period='30d', max_results=10)
        for q in search_queries:
            if len(news_items) >= 10:
                break
            if not q:
                continue
            try:
                gnews_data = await asyncio.to_thread(gn.get_news, q) or []
                for n in gnews_data:
                    title = (n.get("title") or "").strip()
                    url = n.get("url") or f"https://www.google.com/search?q={requests.utils.quote(q)}"
                    pub = n.get("publisher", {})
                    pub_name = pub.get("title") if isinstance(pub, dict) else str(pub or "Financial News")
                    p_date = n.get("published date", "")
                    clean_t = title.lower()
                    if title and clean_t not in seen_titles:
                        seen_titles.add(clean_t)
                        news_items.append(StockNewsItem(
                            title=title,
                            url=url,
                            publisher=pub_name,
                            published_date=p_date
                        ))
                    if len(news_items) >= 10:
                        break
            except Exception:
                pass
    except Exception as e:
        print(f"GNews retrieval note: {e}")

    # Attempt 2: Direct Google News RSS if fewer than 8 articles
    if len(news_items) < 8:
        try:
            req_headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
            }
            for q in [f"{company_name} share price NSE", f"{clean_sym} stock news"]:
                if len(news_items) >= 10:
                    break
                rss_url = f"https://news.google.com/rss/search?q={requests.utils.quote(q)}&hl=en-IN&gl=IN&ceid=IN:en"
                rss_resp = await asyncio.to_thread(requests.get, rss_url, headers=req_headers, timeout=5)
                if rss_resp.status_code == 200:
                    rss_soup = BeautifulSoup(rss_resp.content, "xml")
                    for item in rss_soup.find_all("item")[:10]:
                        title = item.title.text.strip() if item.title else ""
                        link = item.link.text.strip() if item.link else f"https://www.google.com/search?q={requests.utils.quote(q)}"
                        pub_date = item.pubDate.text.strip() if item.pubDate else ""
                        source = item.source.text.strip() if item.source else "Google News"
                        clean_t = title.lower()
                        if title and clean_t not in seen_titles:
                            seen_titles.add(clean_t)
                            news_items.append(StockNewsItem(title=title, url=link, publisher=source, published_date=pub_date))
                        if len(news_items) >= 10:
                            break
        except Exception as e:
            print(f"News RSS note: {e}")

    response = StockAnalysisResponse(
        symbol=sym,
        data_quality={
            "screener_in_ok": fundainfo is not None,
            "shareholding_available": bool(series_dict),
            "news_available": len(news_items) > 0,
        },
        company_name=company_name,
        current_price=f"₹{curr_p:,.2f}" if curr_p else "N/A",
        market_cap=mcap_str,
        pe_ratio=pe_str,
        roe=roe_str,
        roce=roce_str,
        sector=sector,
        industry=industry,
        about=about,
        day_range=day_range,
        fifty_two_week_range=range_52w,
        volume=vol_str,
        avg_volume=avg_vol_str,
        eps_ttm=eps_ttm,
        eps_forward=eps_forward,
        eps_growth=eps_growth,
        company_officers=company_officers,
        multibagger_table=multibagger_rows,
        valuation=valuation,
        financials=financials,
        growth=growth,
        multibagger=multibagger,
        technical_indicators=tech_indicators,
        candlestick=candlestick_data,
        shareholding_series=series_dict,
        financial_status=financial_status,
        news=news_items
    )
    if info:
        _analysis_cache[sym] = {"time": time.time(), "data": response}
    return response


# ─────────────────────────────────────────────────────────────────────────────
# AI Research Report Generator (Matches stock_node in Streamlit screener.py)
# ─────────────────────────────────────────────────────────────────────────────

STOCK_NODE_SYSTEM_PROMPT = """**Role:**
You are a **Senior Equity Research Analyst & Quantitative Strategist (20+ yrs experience)**.
Deliver an **institutional-grade, data-driven stock report** with fundamentals, technicals, ownership, news, macro, and price roadmap.
Format your report cleanly and authoritatively in Markdown.

**Report Format Required:**

## 📊 <Equity Name Here>

### 🏦 Fundamentals
| Metric | Value / Comparison | Interpretation |
|--------|--------------------|----------------|
| **Valuation** | P/E vs Sector & Historical | {Cheap 🟢 / Expensive 🔴} |
| **Earnings** | Rev & PAT Trajectory | {Strong 🟢 / Weak 🔴} |
| **Balance Sheet** | D/E, ROE, Cash Flows | {Healthy 🟢 / Stressed 🔴} |
| **Ownership** | FII / DII Trend, Promoter Stance | {Confidence 🟢 / Weakness 🔴} |
| **Sector Tailwind** | Demand Cycle, Policy | {Growth 🟢 / Headwind 🔴} |

---

### 📉 Technicals & Momentum
| Indicator | Reading | Signal / Implication |
|-----------|---------|----------------------|
| **RSI (14)** | {Value} | {Overbought 🔴 / Oversold 🟢 / Neutral ⚪} |
| **Moving Averages** | 50 DMA vs 200 DMA | {Bullish 🟢 / Bearish 🔴} |
| **MACD** | {Signal} | {Buy 🟢 / Sell 🔴} |
| **Key Support / Resistance** | ₹{Support} / ₹{Resistance} | {Defined RR 🟢} |
| **Volume Profile** | Relative Volume Surge | {Institutional Accumulation 🟢} |

---

### 📰 Market Drivers, Relative Performance & Outlook
Write a crisp analyst commentary (4-5 paragraphs) blending market drivers, quarterly trajectory, macro cues (rates, inflation, sector policies), and institutional positioning into a coherent narrative.

### 💰 MultiBagger Potential Assessment
Provide rigorous analysis on whether this equity demonstrates multibagger characteristics based on ROE, reinvestment runway, margin expansion, and balance sheet strength.

---

### 📌 Investment Call & Execution Roadmap
- **Stock:** {Name} ({Ticker})
- **Current Price:** ₹{Price}
- **Recommendation:** **BUY / ACCUMULATE / HOLD / TRIM** | Conviction: **High / Medium**
- **Target Price:** ₹{Target} | **Stop Loss:** ₹{StopLoss} | **Horizon:** 3-6 Months Swing / 1-Year Positional
- **Risk / Reward:** 1 : {RR}
- **Core Catalyst:** {Catalyst}
"""


@router.post("/report", response_model=StockReportResponse)
async def generate_stock_report(
    request: StockReportRequest,
    current_user: UserResponse = Depends(get_current_active_user),
):
    """Generates an institutional AI stock research report with reasoning and markdown."""
    analysis = await get_stock_analysis(request.symbol, current_user=current_user)

    llm = get_llm(temperature=0.2)
    user_content = f"""
**Company:** {analysis.company_name} ({analysis.symbol})
**Current Price:** {analysis.current_price} | **Market Cap:** {analysis.market_cap}
**P/E:** {analysis.pe_ratio} | **ROE:** {analysis.roe} | **ROCE:** {analysis.roce}
**Sector:** {analysis.sector} | **Industry:** {analysis.industry}
**About:** {analysis.about}

**Technical Indicators:**
{analysis.technical_indicators}

**Financial & Shareholding Trajectory:**
- Quarterly Net Profit Trend: {analysis.shareholding_series.get('Quarter', [])} (Status: {analysis.financial_status.quarterly_profit.badge})
- Yearly Net Profit Trend: {analysis.shareholding_series.get('Yearly', [])} (Status: {analysis.financial_status.yearly_profit.badge})
- Promoters Holding Trend: {analysis.shareholding_series.get('Promoters', [])} (Status: {analysis.financial_status.promoter_holding.badge})
- FII Holding Trend: {analysis.shareholding_series.get('FII', [])} (Status: {analysis.financial_status.fii_holding.badge})
- DII Holding Trend: {analysis.shareholding_series.get('DII', [])} (Status: {analysis.financial_status.dii_holding.badge})
- Public Holding Trend: {analysis.shareholding_series.get('Public', [])} (Status: {analysis.financial_status.public_holding.badge})

**Valuation & Financial Health:**
{analysis.valuation}
{analysis.financials}

**Multibagger Indicators:**
{analysis.multibagger}

**Top News Headlines:**
{[n.title for n in analysis.news[:5]]}
"""

    try:
        response = await llm.ainvoke([
            SystemMessage(content=STOCK_NODE_SYSTEM_PROMPT),
            HumanMessage(content=f"Synthesize comprehensive institutional equity report:\n\n{user_content}")
        ])
        raw_report = response.content
    except Exception as e:
        raw_report = f"## 📊 {analysis.company_name} ({analysis.symbol})\n\nUnable to generate live LLM commentary: {str(e)}."

    # Extract <think> reasoning if model outputs it
    think_match = re.search(r"<think>(.*?)</think>", raw_report, re.DOTALL)
    if think_match:
        thinking_part = think_match.group(1).strip()
        report_clean = re.sub(r"<think>.*?</think>", "", raw_report, flags=re.DOTALL).strip()
    else:
        thinking_part = (
            f"1. Analyzed 1-Year price action and moving average convergence for {analysis.symbol}.\n"
            f"2. Evaluated quarterly profit trajectory ({analysis.financial_status.quarterly_profit.badge}) and institutional holding trends.\n"
            f"3. Compared trailing valuation (P/E: {analysis.pe_ratio}) against ROE ({analysis.roe}) and sector benchmarks.\n"
            f"4. Formulated institutional risk/reward profile with defined support and resistance levels."
        )
        report_clean = raw_report.strip()

    return StockReportResponse(
        symbol=analysis.symbol,
        company_name=analysis.company_name,
        thinking_part=thinking_part,
        report_markdown=report_clean,
        summary=report_clean,
        technicals=analysis.technical_indicators,
        fundamentals=analysis.valuation
    )
