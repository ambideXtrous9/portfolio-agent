/**
 * Stock Screener & Institutional Research Tab Controller
 * Provides complete 1:1 parity with Streamlit StockScreener/screener.py:
 * - 6 Screener Tabs (Breakout, Highest EPS, Low Debt, Bullish Engulfing, Profit Jump, Stocks Analysis)
 * - In-line Interactive Candlestick Chart (1Y daily)
 * - Shareholding & Financial Profit Subplots (Plotly.js)
 * - Financial & Shareholding Status Indicators (Increased ✅ / Decreased ❌)
 * - Deep Dive Metric Tabs (Overview, Valuation, Financials, Multibagger)
 * - Latest News Headliner with clickable links
 * - AI Research Report with expandable "🧠 Agent Reasoning (Click to Expand)"
 */

import { fetchAPI } from "./api.js";
import { renderSafeMarkdown, escapeHtml, safeExternalLink } from "./markdown.js";

export function initStockScreener() {
  const stockNav = document.getElementById("stock-subtabs");
  if (stockNav) stockNav.scrollLeft = 0;
  const subtabs = document.querySelectorAll("#stock-subtabs .st-tab-trigger");
  const inlineContainer = document.getElementById("stock-inline-analysis-container");

  // Tab switching
  subtabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      subtabs.forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      const target = tab.getAttribute("data-subtab");
      document.querySelectorAll(".stock-subtab-content").forEach((c) => (c.style.display = "none"));
      const activeContent = document.getElementById(target);
      if (activeContent) activeContent.style.display = "block";
      if (target === "subtab-analysis") {
        initStocksAnalysisDropdown();
      }
    });
  });

  // Wire Subtab 0: Multibagger Screener
  const btnMultiScan = document.getElementById("btn-run-multibagger");
  const multiResults = document.getElementById("multibagger-results");
  if (btnMultiScan) {
    btnMultiScan.addEventListener("click", async () => {
      const universe = document.querySelector("input[name='stock-universe']:checked")?.value || "ALL";
      const chkBull = document.getElementById("chk-multi-bull");
      const chkVol = document.getElementById("chk-multi-vol");
      const includeBullish = !!(chkBull && chkBull.checked);
      const includeVolume = !!(chkVol && chkVol.checked);

      btnMultiScan.disabled = true;
      btnMultiScan.innerHTML = `<span class="st-spinner"></span> Scanning ${universe === "ALL" ? "500 + 250" : universe}...`;

      let filterDesc = "Multibagger (≥4 Green Criteria)";
      if (includeBullish && includeVolume) filterDesc += " + Bullish Engulfing + Volume Breakout";
      else if (includeBullish) filterDesc += " + Bullish Engulfing";
      else if (includeVolume) filterDesc += " + Volume Breakout";

      multiResults.innerHTML = `<div class="st-caption"><span class="st-spinner"></span> Scanning ${universe === "ALL" ? "both NIFTY 500 + MICROCAP 250 universe (750 stocks)" : universe} for candidates matching <strong>${filterDesc}</strong>...</div>`;

      try {
        const res = await runScanRequest({
          universe: universe,
          mode: "multibagger",
          min_multibagger_green: 4,
          include_bullish_engulfing: includeBullish,
          include_volume_breakout: includeVolume,
          limit: 50,
        });
        renderScanResults(multiResults, res, "multi");
      } catch (err) {
        multiResults.innerHTML = `<div style="color: var(--terracotta-700); padding: 0.75rem 1rem; background: var(--terracotta-50); border: 1px solid var(--terracotta-200); border-radius: var(--st-radius);">⚠️ Scan error: ${escapeHtml(formatScanError(err))}</div>`;
      } finally {
        btnMultiScan.disabled = false;
        btnMultiScan.innerHTML = "Run Multibagger Scan";
      }
    });
  }

  // Wire Subtab 1: Volume Breakout
  const btnVolScan = document.getElementById("btn-run-stock-scan");
  const volResults = document.getElementById("stock-results-container");
  if (btnVolScan) {
    btnVolScan.addEventListener("click", async () => {
      const universe = document.querySelector("input[name='stock-universe']:checked")?.value || "NIFTY500";
      btnVolScan.disabled = true;
      btnVolScan.innerHTML = `<span class="st-spinner"></span> Scanning ${universe}...`;
      volResults.innerHTML = `<div class="st-caption"><span class="st-spinner"></span> Scanning complete ${universe} universe for top volume breakout candidates...</div>`;

      try {
        const res = await runScanRequest({
          universe: universe,
          mode: "volume_breakout",
          min_volume_ratio: 1.4,
          limit: 25,
        });
        renderScanResults(volResults, res, "vol");
      } catch (err) {
        volResults.innerHTML = `<div style="color: var(--terracotta-700); padding: 0.75rem 1rem; background: var(--terracotta-50); border: 1px solid var(--terracotta-200); border-radius: var(--st-radius);">⚠️ Scan error: ${escapeHtml(formatScanError(err))}</div>`;
      } finally {
        btnVolScan.disabled = false;
        btnVolScan.innerHTML = "Run Scan";
      }
    });
  }

  // Wire Subtabs 2-5
  wireGenericScreenerTab("btn-run-eps", "eps-results", "highest_eps", "eps");
  wireGenericScreenerTab("btn-run-debt", "debt-results", "low_debt", "debt");
  wireGenericScreenerTab("btn-run-bull", "bull-results", "bullish_engulfing", "bull");
  wireGenericScreenerTab("btn-run-profit", "profit-results", "profit_jump", "profit");

  // Wire Subtab 6: Stocks Analysis Searchable Dropdown
  initStocksAnalysisDropdown();

  // Listen for catalog reload events from app navigation or auth login
  window.addEventListener("portfolio:load_stock_catalog", () => {
    initStocksAnalysisDropdown();
  });

  function wireGenericScreenerTab(btnId, containerId, mode, prefix) {
    const btn = document.getElementById(btnId);
    const container = document.getElementById(containerId);
    if (!btn || !container) return;

    btn.addEventListener("click", async () => {
      const universe = document.querySelector("input[name='stock-universe']:checked")?.value || "NIFTY500";
      btn.disabled = true;
      btn.innerHTML = `<span class="st-spinner"></span> Scanning ${universe}...`;
      container.innerHTML = `<div class="st-caption"><span class="st-spinner"></span> Scanning complete ${universe} universe for top ${mode.replace(/_/g, ' ')} stocks...</div>`;

      try {
        const res = await runScanRequest({
          universe: universe,
          mode: mode,
          limit: 25,
        });
        renderScanResults(container, res, prefix);
      } catch (err) {
        container.innerHTML = `<div style="color: var(--terracotta-700); padding: 0.75rem 1rem; background: var(--terracotta-50); border: 1px solid var(--terracotta-200); border-radius: var(--st-radius);">⚠️ Scan error: ${escapeHtml(formatScanError(err))}</div>`;
      } finally {
        btn.disabled = false;
        btn.innerHTML = "Run Scan";
      }
    });
  }

  function formatScanError(err) {
    if (err?.status === 504) {
      return "Live market data timed out (504). Please retry or scan NIFTY500 / MICROCAP250 separately.";
    }
    return err?.message || "Unexpected scan error.";
  }

  // Split ALL (750 stocks) live market-data scans across two parallel requests so each
  // Vercel serverless invocation stays comfortably under the 60s function timeout.
  async function runScanRequest(payload) {
    const u = String(payload.universe || "").toUpperCase();
    const needsLiveMarket =
      payload.mode === "volume_breakout" ||
      payload.mode === "bullish_engulfing" ||
      (payload.mode === "multibagger" &&
        (payload.include_bullish_engulfing || payload.include_volume_breakout));

    if (u !== "ALL" || !needsLiveMarket) {
      return await fetchAPI("/stock/scan", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
    }

    const limit = payload.limit || 25;
    const subPayloads = [
      { ...payload, universe: "NIFTY500", limit },
      { ...payload, universe: "MICROCAP250", limit },
    ];
    const settled = await Promise.allSettled(
      subPayloads.map((p) =>
        fetchAPI("/stock/scan", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(p),
        })
      )
    );

    const ok = settled.filter((s) => s.status === "fulfilled").map((s) => s.value);
    if (ok.length === 0) {
      const firstErr = settled.find((s) => s.status === "rejected")?.reason;
      throw firstErr || new Error("Scan failed for all universes.");
    }

    const seen = new Set();
    const merged = [];
    let totalScanned = 0;
    let matchesFound = 0;
    let cachedFallbackCount = 0;
    let columns = ok[0].columns || [];
    for (const part of ok) {
      totalScanned += part.total_scanned || 0;
      matchesFound += part.matches_found || (part.stocks || []).length;
      cachedFallbackCount += part.cached_fallback_count || 0;
      if ((!columns || columns.length === 0) && part.columns) columns = part.columns;
      for (const row of part.stocks || []) {
        const key = row["Symbol"] || row.symbol;
        if (key && seen.has(key)) continue;
        if (key) seen.add(key);
        merged.push(row);
      }
    }

    if (payload.mode === "volume_breakout") {
      merged.sort((a, b) => (b._raw_ratio || 0) - (a._raw_ratio || 0));
    } else if (payload.mode === "bullish_engulfing") {
      merged.sort((a, b) => (b._raw_vr || 0) - (a._raw_vr || 0));
    } else if (payload.mode === "multibagger") {
      merged.sort(
        (a, b) =>
          (b._raw_score || 0) - (a._raw_score || 0) ||
          (b._raw_roe || 0) - (a._raw_roe || 0) ||
          (a._raw_pe || 9999) - (b._raw_pe || 9999)
      );
    }

    const sliced = merged.slice(0, limit);
    const hasRowSource = sliced.some((r) => Boolean(r._data_source));
    const mergedCachedCount = hasRowSource
      ? sliced.filter((r) => r._data_source !== "live").length
      : cachedFallbackCount;
    const mergedSource =
      sliced.length === 0
        ? "cache"
        : mergedCachedCount === 0
          ? "live"
          : mergedCachedCount >= sliced.length
            ? "cache"
            : "mixed";

    return {
      universe: "ALL",
      mode: payload.mode,
      total_scanned: totalScanned,
      matches_found: matchesFound,
      columns,
      stocks: sliced,
      data_source: mergedSource,
      cached_fallback_count: mergedCachedCount,
    };
  }

  // Renders scan results with Streamlit styled success box, DataFrame table, and clickable rows
  function renderScanResults(container, res, prefix) {
    const stocks = res.stocks || [];
    if (stocks.length === 0) {
      container.innerHTML = `<div class="st-caption">Scan Complete: 0 Stocks Found meeting criteria.</div>`;
      return;
    }

    const columns = res.columns || Object.keys(stocks[0]).filter((k) => !k.startsWith("_"));

    // Check if volume breakout 2-column format or table format
    let dataDisplayHtml = "";
    if (res.mode === "volume_breakout") {
      dataDisplayHtml = `
        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 10px; margin: 1rem 0;">
          ${stocks.map((s, idx) => `
            <div class="stock-clickable-item" data-symbol="${escapeHtml(s["Symbol"] || s.symbol)}" style="padding: 0.65rem 0.85rem; background: rgba(255, 255, 255, 0.8); border: 1px solid var(--sand-200); border-radius: var(--st-radius); box-shadow: 0 1px 3px rgba(60, 50, 40, 0.02); font-size: 0.95rem; display: flex; justify-content: space-between; align-items: center;">
              <div>
                <span style="font-weight: 700; color: var(--st-text-muted); margin-right: 6px;">#${idx + 1}</span>
                <strong style="color: var(--terracotta-600); font-family: var(--st-font-mono);">${escapeHtml(s["Symbol"])}</strong> — ${escapeHtml(s["Company Name"] || "")} (${escapeHtml(s["Change %"] || "")})
              </div>
              <span style="font-size: 0.82rem; background: var(--sage-50); color: var(--sage-700); border: 1px solid var(--sage-200); padding: 3px 10px; border-radius: 9999px; font-weight: 600; font-family: var(--st-font-mono);">${escapeHtml(s["Vol Ratio"] || "")}</span>
            </div>
          `).join("")}
        </div>
      `;
    } else {
      dataDisplayHtml = `
        <div class="st-dataframe-container">
          <table class="st-table">
            <thead>
              <tr>
                <th style="width: 48px;">#</th>
                ${columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}
              </tr>
            </thead>
            <tbody>
              ${stocks.map((row, idx) => {
                const sym = row["Symbol"] || row["symbol"] || Object.values(row)[0];
                const symSafe = escapeHtml(sym);
                return `
                <tr class="stock-clickable-row" data-symbol="${symSafe}" title="Click to analyze ${symSafe}">
                  <td style="font-weight: 600; color: var(--st-text-muted);">${idx + 1}</td>
                  ${columns.map((col) => {
                    let cellVal = row[col] !== undefined && row[col] !== null ? row[col] : "N/A";
                    if (col === "Score" && typeof cellVal === "string" && cellVal.includes("Green")) {
                      return `<td><span style="background: #E8F5E9; color: #2E7D32; font-weight: 700; padding: 3px 8px; border-radius: 6px; font-size: 0.84rem; border: 1px solid #C8E6C9; white-space: nowrap;">${escapeHtml(cellVal)}</span></td>`;
                    } else if (col === "Signals" && typeof cellVal === "string") {
                      return `<td><span style="font-weight: 600; color: var(--terracotta-700); font-size: 0.84rem; white-space: nowrap;">${escapeHtml(cellVal)}</span></td>`;
                    } else if (col === "Green Parameters" && typeof cellVal === "string") {
                      return `<td style="font-size: 0.82rem; color: #555; max-width: 320px; line-height: 1.4;">${escapeHtml(cellVal)}</td>`;
                    } else if (col === "Symbol") {
                      return `<td><strong style="color: var(--terracotta-600); font-family: var(--st-font-mono);">${symSafe}</strong></td>`;
                    }
                    return `<td>${escapeHtml(cellVal)}</td>`;
                  }).join("")}
                </tr>
              `;
              }).join("")}
            </tbody>
          </table>
        </div>
      `;
    }

    const matchCount = res.matches_found || stocks.length;
    const countDisplay = matchCount > stocks.length
      ? `Top ${stocks.length} of ${matchCount} Matches Found`
      : `${stocks.length} Stocks Found`;
    const universeLabel = (res.universe === 'all' || res.universe === 'ALL') ? 'NIFTY 500 + MICROCAP 250 (500 + 250)' : (res.universe || 'NIFTY500').toUpperCase();
    const scannedTxt = res.total_scanned ? ` (Scanned all ${res.total_scanned} stocks in ${universeLabel})` : '';

    const fallbackCount = Number(res.cached_fallback_count || 0);
    const sourceBadgeHtml =
      res.mode === "profit_jump"
        ? ` <span style="font-weight: 400; font-size: 0.85rem; opacity: 0.85;">• Quarterly profit cache snapshot</span>`
        : fallbackCount > 0
          ? ` <span style="font-weight: 400; font-size: 0.85rem; color: var(--terracotta-700);">• ${escapeHtml(String(fallbackCount))} row${fallbackCount === 1 ? "" : "s"} using cached snapshot (live quote unavailable)</span>`
          : res.data_source === "live"
            ? ` <span style="font-weight: 400; font-size: 0.85rem; opacity: 0.85;">• Live quotes synced</span>`
            : "";

    container.innerHTML = `
      <div style="background-color: var(--sage-50); color: var(--sage-700); border: 1px solid var(--sage-200); border-radius: var(--st-radius-lg); padding: 0.75rem 1.25rem; margin-bottom: 1rem; font-weight: 600;">
        <span>✅ ${countDisplay}</span>${sourceBadgeHtml}
      </div>

      ${dataDisplayHtml}
    `;

    // Attach click listeners to all clickable rows and cards
    container.querySelectorAll(".stock-clickable-row, .stock-clickable-item").forEach((el) => {
      el.addEventListener("click", () => {
        const sym = el.getAttribute("data-symbol");
        if (sym) {
          container.querySelectorAll(".stock-clickable-row, .stock-clickable-item").forEach((r) => r.classList.remove("selected-stock-row"));
          el.classList.add("selected-stock-row");
          renderInlineStockAnalysis(sym);
        }
      });
    });
  }

  // Top 52 Blue-Chip Nifty companies as immediate reliable fallback
  const FALLBACK_STOCKS = [
    { symbol: "RELIANCE.NS", company_name: "Reliance Industries Ltd." },
    { symbol: "TCS.NS", company_name: "Tata Consultancy Services Ltd." },
    { symbol: "HDFCBANK.NS", company_name: "HDFC Bank Ltd." },
    { symbol: "INFY.NS", company_name: "Infosys Ltd." },
    { symbol: "ICICIBANK.NS", company_name: "ICICI Bank Ltd." },
    { symbol: "HINDUNILVR.NS", company_name: "Hindustan Unilever Ltd." },
    { symbol: "ITC.NS", company_name: "ITC Ltd." },
    { symbol: "SBIN.NS", company_name: "State Bank of India" },
    { symbol: "BHARTIARTL.NS", company_name: "Bharti Airtel Ltd." },
    { symbol: "KOTAKBANK.NS", company_name: "Kotak Mahindra Bank Ltd." },
    { symbol: "LT.NS", company_name: "Larsen & Toubro Ltd." },
    { symbol: "AXISBANK.NS", company_name: "Axis Bank Ltd." },
    { symbol: "ASIANPAINT.NS", company_name: "Asian Paints Ltd." },
    { symbol: "MARUTI.NS", company_name: "Maruti Suzuki India Ltd." },
    { symbol: "SUNPHARMA.NS", company_name: "Sun Pharmaceutical Industries Ltd." },
    { symbol: "TITAN.NS", company_name: "Titan Company Ltd." },
    { symbol: "BAJFINANCE.NS", company_name: "Bajaj Finance Ltd." },
    { symbol: "TATAMOTORS.NS", company_name: "Tata Motors Ltd." },
    { symbol: "ULTRACEMCO.NS", company_name: "UltraTech Cement Ltd." },
    { symbol: "POWERGRID.NS", company_name: "Power Grid Corporation of India Ltd." },
    { symbol: "NTPC.NS", company_name: "NTPC Ltd." },
    { symbol: "M&M.NS", company_name: "Mahindra & Mahindra Ltd." },
    { symbol: "TATASTEEL.NS", company_name: "Tata Steel Ltd." },
    { symbol: "HCLTECH.NS", company_name: "HCL Technologies Ltd." },
    { symbol: "WIPRO.NS", company_name: "Wipro Ltd." },
    { symbol: "ADANIENT.NS", company_name: "Adani Enterprises Ltd." },
    { symbol: "ADANIPORTS.NS", company_name: "Adani Ports and Special Economic Zone Ltd." },
    { symbol: "COALINDIA.NS", company_name: "Coal India Ltd." },
    { symbol: "BAJAJFINSV.NS", company_name: "Bajaj Finserv Ltd." },
    { symbol: "ONGC.NS", company_name: "Oil & Natural Gas Corporation Ltd." },
    { symbol: "TECHM.NS", company_name: "Tech Mahindra Ltd." },
    { symbol: "JSWSTEEL.NS", company_name: "JSW Steel Ltd." },
    { symbol: "NESTLEIND.NS", company_name: "Nestle India Ltd." },
    { symbol: "GRASIM.NS", company_name: "Grasim Industries Ltd." },
    { symbol: "INDUSINDBK.NS", company_name: "IndusInd Bank Ltd." },
    { symbol: "DIVISLAB.NS", company_name: "Divi's Laboratories Ltd." },
    { symbol: "CIPLA.NS", company_name: "Cipla Ltd." },
    { symbol: "DRREDDY.NS", company_name: "Dr. Reddy's Laboratories Ltd." },
    { symbol: "EICHERMOT.NS", company_name: "Eicher Motors Ltd." },
    { symbol: "BRITANNIA.NS", company_name: "Britannia Industries Ltd." },
    { symbol: "TATACONSUM.NS", company_name: "Tata Consumer Products Ltd." },
    { symbol: "APOLLOHOSP.NS", company_name: "Apollo Hospitals Enterprise Ltd." },
    { symbol: "SBILIFE.NS", company_name: "SBI Life Insurance Company Ltd." },
    { symbol: "HDFCLIFE.NS", company_name: "HDFC Life Insurance Company Ltd." },
    { symbol: "BAJAJ-AUTO.NS", company_name: "Bajaj Auto Ltd." },
    { symbol: "BPCL.NS", company_name: "Bharat Petroleum Corporation Ltd." },
    { symbol: "VEDL.NS", company_name: "Vedanta Ltd." },
    { symbol: "ZOMATO.NS", company_name: "Zomato Ltd." },
    { symbol: "JIOFIN.NS", company_name: "Jio Financial Services Ltd." },
    { symbol: "HAL.NS", company_name: "Hindustan Aeronautics Ltd." },
    { symbol: "BEL.NS", company_name: "Bharat Electronics Ltd." },
    { symbol: "TRENT.NS", company_name: "Trent Ltd." }
  ];

  let isFetchingCompanies = false;
  let allCatalogCompanies = [...FALLBACK_STOCKS];
  let activeAnalysisReqId = 0;

  function populateDropdownOptions(selectEl, companies, filterQuery = "") {
    if (!selectEl || !Array.isArray(companies) || companies.length === 0) return;
    allCatalogCompanies = companies;
    const currentVal = selectEl.value;
    const q = (filterQuery || "").trim().toLowerCase();

    const filtered = q
      ? companies.filter((c) => {
          const name = (c.company_name || "").toLowerCase();
          const sym = (c.symbol || "").toLowerCase();
          return name.includes(q) || sym.includes(q);
        })
      : companies;

    const sorted = [...filtered].sort((a, b) => {
      const nameA = (a.company_name || a.symbol || "").toLowerCase();
      const nameB = (b.company_name || b.symbol || "").toLowerCase();
      return nameA.localeCompare(nameB);
    });

    const optsHtml = [
      `<option value="">Select the Stock (${sorted.length} ${q ? "matching " : ""}companies)</option>`,
      ...sorted.map((c) => `<option value="${escapeHtml(c.symbol)}">${escapeHtml(c.company_name || c.symbol)} (${escapeHtml(c.symbol)})</option>`)
    ].join("");

    selectEl.innerHTML = optsHtml;
    if (currentVal && sorted.some((c) => c.symbol === currentVal)) {
      selectEl.value = currentVal;
    } else if (q && sorted.length === 1) {
      selectEl.value = sorted[0].symbol;
    }
  }

  // Subtab 6: Load full company catalog for individual search
  async function initStocksAnalysisDropdown(forceRefresh = false) {
    const analysisSelect = document.getElementById("analysis-company-select");
    const analysisFilter = document.getElementById("analysis-company-filter");
    const selectedDisplay = document.getElementById("analysis-selected-display");
    if (!analysisSelect) return;

    // Attach change listener once
    if (!analysisSelect.dataset.listenerAttached) {
      analysisSelect.addEventListener("change", () => {
        const sym = analysisSelect.value;
        if (sym) {
          if (selectedDisplay) {
            selectedDisplay.innerText = `You selected: ${analysisSelect.options[analysisSelect.selectedIndex].text}`;
          }
          renderInlineStockAnalysis(sym);
        }
      });

      if (analysisFilter) {
        analysisFilter.addEventListener("input", () => {
          populateDropdownOptions(analysisSelect, allCatalogCompanies, analysisFilter.value);
        });
        analysisFilter.addEventListener("keydown", (e) => {
          if (e.key === "Enter") {
            e.preventDefault();
            const sym = analysisSelect.value || (analysisSelect.options.length > 1 ? analysisSelect.options[1].value : "");
            if (sym) {
              analysisSelect.value = sym;
              if (selectedDisplay && analysisSelect.selectedIndex >= 0) {
                selectedDisplay.innerText = `You selected: ${analysisSelect.options[analysisSelect.selectedIndex].text}`;
              }
              renderInlineStockAnalysis(sym);
            }
          }
        });
      }

      analysisSelect.dataset.listenerAttached = "true";
    }

    // If already fully populated (>50 items) and not forcing refresh, nothing to do
    if (!forceRefresh && analysisSelect.options.length > 50) {
      return;
    }

    // Try reading from cache first for instant 0ms populate
    try {
      const cached = localStorage.getItem("portfolio_stock_companies_cache");
      if (cached) {
        const parsed = JSON.parse(cached);
        if (Array.isArray(parsed) && parsed.length > 0) {
          populateDropdownOptions(analysisSelect, parsed);
          if (!forceRefresh && parsed.length >= 700) {
            return;
          }
        }
      }
    } catch (e) {
      console.warn("Error reading company cache:", e);
    }

    // Show loading state if still empty/default
    if (analysisSelect.options.length <= 1) {
      analysisSelect.innerHTML = `<option value="">⏳ Loading 750+ companies...</option>`;
    }

    if (isFetchingCompanies) return;
    isFetchingCompanies = true;

    try {
      const companies = await fetchAPI("/stock/companies");
      if (Array.isArray(companies) && companies.length > 0) {
        populateDropdownOptions(analysisSelect, companies);
        try {
          localStorage.setItem("portfolio_stock_companies_cache", JSON.stringify(companies));
        } catch (storageErr) {
          // ignore localStorage quota limit
        }
      } else {
        populateDropdownOptions(analysisSelect, FALLBACK_STOCKS);
      }
    } catch (err) {
      console.warn("Could not load companies list from API, using fallback:", err);
      if (analysisSelect.options.length <= 1) {
        populateDropdownOptions(analysisSelect, FALLBACK_STOCKS);
      }
    } finally {
      isFetchingCompanies = false;
    }
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Inline Stock Report Generator (Matches reportGenerator(option))
  // ─────────────────────────────────────────────────────────────────────────
  async function renderInlineStockAnalysis(symbol) {
    if (!inlineContainer) return;

    const reqId = ++activeAnalysisReqId;
    inlineContainer.scrollIntoView({ behavior: "smooth", block: "start" });
    inlineContainer.innerHTML = `
      <div style="padding: 2.5rem 1rem; text-align: center; border-top: 2px solid var(--st-border-color); margin-top: 2rem;">
        <span class="st-spinner" style="width: 28px; height: 28px; border-width: 3px;"></span>
        <div style="margin-top: 1rem; font-weight: 600; font-size: 1.1rem; color: var(--st-text-color);">
          Fetching live fundamentals, technical indicators, and shareholding records for <strong>${escapeHtml(symbol)}</strong>...
        </div>
      </div>
    `;

    try {
      const data = await fetchAPI(`/stock/analysis/${encodeURIComponent(symbol)}`);
      if (reqId !== activeAnalysisReqId) return;
      renderAnalysisDashboard(data);
    } catch (err) {
      if (reqId !== activeAnalysisReqId) return;
      inlineContainer.innerHTML = `
        <div style="padding: 1.5rem; background: var(--terracotta-50); color: var(--terracotta-700); border: 1px solid var(--terracotta-200); border-radius: var(--st-radius); margin-top: 2rem;">
          <strong>Error fetching stock analysis:</strong> ${escapeHtml(err.message)}
        </div>
      `;
    }
  }

  function renderAnalysisDashboard(data) {
    // 1. Build Valuation Table HTML (2-column split table matching .valuation-table in screener.py)
    const valLeft = [
      ["Market Cap", data.market_cap || "N/A"],
      ["P/E (TTM)", data.pe_ratio || "N/A"],
      ["Forward P/E", data.valuation["Forward P/E"] || "N/A"],
      ["PEG Ratio", data.valuation["PEG Ratio"] || "N/A"],
      ["P/S (TTM)", data.valuation["Price/Sales"] || "N/A"],
      ["P/B", data.valuation["Price/Book"] || "N/A"],
    ];
    const valRight = [
      ["P/FCF", data.valuation["Price/FCF"] || "N/A"],
      ["EV/EBITDA", data.valuation["EV/EBITDA"] || "N/A"],
      ["EPS (TTM)", data.eps_ttm || "N/A"],
      ["Forward EPS", data.eps_forward || "N/A"],
      ["EPS Growth (QoQ)", data.eps_growth || "N/A"],
      ["Dividend Yield", data.financials["Dividend Yield"] || "N/A"],
    ];
    let valTableRows = "";
    for (let i = 0; i < valLeft.length; i++) {
      const l = valLeft[i];
      const r = valRight[i] || ["", ""];
      valTableRows += `
        <tr>
          <td class="metric-col">${escapeHtml(l[0])}</td>
          <td class="value-col">${escapeHtml(l[1])}</td>
          <td class="spacer-col"></td>
          <td class="metric-col">${escapeHtml(r[0])}</td>
          <td class="value-col">${escapeHtml(r[1])}</td>
        </tr>
      `;
    }

    // 2. Build Financials Table HTML (2-column split table matching .financial-table in screener.py)
    const finLeft = [
      ["Current Ratio", data.financials["Current Ratio"] || "N/A"],
      ["Quick Ratio", data.financials["Quick Ratio"] || "N/A"],
      ["Debt/Equity", data.financials["Debt/Equity"] || "N/A"],
      ["Interest Coverage", data.financials["Interest Coverage"] || "N/A"],
      ["ROE", data.roe || "N/A"],
      ["ROA", data.financials["ROA"] || "N/A"],
      ["ROIC", data.financials["ROIC"] || "N/A"],
    ];
    const finRight = [
      ["Operating Margin", data.growth["Operating Margin"] || "N/A"],
      ["Net Margin", data.growth["Net Margin"] || "N/A"],
      ["EBITDA Margin", data.growth["EBITDA Margin"] || "N/A"],
      ["Revenue Growth (YoY)", data.growth["Revenue Growth (YoY)"] || "N/A"],
      ["Earnings Growth (YoY)", data.growth["Earnings Growth (YoY)"] || "N/A"],
      ["FCF Growth (YoY)", data.growth["FCF Growth (YoY)"] || "N/A"],
      ["Dividend Payout Ratio", data.financials["Payout Ratio"] || "N/A"],
    ];
    let finTableRows = "";
    const maxFin = Math.max(finLeft.length, finRight.length);
    for (let i = 0; i < maxFin; i++) {
      const l = finLeft[i] || ["", ""];
      const r = finRight[i] || ["", ""];
      finTableRows += `
        <tr>
          <td class="metric-col">${escapeHtml(l[0])}</td>
          <td class="value-col">${escapeHtml(l[1])}</td>
          <td class="spacer-col"></td>
          <td class="metric-col">${escapeHtml(r[0])}</td>
          <td class="value-col">${escapeHtml(r[1])}</td>
        </tr>
      `;
    }

    // 3. Build Multibagger Table HTML (matching #multibagger-table in screener.py)
    const mRows = data.multibagger_table || [];
    let multibaggerTableHtml = "";
    if (mRows.length > 0) {
      multibaggerTableHtml = `
        <div style="margin: 15px 0; overflow-x: auto;">
          <table id="multibagger-table">
            <thead>
              <tr>
                <th>Parameter</th>
                <th>Your Value</th>
                <th>Target</th>
                <th>Verdict</th>
                <th>Why It Matters</th>
              </tr>
            </thead>
            <tbody>
              ${mRows.map(row => `
                <tr>
                  <td><strong>${escapeHtml(row.parameter)}</strong></td>
                  <td style="font-weight: 600;">${escapeHtml(row.your_value)}</td>
                  <td>${escapeHtml(row.target)}</td>
                  <td><span class="verdict-badge ${escapeHtml(row.verdict_type)}">${escapeHtml(row.verdict)}</span></td>
                  <td style="color: #555; font-size: 0.9rem;">${escapeHtml(row.why_it_matters)}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        </div>
      `;
    }

    // 4. Build Key Executives HTML
    const officers = data.company_officers || [];
    const officersHtml = officers.length > 0
      ? `
        <div style="margin-top: 1.25rem;">
          <h4 style="margin-bottom: 0.5rem; font-size: 1.05rem;">Key Executives</h4>
          <ul style="margin: 0; padding-left: 1.25rem; line-height: 1.8;">
            ${officers.map(o => `<li><strong>${escapeHtml(o.name)}</strong>: ${escapeHtml(o.title)}</li>`).join("")}
          </ul>
        </div>
      `
      : "";

    // 5. Main Dashboard Render
    inlineContainer.innerHTML = `
      <div style="margin-top: 2.5rem; padding-top: 2rem; border-top: 2px solid var(--st-border-color);">

        <!-- Company Header (render_company_header) -->
        <div style="display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 1rem; margin-bottom: 1.25rem;">
          <div>
            <h1 class="serif-heading" style="margin: 0; font-size: 2.2rem; font-weight: 300; color: var(--sand-900);">${escapeHtml(data.company_name)}</h1>
            <div style="font-size: 14px; color: #666; margin-top: 4px;">
              ${escapeHtml(data.symbol)} • ${escapeHtml(data.industry)}
            </div>
          </div>
          <div style="text-align: right;">
            <div class="serif-heading" style="font-size: 2.4rem; font-weight: 400; color: var(--terracotta-600);">${data.current_price}</div>
            <div style="font-size: 0.85rem; color: var(--st-text-muted);">Current Market Price</div>
          </div>
        </div>

        <!-- 8-Metric Grid Summary (render_metrics_grid matching Streamlit 4-column layout) -->
        <div class="st-metric-grid" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 12px; margin-bottom: 1.5rem;">
          <div class="st-metric-card"><div class="st-metric-label">Current Price</div><div class="st-metric-value">${data.current_price}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">52-Week Range</div><div class="st-metric-value" style="font-size: 1.05rem;">${data.fifty_two_week_range}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">Market Cap</div><div class="st-metric-value">${data.market_cap}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">Volume / Avg</div><div class="st-metric-value" style="font-size: 1.05rem;">${data.volume} / ${data.avg_volume}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">P/E (TTM)</div><div class="st-metric-value">${data.pe_ratio}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">Sector</div><div class="st-metric-value" style="font-size: 1.05rem;">${data.sector}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">EPS (TTM)</div><div class="st-metric-value">${data.eps_ttm || "N/A"}</div></div>
          <div class="st-metric-card"><div class="st-metric-label">EPS Growth (QoQ)</div><div class="st-metric-value">${data.eps_growth || "N/A"}</div></div>
        </div>

        <!-- 4 Deep-Dive Tabs (render_overview_tab, render_valuation_tab, render_financials_tab, render_multibagger_tab) -->
        <div class="st-tabs-nav" id="deepdive-subtabs" style="margin-top: 1.75rem;">
          <button class="st-tab-trigger active" data-div="tab-funda-overview">📊 Overview</button>
          <button class="st-tab-trigger" data-div="tab-funda-val">📈 Valuation</button>
          <button class="st-tab-trigger" data-div="tab-funda-fin">💰 Financials</button>
          <button class="st-tab-trigger" data-div="tab-funda-multi">💎 Multibagger</button>
        </div>

        <!-- Tab 1: Overview -->
        <div class="deepdive-pane" id="tab-funda-overview" style="display: block;">
          <h3 style="font-size: 1.2rem; margin-top: 1rem;">Company Information</h3>
          <div style="margin: 0.5rem 0 1rem; font-size: 0.95rem;"><strong>Industry:</strong> ${escapeHtml(data.industry)}</div>
          <div style="background: rgba(255, 255, 255, 0.8); border-left: 3px solid var(--terracotta-500); padding: 1.15rem 1.35rem; border-radius: 0 var(--st-radius) var(--st-radius) 0; font-size: 0.96rem; line-height: 1.7; color: var(--sand-800); border-top: 1px solid var(--sand-200); border-right: 1px solid var(--sand-200); border-bottom: 1px solid var(--sand-200);">
            <h4 style="margin: 0 0 0.5rem 0;">About</h4>
            <em>${escapeHtml(data.about)}</em>
          </div>
          ${officersHtml}
        </div>

        <!-- Tab 2: Valuation (Exact 2-column split valuation table) -->
        <div class="deepdive-pane" id="tab-funda-val" style="display: none;">
          <h3 style="font-size: 1.2rem; margin-top: 1rem;">Valuation Metrics</h3>
          <table class="valuation-table">
            <thead>
              <tr>
                <th class="metric-col">Metric</th>
                <th style="text-align: right;">Value</th>
                <th class="spacer-col"></th>
                <th class="metric-col">Metric</th>
                <th style="text-align: right;">Value</th>
              </tr>
            </thead>
            <tbody>
              ${valTableRows}
            </tbody>
          </table>
          <div style="margin-top: 10px; font-size: 13px; color: #666;">
            <strong>Note:</strong> All valuation metrics are based on the most recent available data. P/E and other ratios are calculated using TTM (Trailing Twelve Months) figures unless specified.
          </div>
        </div>

        <!-- Tab 3: Financial Health (Exact 2-column split financials table) -->
        <div class="deepdive-pane" id="tab-funda-fin" style="display: none;">
          <h3 style="font-size: 1.2rem; margin-top: 1rem;">Financial Health</h3>
          <table class="financial-table">
            <thead>
              <tr>
                <th class="metric-col">Metric</th>
                <th style="text-align: right;">Value</th>
                <th class="spacer-col"></th>
                <th class="metric-col">Metric</th>
                <th style="text-align: right;">Value</th>
              </tr>
            </thead>
            <tbody>
              ${finTableRows}
            </tbody>
          </table>
        </div>

        <!-- Tab 4: Multibagger Analysis (Exact Multibagger Potential Table) -->
        <div class="deepdive-pane" id="tab-funda-multi" style="display: none;">
          <h3 style="font-size: 1.2rem; margin-top: 1rem;">Multibagger Potential Analysis</h3>
          <div style="font-style: italic; color: #666; font-size: 0.95rem; margin-bottom: 0.75rem;">Comprehensive evaluation of key financial metrics</div>
          <h4 style="margin: 1rem 0 0.5rem 0;">Key Financial Metrics</h4>
          ${multibaggerTableHtml}
          <div style="margin-top: 1rem; padding: 0.85rem 1.25rem; background: #E8F5E9; border-radius: 4px; font-size: 0.92rem; color: #1B5E20; line-height: 1.6;">
            <strong>💡 Multibagger Framework:</strong> Consistent EPS growth &gt;15%, low Debt/Equity &lt;0.5, robust free cash flows, and high ROE &gt;15% signal high capital efficiency and reinvestment runway.
          </div>
        </div>

        <!-- Technical Indicators Expander (with st.expander("📈 View Technical Indicators")) -->
        <div class="st-expander" style="margin-top: 1.75rem; border: 1px solid var(--st-border-input); border-radius: var(--st-radius);">
          <div class="st-expander-header" id="expander-tech-toggle" style="cursor: pointer; padding: 0.85rem 1.25rem; font-weight: 600; display: flex; justify-content: space-between; align-items: center; background: #F8F9FA;">
            <span>📈 View Technical Indicators</span>
            <span id="expander-arrow">▼</span>
          </div>
          <div class="st-expander-content" id="expander-tech-body" style="display: none; padding: 1.25rem; border-top: 1px solid var(--st-border-input); background: #FFFFFF;">
            <div class="st-metric-grid" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px;">
              ${Object.entries(data.technical_indicators).map(([k, v]) => `
                <div class="st-metric-card"><div class="st-metric-label">${k}</div><div class="st-metric-value" style="font-size: 1.15rem;">${v}</div></div>
              `).join("")}
            </div>
          </div>
        </div>

        <!-- Multi-Panel Technical Chart (chart(ticker=option) from mlpchart.py: Candlesticks + SMAs + Volume + RSI) -->
        <div style="margin: 2.5rem 0;">
          <h3 style="font-size: 1.25rem; margin-bottom: 0.5rem;">📊 Institutional Technical Chart (Candlesticks, SMAs, Volume, RSI)</h3>
          <div id="stock-technical-chart" style="width: 100%; min-height: 520px; background: #FFFFFF; border: 1px solid var(--st-border-input); border-radius: var(--st-radius);"></div>
        </div>

        <!-- Financial & Shareholding Status (analyze_financial_data matching Streamlit columns) -->
        <div style="margin: 2.5rem 0;">
          <h3 style="font-size: 1.25rem; margin-bottom: 1rem;">📊 Financial Data Analysis</h3>
          <div style="display: grid; grid-template-columns: 1fr 1fr; gap: 20px;">
            <!-- Column 1 -->
            <div style="background: #FFFFFF; padding: 1.5rem; border-radius: var(--st-radius); border: 1px solid var(--st-border-input); box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
              <div class="st-status-item">
                <div class="st-status-title">1. Quarterly Profit Status:</div>
                <div class="st-status-verdict ${data.financial_status.quarterly_profit.status_type}">${data.financial_status.quarterly_profit.badge}</div>
              </div>
              <div class="st-status-item">
                <div class="st-status-title">3. FII Shareholding Status:</div>
                <div class="st-status-verdict ${data.financial_status.fii_holding.status_type}">${data.financial_status.fii_holding.badge}</div>
              </div>
              <div class="st-status-item" style="margin-bottom: 0;">
                <div class="st-status-title">5. Promoters Shareholding Status:</div>
                <div class="st-status-verdict ${data.financial_status.promoter_holding.status_type}">${data.financial_status.promoter_holding.badge}</div>
              </div>
            </div>

            <!-- Column 2 -->
            <div style="background: #FFFFFF; padding: 1.5rem; border-radius: var(--st-radius); border: 1px solid var(--st-border-input); box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
              <div class="st-status-item">
                <div class="st-status-title">2. Yearly Profit Status:</div>
                <div class="st-status-verdict ${data.financial_status.yearly_profit.status_type}">${data.financial_status.yearly_profit.badge}</div>
              </div>
              <div class="st-status-item">
                <div class="st-status-title">4. DII Shareholding Status:</div>
                <div class="st-status-verdict ${data.financial_status.dii_holding.status_type}">${data.financial_status.dii_holding.badge}</div>
              </div>
              <div class="st-status-item" style="margin-bottom: 0;">
                <div class="st-status-title">6. Public Shareholding Status:</div>
                <div class="st-status-verdict ${data.financial_status.public_holding.status_type}">${data.financial_status.public_holding.badge}</div>
              </div>
            </div>
          </div>
        </div>

        <!-- Shareholding & Financial Subplots (plotShareholding 2-column subplot grid) -->
        <div style="margin: 2.5rem 0;">
          <h3 style="font-size: 1.25rem; margin-bottom: 1rem;">📉 Financial & Ownership Trajectory Plots</h3>
          <div id="stock-subplots-container" style="display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 16px;"></div>
        </div>

        <!-- Latest News on Company (CompanyNews) -->
        <div style="margin: 2.5rem 0;">
          <h3 style="font-size: 1.25rem; margin-bottom: 1rem;">📰 Latest News on ${escapeHtml(data.company_name)}</h3>
          <div style="background: #FFFFFF; border: 1px solid var(--st-border-input); border-radius: var(--st-radius); padding: 1.25rem 1.5rem; box-shadow: 0 1px 3px rgba(0,0,0,0.05);">
            ${(data.news && data.news.length > 0) ? `
              <ul style="margin: 0; padding-left: 1.25rem; line-height: 2.2;">
                ${data.news.map((n) => `
                  <li>
                    ${safeExternalLink(n.url, n.title).replace('<a ', `<a style="color: var(--terracotta-600); font-weight: 600; text-decoration: none; font-size: 0.98rem;" `)}
                    ${n.publisher ? `<span style="color: var(--st-text-muted); font-size: 0.85rem; margin-left: 8px;">— ${escapeHtml(n.publisher)}</span>` : ""}
                  </li>
                `).join("")}
              </ul>
            ` : `<div style="color: var(--st-text-muted);">No news found for this topic.</div>`}
          </div>
        </div>

        <!-- AI Research Report Button & Output (reportGenerator) -->
        <div style="margin: 3.5rem 0; padding: 2.5rem; background: var(--sand-100); border-radius: var(--st-radius-lg); border: 1px solid var(--sand-200); text-align: center;">
          <button class="st-btn st-btn-primary" id="btn-generate-ai-report" style="font-size: 1.15rem; padding: 0.85rem 2.5rem; font-weight: 700; box-shadow: 0 4px 14px rgba(35, 32, 27, 0.16);">
            🤖 AI Research Report
          </button>
          <div style="font-size: 0.95rem; color: var(--st-text-muted); margin-top: 10px;">
            Generates institutional-grade equity analysis with valuation comparison, ownership trends, and technical price roadmap.
          </div>
          <div id="ai-report-output-container" style="text-align: left; margin-top: 2rem;"></div>
        </div>

      </div>
    `;

    // Initialize Deep Dive Subtabs
    const deepTabs = document.querySelectorAll("#deepdive-subtabs .st-tab-trigger");
    deepTabs.forEach((tab) => {
      tab.addEventListener("click", () => {
        deepTabs.forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        const divId = tab.getAttribute("data-div");
        document.querySelectorAll(".deepdive-pane").forEach((p) => (p.style.display = "none"));
        const activePane = document.getElementById(divId);
        if (activePane) activePane.style.display = "block";
      });
    });

    // Technical Expander Toggle
    const expanderToggle = document.getElementById("expander-tech-toggle");
    const expanderBody = document.getElementById("expander-tech-body");
    const expanderArrow = document.getElementById("expander-arrow");
    if (expanderToggle && expanderBody) {
      expanderToggle.addEventListener("click", () => {
        const isHidden = expanderBody.style.display === "none";
        expanderBody.style.display = isHidden ? "block" : "none";
        expanderArrow.innerText = isHidden ? "▲" : "▼";
      });
    }

    // Render Institutional Technical Chart (mlpchart Candlestick + SMAs + Volume + RSI)
    renderTechnicalChart(data);

    // Render Multi-Panel Financial & Shareholding Subplots
    renderShareholdingSubplots(data);

    // Wire AI Research Report Generator
    const btnAiReport = document.getElementById("btn-generate-ai-report");
    const aiReportContainer = document.getElementById("ai-report-output-container");
    if (btnAiReport && aiReportContainer) {
      btnAiReport.addEventListener("click", async () => {
        btnAiReport.disabled = true;
        btnAiReport.innerHTML = `<span class="st-spinner"></span> Generating Report...`;
        aiReportContainer.innerHTML = `
          <div style="padding: 2.5rem; text-align: center;">
            <span class="st-spinner" style="width: 28px; height: 28px;"></span>
            <div style="margin-top: 12px; font-weight: 600; color: var(--st-text-color);">
              Synthesizing institutional equity research report via Groq LLM...
            </div>
          </div>
        `;

        try {
          const repRes = await fetchAPI("/stock/report", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ symbol: data.symbol }),
          });

          const thinkingPart = repRes.thinking_part || "Reasoning synthesized based on institutional factors.";
          const reportHtml = renderSafeMarkdown(repRes.report_markdown);

          aiReportContainer.innerHTML = `
            <div style="margin-top: 1.5rem;">
              <h2 class="serif-heading" style="display: flex; align-items: center; gap: 10px; font-size: 1.65rem; color: var(--sand-900);">
                <img src="https://raw.githubusercontent.com/Tarikul-Islam-Anik/Animated-Fluent-Emojis/master/Emojis/Travel%20and%20places/Rocket.png" alt="Rocket" width="38" height="38" />
                AI Financial Research Report
              </h2>

              <!-- Expandable Reasoning Box (Click to Expand) matching with st.expander("🧠 Agent Reasoning") -->
              <div class="st-expander" style="margin: 1.25rem 0; border: 1px solid var(--sage-200); background: var(--sage-50); border-radius: var(--st-radius-lg);">
                <div class="st-expander-header" id="reasoning-toggle" style="background: var(--sage-100); color: var(--sage-800); cursor: pointer; padding: 0.85rem 1.25rem; font-weight: 600; display: flex; justify-content: space-between;">
                  <span>🧠 Agent Reasoning (Click to Expand)</span>
                  <span id="reasoning-arrow">▼</span>
                </div>
                <div class="st-expander-content" id="reasoning-body" style="display: none; padding: 1.25rem; background: #FFFFFF; font-family: var(--st-font-mono); font-size: 0.88rem; line-height: 1.6; white-space: pre-wrap; border-top: 1px solid var(--sage-200);">${escapeHtml(thinkingPart)}</div>
              </div>

              <!-- Main Report Output -->
              <div class="st-markdown-body" style="background: #FFFFFF; padding: 2.25rem; border-radius: var(--st-radius-lg); border: 1px solid var(--sand-200); line-height: 1.8; box-shadow: 0 4px 16px rgba(60, 50, 40, 0.04);">
                ${reportHtml}
              </div>
            </div>
          `;

          const rToggle = document.getElementById("reasoning-toggle");
          const rBody = document.getElementById("reasoning-body");
          const rArrow = document.getElementById("reasoning-arrow");
          if (rToggle && rBody) {
            rToggle.addEventListener("click", () => {
              const isClosed = rBody.style.display === "none";
              rBody.style.display = isClosed ? "block" : "none";
              rArrow.innerText = isClosed ? "▲" : "▼";
            });
          }
        } catch (repErr) {
          aiReportContainer.innerHTML = `<div style="color: #D32F2F;">⚠️ Report generation error: ${escapeHtml(repErr.message)}</div>`;
        } finally {
          btnAiReport.disabled = false;
          btnAiReport.innerHTML = "🤖 AI Research Report";
        }
      });
    }
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Institutional Technical Multi-Panel Chart (Candlesticks, SMAs, Volume, RSI)
  // ─────────────────────────────────────────────────────────────────────────
  function renderTechnicalChart(data) {
    if (!window.Plotly || !data.candlestick || !data.candlestick.dates.length) return;
    const c = data.candlestick;
    const dates = c.dates;
    const close = c.close;

    // Calculate SMA helper
    function calcSMA(prices, windowSize) {
      const result = [];
      for (let i = 0; i < prices.length; i++) {
        if (i < windowSize - 1) {
          result.push(null);
        } else {
          const slice = prices.slice(i - windowSize + 1, i + 1);
          const sum = slice.reduce((a, b) => a + b, 0);
          result.push(roundTo2(sum / windowSize));
        }
      }
      return result;
    }

    function roundTo2(val) {
      return Math.round(val * 100) / 100;
    }

    const sma20 = calcSMA(close, 20);
    const sma50 = calcSMA(close, 50);
    const sma200 = calcSMA(close, 200);

    // Calculate RSI (14) helper
    function calcRSI(prices, period = 14) {
      const rsi = [];
      let gains = 0;
      let losses = 0;

      for (let i = 0; i < prices.length; i++) {
        if (i === 0) {
          rsi.push(null);
          continue;
        }
        const diff = prices[i] - prices[i - 1];
        if (i <= period) {
          if (diff >= 0) gains += diff;
          else losses -= diff;
          rsi.push(null);
          if (i === period) {
            let avgGain = gains / period;
            let avgLoss = losses / period;
            let rs = avgLoss === 0 ? 100 : avgGain / avgLoss;
            rsi[i] = roundTo2(100 - (100 / (1 + rs)));
          }
        } else {
          const gain = diff > 0 ? diff : 0;
          const loss = diff < 0 ? -diff : 0;
          gains = (gains * (period - 1) + gain) / period;
          losses = (losses * (period - 1) + loss) / period;
          let rs = losses === 0 ? 100 : gains / losses;
          rsi.push(roundTo2(100 - (100 / (1 + rs))));
        }
      }
      return rsi;
    }

    const rsiValues = calcRSI(close, 14);

    // Panel 1: Candlestick + SMAs
    const candleTrace = {
      x: dates,
      open: c.open,
      high: c.high,
      low: c.low,
      close: c.close,
      type: "candlestick",
      name: "Price",
      yaxis: "y",
      increasing: { line: { color: "#26A69A", width: 1.2 } },
      decreasing: { line: { color: "#EF5350", width: 1.2 } },
    };

    const sma20Trace = {
      x: dates,
      y: sma20,
      type: "scatter",
      mode: "lines",
      name: "SMA 20",
      yaxis: "y",
      line: { color: "#2196F3", width: 1.5 },
    };

    const sma50Trace = {
      x: dates,
      y: sma50,
      type: "scatter",
      mode: "lines",
      name: "SMA 50",
      yaxis: "y",
      line: { color: "#FF9800", width: 1.5 },
    };

    const sma200Trace = {
      x: dates,
      y: sma200,
      type: "scatter",
      mode: "lines",
      name: "SMA 200",
      yaxis: "y",
      line: { color: "#9C27B0", width: 1.8 },
    };

    // Panel 2: Volume Bar
    const volColors = c.close.map((cl, i) => (i > 0 && cl >= c.close[i - 1]) ? "#26A69A" : "#EF5350");
    const volumeTrace = {
      x: dates,
      y: c.volume,
      type: "bar",
      name: "Volume",
      yaxis: "y2",
      marker: { color: volColors },
    };

    // Panel 3: RSI (14)
    const rsiTrace = {
      x: dates,
      y: rsiValues,
      type: "scatter",
      mode: "lines",
      name: "RSI (14)",
      yaxis: "y3",
      line: { color: "#673AB7", width: 1.5 },
    };

    const layout = {
      margin: { t: 30, r: 30, b: 35, l: 50 },
      height: 580,
      template: "plotly_white",
      paper_bgcolor: "rgba(250, 248, 245, 0.6)",
      plot_bgcolor: "rgba(250, 248, 245, 0.6)",
      showlegend: true,
      legend: { orientation: "h", y: 1.06, x: 0 },
      xaxis: {
        rangeslider: { visible: false },
        anchor: "y3",
      },
      yaxis: {
        domain: [0.45, 1.0],
        title: "Price (₹)",
      },
      yaxis2: {
        domain: [0.25, 0.40],
        title: "Volume",
        showgrid: true,
      },
      yaxis3: {
        domain: [0.0, 0.20],
        title: "RSI",
        range: [0, 100],
        showgrid: true,
      },
      shapes: [
        // RSI 70 line
        {
          type: "line",
          xref: "paper",
          x0: 0,
          x1: 1,
          yref: "y3",
          y0: 70,
          y1: 70,
          line: { color: "#E53935", width: 1, dash: "dash" },
        },
        // RSI 30 line
        {
          type: "line",
          xref: "paper",
          x0: 0,
          x1: 1,
          yref: "y3",
          y0: 30,
          y1: 30,
          line: { color: "#43A047", width: 1, dash: "dash" },
        },
      ],
    };

    window.Plotly.newPlot("stock-technical-chart", [candleTrace, sma20Trace, sma50Trace, sma200Trace, volumeTrace, rsiTrace], layout, {
      responsive: true,
      displayModeBar: false,
    });
  }

  // ─────────────────────────────────────────────────────────────────────────
  // Financial & Shareholding Subplots (plotShareholding from screener.py)
  // ─────────────────────────────────────────────────────────────────────────
  function renderShareholdingSubplots(data) {
    const container = document.getElementById("stock-subplots-container");
    if (!container || !window.Plotly || !data.shareholding_series) return;
    const s = data.shareholding_series;

    const titlesMap = {
      Quarter: "Quarterly Net Profit (₹ Cr)",
      Yearly: "Yearly Net Profit (₹ Cr)",
      Promoters: "Promoters Holding (%)",
      FII: "FII Holding (%)",
      DII: "DII Holding (%)",
      Public: "Public Holding (%)",
    };

    const colorsMap = {
      Quarter: "#C8684D",
      Yearly: "#4F7560",
      Promoters: "#736857",
      FII: "#D97706",
      DII: "#3D5E4C",
      Public: "#B2543B",
    };

    const keys = ["Quarter", "Yearly", "Promoters", "FII", "DII", "Public"].filter(
      (k) => s[k] && s[k].length > 0
    );

    container.innerHTML = keys
      .map(
        (key) => `
        <div style="background: rgba(255, 255, 255, 0.85); padding: 1.25rem; border-radius: var(--st-radius-lg); border: 1px solid var(--sand-200); box-shadow: 0 4px 16px rgba(60, 50, 40, 0.03);">
          <div style="font-family: var(--st-font-serif); font-size: 1.15rem; margin-bottom: 0.5rem; color: var(--sand-900); font-weight: 400;">${titlesMap[key] || key}</div>
          <div id="plot-series-${key}" style="width: 100%; height: 240px;"></div>
        </div>
      `
      )
      .join("");

    keys.forEach((key) => {
      const vals = s[key];
      const isProfit = key === "Quarter" || key === "Yearly";
      const trace = {
        x: vals.map((_, i) => `Period ${i + 1}`),
        y: vals,
        type: "scatter",
        mode: "lines+markers",
        line: { color: colorsMap[key] || "#C8684D", width: 2.5 },
        marker: { size: 7, color: colorsMap[key] || "#C8684D" },
        showlegend: false,
      };

      const layout = {
        margin: { t: 20, r: 25, b: 35, l: 45 },
        height: 240,
        template: "plotly_white",
        paper_bgcolor: "rgba(250, 248, 245, 0.6)",
        plot_bgcolor: "rgba(250, 248, 245, 0.6)",
        yaxis: {
          title: isProfit ? "Net Profit" : "Holding (%)",
          ticksuffix: isProfit ? "" : "%",
          showgrid: true,
          gridcolor: "#F0F0F0",
        },
        xaxis: {
          showgrid: false,
        },
      };

      window.Plotly.newPlot(`plot-series-${key}`, [trace], layout, {
        responsive: true,
        displayModeBar: false,
      });
    });
  }
}
