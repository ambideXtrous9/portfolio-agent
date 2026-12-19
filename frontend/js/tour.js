/**
 * Autonomous Tour Planner Swarm Controller
 * Supports:
 * - Inline Human-in-the-Loop Clarification Card (chips, steppers, dates, skip-defaults)
 * - Live Multi-Agent Swarm Lane Strip + Collapsible Thinking & Tool Trace
 * - Fail-Closed Honest Failure Card with partial verified sources & Retry/Adjust
 * - Editorial Sand/Terracotta/Sage Trip Dashboard (weather, stays, sourced budget,
 *   tabbed days, checkable packing list, Critic Audit Pill, refine/export chips)
 * - LangGraph Checkpointed Thread Restore (msg.role history + latest live snapshot)
 */

import {
  streamTourSwarm,
  apiGetTourThreadState,
  apiGetChatHistory,
  getAuthToken,
} from "./api.js";
import { renderSafeMarkdown, escapeHtml } from "./markdown.js";

function safeTourUrl(raw) {
  if (typeof raw !== "string") return "";
  const cleaned = raw.trim();
  if (!cleaned || cleaned.length > 1024 || /[\s\u0000-\u001f\u007f]/.test(cleaned)) return "";
  try {
    const parsed = new URL(cleaned);
    if (parsed.protocol !== "https:" || !parsed.hostname || parsed.username || parsed.password) {
      return "";
    }
    return cleaned;
  } catch (_) {
    return "";
  }
}

function makeLinkEl(label, url, className = "tour-cite-link") {
  const safe = safeTourUrl(url);
  if (!safe) return null;
  const a = document.createElement("a");
  a.href = safe;
  a.target = "_blank";
  a.rel = "noopener noreferrer";
  a.className = className;
  a.textContent = label;
  return a;
}

function detectStayPlatform(url) {
  const safe = safeTourUrl(url);
  if (!safe) return null;
  try {
    const host = new URL(safe).hostname.toLowerCase();
    if (host.includes("airbnb.")) return { label: "Airbnb", cls: "tour-platform-airbnb" };
    if (
      host.includes("booking.com") ||
      host.includes("tripadvisor.") ||
      host.includes("agoda.com") ||
      host.includes("makemytrip.com") ||
      host.includes("goibibo.com") ||
      host.includes("hotels.com")
    ) {
      return { label: "Hotel", cls: "tour-platform-hotel" };
    }
  } catch (_) {}
  return null;
}

function baseNamesMatch(a, b) {
  if (!a || !b) return false;
  const al = String(a).trim().toLowerCase();
  const bl = String(b).trim().toLowerCase();
  return al === bl || al.includes(bl) || bl.includes(al);
}

function buildLiveStaySearchLinks(plan, overrideBase = "", overrideCheckin = "", overrideCheckout = "") {
  const dest = String(overrideBase || plan?.destination || "").trim();
  if (!dest) return [];
  const ci = String(overrideCheckin || plan?.checkin || "").trim();
  const co = String(overrideCheckout || plan?.checkout || "").trim();
  const adults = Math.max(1, Number(plan?.adults) || 2);
  const children = Math.max(0, Number(plan?.children) || 0);

  const abParams = new URLSearchParams();
  if (ci) abParams.set("checkin", ci);
  if (co) abParams.set("checkout", co);
  abParams.set("adults", String(adults));
  if (children > 0) abParams.set("children", String(children));
  const airbnbUrl = `https://www.airbnb.com/s/${encodeURIComponent(dest)}/homes?${abParams.toString()}`;

  const bkParams = new URLSearchParams();
  bkParams.set("ss", dest);
  if (ci) bkParams.set("checkin", ci);
  if (co) bkParams.set("checkout", co);
  bkParams.set("group_adults", String(adults));
  if (children > 0) bkParams.set("group_children", String(children));
  const bookingUrl = `https://www.booking.com/searchresults.html?${bkParams.toString()}`;

  const dateTag = ci && co ? ` (${ci.slice(5)}→${co.slice(5)})` : "";
  const cityTag = overrideBase ? ` in ${overrideBase}` : "";
  return [
    { label: `Search Airbnb${cityTag}${dateTag} ↗`, url: airbnbUrl, cls: "tour-cite-link tour-platform-airbnb" },
    { label: `Search Booking.com${cityTag} ↗`, url: bookingUrl, cls: "tour-cite-link tour-platform-hotel" },
  ];
}

export function initTourAgent() {
  const workspace = document.getElementById("tour-workspace");
  const heroView = document.getElementById("tour-hero-view");
  const chatHistory = document.getElementById("tour-chat-history");
  const bottomBar = document.getElementById("tour-bottom-bar");

  const heroInput = document.getElementById("tour-user-input");
  const heroSendBtn = document.getElementById("tour-send-btn");
  const bottomInput = document.getElementById("tour-bottom-input");
  const bottomSendBtn = document.getElementById("tour-bottom-send-btn");

  const threadDisplay = document.getElementById("tour-thread-id-display");

  if (!chatHistory || !heroInput) return;

  let activeStream = null;
  let activeTimer = null;
  let lastSubmittedQuery = "";
  let lastSubmittedConstraints = null;
  let currentPhase = "empty";
  let historyLoadSeq = 0;

  function setButtonsDisabled(disabled) {
    if (heroSendBtn) heroSendBtn.disabled = disabled;
    if (bottomSendBtn) bottomSendBtn.disabled = disabled;
  }

  function stopActiveStream() {
    if (activeTimer) {
      clearInterval(activeTimer);
      activeTimer = null;
    }
    if (activeStream && typeof activeStream.abort === "function") {
      activeStream.abort();
      activeStream = null;
    }
    setButtonsDisabled(false);
  }

  let currentThreadId = localStorage.getItem("portfolio_tour_thread_id");
  if (!currentThreadId) {
    currentThreadId = "tour-" + Math.random().toString(36).substring(2, 9);
    localStorage.setItem("portfolio_tour_thread_id", currentThreadId);
  }

  const updateThreadUI = () => {
    if (threadDisplay) threadDisplay.textContent = `#${currentThreadId}`;
  };
  updateThreadUI();

  function setHeroState(isHero) {
    if (isHero) {
      workspace?.classList.add("state-hero");
      if (heroView) heroView.style.display = "block";
      if (chatHistory) {
        chatHistory.style.display = "none";
        chatHistory.innerHTML = "";
      }
      if (bottomBar) bottomBar.style.display = "none";
      if (heroInput) {
        heroInput.value = "";
        heroInput.focus();
      }
    } else {
      workspace?.classList.remove("state-hero");
      if (heroView) heroView.style.display = "none";
      if (chatHistory) chatHistory.style.display = "flex";
      if (bottomBar) bottomBar.style.display = "block";
      bottomInput?.focus();
    }
  }

  function notifyToast(message, type = "info") {
    window.dispatchEvent(new CustomEvent("portfolio:toast", { detail: { message, type } }));
  }

  function getPackingStorageKey() {
    return `portfolio_tour_pack_${currentThreadId}`;
  }

  function loadCheckedPackItems() {
    try {
      const raw = localStorage.getItem(getPackingStorageKey());
      return new Set(raw ? JSON.parse(raw) : []);
    } catch (_) {
      return new Set();
    }
  }

  function saveCheckedPackItems(set) {
    try {
      localStorage.setItem(getPackingStorageKey(), JSON.stringify([...set]));
    } catch (_) {}
  }

  // ── Swarm Lane Strip & Trace Helpers ───────────────────────────────────────
  const DEFAULT_LANES = [
    { agent: "triage", display_name: "Triage", primary_tool: "Constraint Check" },
    { agent: "weather", display_name: "Weather", primary_tool: "Open-Meteo" },
    { agent: "stays", display_name: "Stays", primary_tool: "Tavily / MCP" },
    { agent: "experiences", display_name: "Experiences", primary_tool: "Tavily / Wiki" },
    { agent: "transit", display_name: "Transit & Cost", primary_tool: "Tavily / Wiki" },
    { agent: "planner", display_name: "Planner", primary_tool: "Groq Synthesis" },
    { agent: "critic", display_name: "Critic", primary_tool: "Grounding Audit" },
  ];

  function createSwarmStrip() {
    const strip = document.createElement("div");
    strip.className = "tour-swarm-strip";
    DEFAULT_LANES.forEach((lane) => {
      const pill = document.createElement("div");
      pill.className = "tour-lane-pill";
      pill.dataset.agent = lane.agent;
      pill.innerHTML = `
        <div class="tour-lane-top">
          <span style="display:inline-flex;align-items:center;gap:5px;"><span class="tour-status-dot"></span>${escapeHtml(lane.display_name)}</span>
          <span class="tour-lane-ms">—</span>
        </div>
        <div class="tour-lane-meta">
          <span class="tour-lane-tool">${escapeHtml(lane.primary_tool)}</span>
          <span class="tour-lane-state">queued</span>
        </div>
      `;
      strip.appendChild(pill);
    });
    return strip;
  }

  function updateLanePill(strip, trace) {
    if (!strip || !trace || !trace.agent) return;
    const pill = strip.querySelector(`[data-agent="${CSS.escape(trace.agent)}"]`);
    if (!pill) return;
    pill.classList.remove("is-running", "is-ok", "is-fallback", "is-degraded", "is-skipped");
    if (trace.status) pill.classList.add(`is-${trace.status}`);
    const msEl = pill.querySelector(".tour-lane-ms");
    const toolEl = pill.querySelector(".tour-lane-tool");
    const stateEl = pill.querySelector(".tour-lane-state");
    if (msEl) {
      msEl.textContent = trace.latency_ms
        ? `${(trace.latency_ms / 1000).toFixed(1)}s`
        : (trace.status === "skipped" && trace.tool_used !== "Not run" ? "cached" : "—");
    }
    if (toolEl) toolEl.textContent = trace.tool_used || trace.primary_tool || "";
    if (stateEl) {
      stateEl.textContent =
        trace.status === "ok" ? "verified" :
        trace.status === "fallback" ? "fallback" :
        trace.status === "degraded" ? "failed" :
        trace.status === "skipped" ? "reused" :
        trace.status || "running";
    }
    if (trace.fallback_reason || trace.thinking_summary) {
      pill.title = [trace.fallback_reason, trace.thinking_summary].filter(Boolean).join(" — ");
    }
  }

  function createTraceDrawer(open = false) {
    const details = document.createElement("details");
    details.className = "tour-trace-drawer";
    details.open = open;
    const summary = document.createElement("summary");
    summary.innerHTML = `<span>🧠 Agent Thinking &amp; Tool Trace</span><span class="tour-trace-count">0 steps</span>`;
    const body = document.createElement("div");
    body.className = "tour-trace-body";
    details.appendChild(summary);
    details.appendChild(body);
    return { details, body, countEl: summary.querySelector(".tour-trace-count") };
  }

  function appendTraceEntry(traceUI, agentName, text) {
    if (!traceUI || !text) return;
    const row = document.createElement("div");
    row.className = "tour-trace-item";
    const strong = document.createElement("strong");
    strong.textContent = agentName || "Agent";
    const span = document.createElement("span");
    span.textContent = text;
    row.appendChild(strong);
    row.appendChild(span);
    traceUI.body.appendChild(row);
    const total = traceUI.body.children.length;
    if (traceUI.countEl) traceUI.countEl.textContent = `${total} step${total === 1 ? "" : "s"}`;
  }

  // ── Inline Clarification Card ──────────────────────────────────────────────
  function renderClarificationCard(container, req, originalQuery, initialConstraints) {
    const card = document.createElement("div");
    card.className = "tour-clarify-card";

    const title = document.createElement("h3");
    title.className = "tour-clarify-title";
    title.textContent = req.headline || "A few quick details before I search live sources";
    card.appendChild(title);

    if (req.thinking_note) {
      const note = document.createElement("div");
      note.className = "tour-clarify-think";
      note.textContent = `💭 ${req.thinking_note}`;
      card.appendChild(note);
    }

    const values = { ...(req.smart_defaults || {}), ...(initialConstraints || {}) };
    if (!Array.isArray(values.interests)) values.interests = [];

    const grid = document.createElement("div");
    grid.className = "tour-clarify-grid";

    (req.fields || []).forEach((field) => {
      const wrap = document.createElement("div");
      wrap.className = "tour-clarify-field" + (field.type === "multi_select" || field.key === "destination" || field.type === "text" ? " is-wide" : "");
      const label = document.createElement("label");
      label.className = "tour-clarify-label";
      label.textContent = field.label;
      wrap.appendChild(label);

      if (field.type === "single_select") {
        const row = document.createElement("div");
        row.className = "tour-chip-row";
        const current = values[field.key] ?? field.default;
        values[field.key] = current;
        (field.options || []).forEach((opt) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "tour-chip-btn" + (String(current) === String(opt.value) ? " is-selected" : "");
          btn.textContent = opt.label;
          btn.addEventListener("click", () => {
            values[field.key] = opt.value;
            row.querySelectorAll(".tour-chip-btn").forEach((b) => b.classList.remove("is-selected"));
            btn.classList.add("is-selected");
            if (field.key === "destination" && customInput) customInput.value = "";
          });
          row.appendChild(btn);
        });
        wrap.appendChild(row);

        var customInput = null;
        if (field.key === "destination") {
          customInput = document.createElement("input");
          customInput.type = "text";
          customInput.className = "tour-clarify-input";
          customInput.placeholder = field.placeholder || "Or type any city / country...";
          customInput.addEventListener("input", () => {
            const v = customInput.value.trim();
            values.destination = v || "";
            if (v) {
              row.querySelectorAll(".tour-chip-btn").forEach((b) => b.classList.remove("is-selected"));
            }
          });
          wrap.appendChild(customInput);
        }
      } else if (field.type === "multi_select") {
        const row = document.createElement("div");
        row.className = "tour-chip-row";
        const selected = new Set(Array.isArray(values[field.key]) ? values[field.key] : (field.default || []));
        values[field.key] = [...selected];
        (field.options || []).forEach((opt) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "tour-chip-btn" + (selected.has(opt.value) ? " is-selected" : "");
          btn.textContent = opt.label;
          btn.addEventListener("click", () => {
            if (selected.has(opt.value)) selected.delete(opt.value);
            else selected.add(opt.value);
            btn.classList.toggle("is-selected", selected.has(opt.value));
            values[field.key] = [...selected];
          });
          row.appendChild(btn);
        });
        wrap.appendChild(row);
      } else if (field.type === "date") {
        const inp = document.createElement("input");
        inp.type = "date";
        inp.className = "tour-clarify-input";
        inp.min = new Date().toISOString().slice(0, 10);
        inp.value = values[field.key] || field.default || "";
        values[field.key] = inp.value;
        inp.addEventListener("change", () => {
          values[field.key] = inp.value || null;
          if (field.key === "checkin") delete values.checkout;
        });
        wrap.appendChild(inp);
      } else if (field.type === "stepper") {
        const minV = field.min_value ?? 1;
        const maxV = field.max_value ?? 14;
        let cur = Number(values[field.key] ?? field.default ?? minV);
        if (!Number.isFinite(cur)) cur = minV;
        values[field.key] = cur;
        const box = document.createElement("div");
        box.className = "tour-stepper";
        const minus = document.createElement("button");
        minus.type = "button";
        minus.textContent = "−";
        const valEl = document.createElement("span");
        valEl.textContent = String(cur);
        const plus = document.createElement("button");
        plus.type = "button";
        plus.textContent = "+";
        minus.addEventListener("click", () => {
          cur = Math.max(minV, cur - 1);
          values[field.key] = cur;
          if (field.key === "duration_days") delete values.checkout;
          valEl.textContent = String(cur);
        });
        plus.addEventListener("click", () => {
          cur = Math.min(maxV, cur + 1);
          values[field.key] = cur;
          if (field.key === "duration_days") delete values.checkout;
          valEl.textContent = String(cur);
        });
        box.append(minus, valEl, plus);
        wrap.appendChild(box);
      } else if (field.type === "number") {
        const inp = document.createElement("input");
        inp.type = "number";
        inp.min = "1";
        inp.className = "tour-clarify-input";
        inp.placeholder = field.placeholder || "";
        if (values[field.key] != null) inp.value = String(values[field.key]);
        inp.addEventListener("input", () => {
          const n = Number(inp.value);
          values[field.key] = inp.value && Number.isFinite(n) && n > 0 ? n : null;
        });
        wrap.appendChild(inp);
      } else {
        const inp = document.createElement("input");
        inp.type = "text";
        inp.className = "tour-clarify-input";
        inp.placeholder = field.placeholder || "";
        if (values[field.key]) inp.value = String(values[field.key]);
        inp.addEventListener("input", () => {
          values[field.key] = inp.value.trim() || null;
        });
        wrap.appendChild(inp);
      }

      grid.appendChild(wrap);
    });
    card.appendChild(grid);

    const actions = document.createElement("div");
    actions.className = "tour-clarify-actions";

    const submitBtn = document.createElement("button");
    submitBtn.type = "button";
    submitBtn.className = "st-btn st-btn-primary";
    submitBtn.textContent = "Build My Trip →";
    submitBtn.addEventListener("click", () => {
      if (!values.destination || !String(values.destination).trim()) {
        notifyToast("Please choose or type a destination first.", "error");
        return;
      }
      if (!getAuthToken()) {
        window.dispatchEvent(new CustomEvent("portfolio:unauthorized", { detail: { feature: "Autonomous Tour Planner" } }));
        return;
      }
      submitBtn.disabled = true;
      skipBtn.disabled = true;
      submitTourRequest({
        query: originalQuery || "",
        constraints: cleanConstraintsPayload(values),
        action: "clarify_submit",
        skip_clarification: false,
      });
    });

    const skipBtn = document.createElement("button");
    skipBtn.type = "button";
    skipBtn.className = "st-btn";
    const defDest = req.smart_defaults?.destination ? ` (${req.smart_defaults.destination})` : "";
    skipBtn.textContent = `Skip & use smart defaults${defDest}`;
    skipBtn.addEventListener("click", () => {
      if (!getAuthToken()) {
        window.dispatchEvent(new CustomEvent("portfolio:unauthorized", { detail: { feature: "Autonomous Tour Planner" } }));
        return;
      }
      submitBtn.disabled = true;
      skipBtn.disabled = true;
      submitTourRequest({
        query: originalQuery || "",
        constraints: cleanConstraintsPayload(req.smart_defaults || values),
        action: "clarify_submit",
        skip_clarification: true,
      });
    });

    actions.append(submitBtn, skipBtn);
    card.appendChild(actions);
    container.innerHTML = "";
    container.appendChild(card);
  }

  function cleanConstraintsPayload(obj) {
    const out = {};
    if (!obj || typeof obj !== "object") return out;
    const allowed = [
      "destination", "origin", "checkin", "checkout", "duration_days", "adults",
      "children", "budget_tier", "budget_max_per_night", "total_trip_budget",
      "currency", "interests", "pace", "dietary", "constraints_notes",
    ];
    for (const k of allowed) {
      const v = obj[k];
      if (v !== undefined && v !== null && v !== "") out[k] = v;
    }
    return out;
  }

  // ── Honest Fail-Closed Failure Card ────────────────────────────────────────
  function renderFailureCard(container, errInfo, retryPayload) {
    const card = document.createElement("div");
    card.className = "tour-failure-card";

    const h = document.createElement("h3");
    h.style.margin = "0 0 6px";
    h.style.fontSize = "1.05rem";
    h.textContent = "Unable to produce a verified itinerary";
    card.appendChild(h);

    const p = document.createElement("p");
    p.style.margin = "0 0 10px";
    p.style.fontSize = "0.88rem";
    p.textContent = errInfo?.reason || "Live sources did not return enough verified data, so nothing was fabricated.";
    card.appendChild(p);

    if (Array.isArray(errInfo?.failed_agents) && errInfo.failed_agents.length > 0) {
      const meta = document.createElement("div");
      meta.className = "tour-chip-row";
      meta.style.marginBottom = "10px";
      errInfo.failed_agents.forEach((ag) => {
        const b = document.createElement("span");
        b.className = "tour-badge tour-badge-err";
        b.textContent = `Unavailable: ${ag}`;
        meta.appendChild(b);
      });
      card.appendChild(meta);
    }

    if (errInfo?.partial_weather) {
      const w = document.createElement("div");
      w.style.fontSize = "0.82rem";
      w.style.color = "var(--sand-700)";
      w.style.marginBottom = "8px";
      w.textContent = `Weather retrieved: ${errInfo.partial_weather}`;
      card.appendChild(w);
    }

    if (Array.isArray(errInfo?.partial_sources) && errInfo.partial_sources.length > 0) {
      const sLabel = document.createElement("div");
      sLabel.style.fontSize = "0.75rem";
      sLabel.style.fontWeight = "700";
      sLabel.style.marginBottom = "5px";
      sLabel.textContent = "RAW VERIFIED SOURCES RETRIEVED:";
      card.appendChild(sLabel);
      const citeRow = document.createElement("div");
      citeRow.className = "tour-citations";
      citeRow.style.marginBottom = "12px";
      errInfo.partial_sources.forEach((c) => {
        const link = makeLinkEl(`${c.title} ↗`, c.url);
        if (link) citeRow.appendChild(link);
      });
      card.appendChild(citeRow);
    }

    const actions = document.createElement("div");
    actions.className = "tour-chip-row";
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "st-btn st-btn-primary";
    retryBtn.textContent = "Retry Live Search";
    retryBtn.addEventListener("click", () => {
      submitTourRequest({ ...(retryPayload || { query: lastSubmittedQuery }), action: "retry" });
    });
    const adjustBtn = document.createElement("button");
    adjustBtn.type = "button";
    adjustBtn.className = "st-btn";
    adjustBtn.textContent = "Adjust Inputs";
    adjustBtn.addEventListener("click", () => {
      bottomInput?.focus();
      if (bottomInput && lastSubmittedQuery) bottomInput.value = lastSubmittedQuery;
    });
    actions.append(retryBtn, adjustBtn);
    card.appendChild(actions);

    container.innerHTML = "";
    container.appendChild(card);
  }

  // ── Editorial Trip Dashboard Renderer ──────────────────────────────────────
  function renderTripDashboard(container, plan, audit) {
    const dash = document.createElement("div");
    dash.className = "tour-dashboard";

    // 1. Header Band + Critic Audit Pill
    const hero = document.createElement("div");
    hero.className = "tour-hero-band";
    const h2 = document.createElement("h2");
    h2.className = "serif-heading";
    h2.style.margin = "0";
    h2.style.fontSize = "1.7rem";
    h2.style.fontWeight = "400";
    h2.style.color = "var(--sand-900)";
    h2.textContent = plan.headline || `${plan.duration_days}-Day ${plan.destination} Itinerary`;
    hero.appendChild(h2);

    if (plan.overview) {
      const ov = document.createElement("p");
      ov.style.margin = "6px 0 0";
      ov.style.fontSize = "0.9rem";
      ov.style.color = "var(--sand-700)";
      ov.style.lineHeight = "1.5";
      ov.textContent = plan.overview;
      hero.appendChild(ov);
    }

    const meta = document.createElement("div");
    meta.className = "tour-hero-meta";
    const addBadge = (txt, cls) => {
      const b = document.createElement("span");
      b.className = `tour-badge ${cls}`;
      b.textContent = txt;
      meta.appendChild(b);
    };
    addBadge(`${plan.checkin} → ${plan.checkout} (${plan.duration_days}d)`, "tour-badge-neutral");
    addBadge(`${plan.adults} adult${plan.adults === 1 ? "" : "s"}${plan.children ? `, ${plan.children} child` : ""}`, "tour-badge-neutral");
    if (plan.budget_tier) addBadge(plan.budget_tier.toUpperCase(), "tour-badge-neutral");
    if (audit) {
      const confCls = audit.confidence === "high" ? "tour-badge-ok" : (audit.confidence === "medium" ? "tour-badge-warn" : "tour-badge-err");
      addBadge(`Confidence: ${audit.confidence}`, confCls);
      const removed = (audit.urls_removed || 0) + (audit.unverified_prices_removed || 0) + (audit.ungrounded_items_removed || 0);
      addBadge(
        removed === 0 ? "✓ Critic Verified · 0 unverified claims" : `✓ Critic Cleaned · ${removed} stripped`,
        removed === 0 ? "tour-badge-ok" : "tour-badge-warn"
      );
      if (audit.rain_swaps_applied > 0) {
        addBadge(`🌧 ${audit.rain_swaps_applied} indoor swap(s)`, "tour-badge-warn");
      }
    }
    hero.appendChild(meta);
    dash.appendChild(hero);

    // 2. Weather Strip
    const wCard = document.createElement("div");
    wCard.className = "tour-section-card";
    wCard.innerHTML = `<div class="tour-section-title"><span>🌤️ Weather Forecast</span></div>`;
    if (plan.weather_summary) {
      const ws = document.createElement("div");
      ws.style.fontSize = "0.82rem";
      ws.style.color = "var(--sand-600)";
      ws.style.marginBottom = plan.weather_days?.length ? "8px" : "0";
      ws.textContent = plan.weather_summary;
      wCard.appendChild(ws);
    }
    if (Array.isArray(plan.weather_days) && plan.weather_days.length > 0) {
      const strip = document.createElement("div");
      strip.className = "tour-weather-strip";
      plan.weather_days.forEach((wd) => {
        const c = document.createElement("div");
        c.className = "tour-weather-card" + (wd.rain_alert ? " has-rain" : "");
        const hi = wd.temp_max_c != null ? `${Math.round(wd.temp_max_c)}°` : "—";
        const lo = wd.temp_min_c != null ? `${Math.round(wd.temp_min_c)}°` : "—";
        const rp = wd.rain_prob_pct != null ? `${Math.round(wd.rain_prob_pct)}% rain` : "";
        c.innerHTML = `
          <div style="font-weight:700;color:var(--sand-900);font-family:var(--st-font-mono);font-size:0.72rem;">${escapeHtml(wd.date)}</div>
          <div style="margin:3px 0;font-weight:600;color:var(--sand-800);">${escapeHtml(wd.condition)}${wd.rain_alert ? " ⚠️" : ""}</div>
          <div style="color:var(--sand-600);">${escapeHtml(hi)} / ${escapeHtml(lo)} ${rp ? `· ${escapeHtml(rp)}` : ""}</div>
        `;
        strip.appendChild(c);
      });
      wCard.appendChild(strip);
    }
    dash.appendChild(wCard);

    // 3. Stays Cards Grid (grouped by overnight base hub when multi-city!)
    const sCard = document.createElement("div");
    sCard.className = "tour-section-card";
    sCard.innerHTML = `<div class="tour-section-title"><span>🏡 Verified Stays &amp; Neighborhoods</span></div>`;
    const stayCitations = (plan.citations || []).filter((c) => c && (c.source_type === "stay" || detectStayPlatform(c.url)));
    const baseBlocks = Array.isArray(plan.base_blocks) ? plan.base_blocks : [];
    const isMultiBase = baseBlocks.length >= 2;
    const liveSearchLinks = buildLiveStaySearchLinks(plan);

    const renderStayCard = (st) => {
      const item = document.createElement("div");
      item.className = "tour-stay-card" + (st.is_primary ? " is-primary" : "");
      const nameEl = document.createElement("div");
      nameEl.className = "tour-stay-name";
      nameEl.textContent = st.name;
      item.appendChild(nameEl);

      const badgeRow = document.createElement("div");
      badgeRow.className = "tour-chip-row";
      const plat = detectStayPlatform(st.url);
      if (plat) {
        const pb = document.createElement("span");
        pb.className = `tour-badge ${plat.cls}`;
        pb.textContent = plat.label;
        badgeRow.appendChild(pb);
      }
      if (st.nights_label) {
        const nb = document.createElement("span");
        nb.className = "tour-badge tour-badge-ok";
        nb.textContent = st.nights_label;
        badgeRow.appendChild(nb);
      } else if (st.is_primary) {
        const b = document.createElement("span");
        b.className = "tour-badge tour-badge-ok";
        b.textContent = "Top Match";
        badgeRow.appendChild(b);
      }
      if (st.base_location && !isMultiBase) {
        const bb = document.createElement("span");
        bb.className = "tour-badge tour-badge-neutral";
        bb.textContent = st.base_location;
        badgeRow.appendChild(bb);
      }
      if (st.is_guide_only) {
        const b = document.createElement("span");
        b.className = "tour-badge tour-badge-warn";
        b.textContent = "Guide Only";
        badgeRow.appendChild(b);
      }
      const priceBadge = document.createElement("span");
      priceBadge.className = "tour-badge tour-badge-neutral";
      priceBadge.textContent = st.price_per_night != null
        ? `${st.price_currency || plan.currency} ${Number(st.price_per_night).toLocaleString()}/night`
        : "Check live rate";
      badgeRow.appendChild(priceBadge);
      if (st.rating != null) {
        const rb = document.createElement("span");
        rb.className = "tour-badge tour-badge-neutral";
        rb.textContent = `⭐ ${st.rating}`;
        badgeRow.appendChild(rb);
      }
      item.appendChild(badgeRow);

      if (st.neighborhood || st.description) {
        const desc = document.createElement("div");
        desc.style.color = "var(--sand-700)";
        desc.style.lineHeight = "1.4";
        desc.textContent = [st.neighborhood, st.description].filter(Boolean).join(" — ");
        item.appendChild(desc);
      }
      const linkLabel = plat ? `View on ${plat.label} ↗` : "Open verified source ↗";
      const link = makeLinkEl(linkLabel, st.url);
      if (link) item.appendChild(link);
      return item;
    };

    if (isMultiBase) {
      baseBlocks.forEach((blk) => {
        const grp = document.createElement("div");
        grp.className = "tour-base-group";
        const gHead = document.createElement("div");
        gHead.className = "tour-base-group-head";
        const nightTxt = blk.start_day === blk.end_day ? `Night ${blk.start_day}` : `Nights ${blk.start_day}–${blk.end_day}`;
        gHead.innerHTML = `<strong>${escapeHtml(blk.base)}</strong><span class="tour-badge tour-badge-neutral">${escapeHtml(nightTxt)} · ${escapeHtml(blk.nights)}n (${escapeHtml(blk.checkin)} → ${escapeHtml(blk.checkout)})</span>`;
        grp.appendChild(gHead);

        const matchingStays = (plan.stays || []).filter((s) => baseNamesMatch(s.base_location, blk.base));
        if (matchingStays.length > 0) {
          const sGrid = document.createElement("div");
          sGrid.className = "tour-stays-grid";
          matchingStays.forEach((st) => sGrid.appendChild(renderStayCard(st)));
          grp.appendChild(sGrid);
        } else {
          const note = document.createElement("div");
          note.style.fontSize = "0.82rem";
          note.style.color = "var(--sand-600)";
          note.textContent = `No individual listing returned for ${blk.base} — check live rates for these exact dates below:`;
          grp.appendChild(note);
        }
        const hubSearch = buildLiveStaySearchLinks(plan, blk.base, blk.checkin, blk.checkout);
        const sBar = document.createElement("div");
        sBar.className = "tour-stay-search-bar";
        hubSearch.forEach((sl) => {
          const lnk = makeLinkEl(sl.label, sl.url, sl.cls);
          if (lnk) sBar.appendChild(lnk);
        });
        grp.appendChild(sBar);
        sCard.appendChild(grp);
      });
    } else if (Array.isArray(plan.stays) && plan.stays.length > 0) {
      const sGrid = document.createElement("div");
      sGrid.className = "tour-stays-grid";
      plan.stays.forEach((st) => sGrid.appendChild(renderStayCard(st)));
      sCard.appendChild(sGrid);
      if (liveSearchLinks.length > 0) {
        const sBar = document.createElement("div");
        sBar.className = "tour-stay-search-bar";
        const lbl = document.createElement("span");
        lbl.className = "tour-stay-search-label";
        lbl.textContent = "Live date search:";
        sBar.appendChild(lbl);
        liveSearchLinks.forEach((sl) => {
          const lnk = makeLinkEl(sl.label, sl.url, sl.cls);
          if (lnk) sBar.appendChild(lnk);
        });
        sCard.appendChild(sBar);
      }
    } else if (stayCitations.length > 0) {
      const hint = document.createElement("div");
      hint.style.fontSize = "0.82rem";
      hint.style.color = "var(--sand-700)";
      hint.style.marginBottom = "8px";
      hint.textContent = "Verified Airbnb & hotel pages found for your dates (open directly to confirm availability and nightly rates):";
      sCard.appendChild(hint);
      const citeRow = document.createElement("div");
      citeRow.className = "tour-citations";
      stayCitations.forEach((sc) => {
        const plat = detectStayPlatform(sc.url);
        const lnk = makeLinkEl(`${plat ? plat.label + " · " : ""}${sc.title} ↗`, sc.url, `tour-cite-link${plat ? " " + plat.cls : ""}`);
        if (lnk) citeRow.appendChild(lnk);
      });
      sCard.appendChild(citeRow);
    } else {
      const empty = document.createElement("div");
      empty.style.fontSize = "0.84rem";
      empty.style.color = "var(--sand-600)";
      empty.textContent = "No individual stay listings returned by search — use the live Airbnb & Booking.com links below for real-time rates.";
      sCard.appendChild(empty);
    }
    if (!isMultiBase && !(Array.isArray(plan.stays) && plan.stays.length > 0) && liveSearchLinks.length > 0) {
      const sBar = document.createElement("div");
      sBar.className = "tour-stay-search-bar";
      liveSearchLinks.forEach((sl) => {
        const lnk = makeLinkEl(sl.label, sl.url, sl.cls);
        if (lnk) sBar.appendChild(lnk);
      });
      sCard.appendChild(sBar);
    }
    if (plan.stays_note) {
      const note = document.createElement("div");
      note.style.marginTop = "8px";
      note.style.fontSize = "0.78rem";
      note.style.color = "var(--sand-600)";
      note.textContent = plan.stays_note;
      sCard.appendChild(note);
    }
    dash.appendChild(sCard);

    // 4. Sourced Budget Breakdown Panel (strictly real tool-backed figures!)
    const bCard = document.createElement("div");
    bCard.className = "tour-section-card";
    bCard.innerHTML = `<div class="tour-section-title"><span>💰 Source-Backed Budget Evidence</span><span class="tour-badge tour-badge-neutral">${escapeHtml(plan.budget?.currency || plan.currency || "USD")}</span></div>`;
    const items = plan.budget?.line_items || [];
    if (items.length > 0) {
      const list = document.createElement("div");
      list.className = "tour-budget-list";
      items.forEach((li) => {
        const row = document.createElement("div");
        row.className = "tour-budget-row";
        const left = document.createElement("div");
        const cat = document.createElement("strong");
        cat.style.textTransform = "capitalize";
        cat.textContent = `${li.category}: `;
        const lbl = document.createElement("span");
        lbl.style.color = "var(--sand-700)";
        lbl.textContent = `${li.label} (${li.basis === "verified_listing" ? "listing" : "source est."})`;
        left.append(cat, lbl);
        if (li.source_url) {
          const lnk = makeLinkEl(" ↗", li.source_url);
          if (lnk) {
            lnk.style.padding = "1px 6px";
            lnk.style.marginLeft = "6px";
            left.appendChild(lnk);
          }
        }
        const amt = document.createElement("span");
        amt.style.fontFamily = "var(--st-font-mono)";
        amt.style.fontWeight = "700";
        amt.style.whiteSpace = "nowrap";
        amt.textContent = `${li.currency} ${Number(li.amount).toLocaleString()}`;
        row.append(left, amt);
        list.appendChild(row);
      });
      bCard.appendChild(list);
    } else {
      const msg = document.createElement("div");
      msg.style.fontSize = "0.84rem";
      msg.style.color = "var(--sand-600)";
      msg.textContent = "No verified prices returned by live sources — use the stay and source links to check current rates.";
      bCard.appendChild(msg);
    }
    if (Array.isArray(plan.budget?.notes) && plan.budget.notes.length > 0) {
      plan.budget.notes.forEach((n) => {
        const nt = document.createElement("div");
        nt.style.marginTop = "6px";
        nt.style.fontSize = "0.76rem";
        nt.style.color = "var(--sand-600)";
        nt.textContent = n;
        bCard.appendChild(nt);
      });
    }
    dash.appendChild(bCard);

    // 5. Tabbed Day-by-Day Timeline (with Route Strip + Per-Day Hub Stay & Transit!)
    if (Array.isArray(plan.days) && plan.days.length > 0) {
      const dCard = document.createElement("div");
      dCard.className = "tour-section-card";
      dCard.innerHTML = `<div class="tour-section-title"><span>🧭 Day-by-Day Itinerary</span></div>`;

      const tabs = document.createElement("div");
      tabs.className = "tour-day-tabs";
      const panelHost = document.createElement("div");

      // Clickable route strip showing every overnight base block across the trip
      if (isMultiBase) {
        const rStrip = document.createElement("div");
        rStrip.className = "tour-route-strip";
        baseBlocks.forEach((blk, bIdx) => {
          if (bIdx > 0) {
            const arr = document.createElement("span");
            arr.className = "tour-route-arrow";
            arr.textContent = "→";
            rStrip.appendChild(arr);
          }
          const pill = document.createElement("button");
          pill.type = "button";
          pill.className = "tour-route-pill";
          const nLbl = blk.start_day === blk.end_day ? `D${blk.start_day}` : `D${blk.start_day}–${blk.end_day}`;
          pill.textContent = `${blk.base} · ${blk.nights}n (${nLbl})`;
          pill.addEventListener("click", () => {
            const targetIdx = plan.days.findIndex((x) => x.day_number === blk.start_day);
            if (targetIdx >= 0) tabs.children[targetIdx]?.click();
          });
          rStrip.appendChild(pill);
        });
        dCard.appendChild(rStrip);
      }

      const actionLabelMap = {
        check_in: "Check-in & Stay",
        stay: "Overnight Stay",
        switch_base: "Move & Check-in",
        check_out: "Check-out",
      };

      const renderDay = (day, dayIdx) => {
        panelHost.innerHTML = "";
        const dayBase = day.overnight_base || plan.destination || "";
        const head = document.createElement("div");
        head.style.marginBottom = "10px";
        head.style.fontSize = "0.88rem";
        head.style.color = "var(--sand-800)";
        head.innerHTML = `<strong>Day ${escapeHtml(day.day_number)} (${escapeHtml(day.date)}) — ${escapeHtml(day.theme)}</strong>` +
          (day.overnight_base ? ` <span class="tour-badge tour-badge-ok">Base: ${escapeHtml(day.overnight_base)}</span>` : "") +
          (day.weather_note ? ` <span class="tour-badge ${day.rain_alert ? "tour-badge-warn" : "tour-badge-neutral"}">${escapeHtml(day.weather_note)}</span>` : "");
        panelHost.appendChild(head);

        // Inter-base transit banner when switching overnight city/region
        if (day.stay_action === "switch_base" && day.transit_from_prev) {
          const prevDay = dayIdx > 0 ? plan.days[dayIdx - 1] : null;
          const tBox = document.createElement("div");
          tBox.className = "tour-transit-banner";
          const tLbl = document.createElement("div");
          tLbl.className = "tour-slot-period";
          tLbl.textContent = "Base Transfer";
          const tBody = document.createElement("div");
          const tHead = document.createElement("div");
          tHead.style.fontWeight = "700";
          tHead.style.color = "var(--sand-900)";
          tHead.textContent = prevDay?.overnight_base ? `${prevDay.overnight_base} → ${dayBase}` : `Move to ${dayBase}`;
          const tDesc = document.createElement("div");
          tDesc.style.color = "var(--sand-700)";
          tDesc.style.marginTop = "2px";
          tDesc.textContent = day.transit_from_prev;
          tBody.append(tHead, tDesc);
          const tLink = makeLinkEl("Transit source ↗", day.transit_url);
          if (tLink) {
            tLink.style.marginTop = "5px";
            tBody.appendChild(tLink);
          }
          tBox.append(tLbl, tBody);
          panelHost.appendChild(tBox);
        }

        // Per-day Stay / Hotel / Airbnb banner scoped STRICTLY to this night's base & dates
        const stayBanner = document.createElement("div");
        stayBanner.className = "tour-day-stay-banner";
        const stayPeriodLabel = actionLabelMap[day.stay_action] || (dayIdx === 0 ? "Check-in & Stay" : "Overnight Stay");
        const stayLbl = document.createElement("div");
        stayLbl.className = "tour-slot-period";
        stayLbl.textContent = stayPeriodLabel;

        const stayBody = document.createElement("div");
        stayBody.className = "tour-day-stay-body";

        const hubSearchLinks = buildLiveStaySearchLinks(
          plan,
          day.overnight_base || "",
          day.stay_checkin || day.date,
          day.stay_checkout || plan.checkout
        );
        const dayAltStays = (plan.stays || []).filter(
          (s) => s.url && s.name !== day.stay_name && (!day.overnight_base || baseNamesMatch(s.base_location, day.overnight_base))
        ).slice(0, 2);

        if (day.stay_name) {
          const titleRow = document.createElement("div");
          titleRow.className = "tour-chip-row";
          const stName = document.createElement("strong");
          stName.style.color = "var(--sand-900)";
          stName.textContent = day.stay_name;
          titleRow.appendChild(stName);
          const plat = detectStayPlatform(day.stay_url);
          if (plat) {
            const pb = document.createElement("span");
            pb.className = `tour-badge ${plat.cls}`;
            pb.textContent = plat.label;
            titleRow.appendChild(pb);
          }
          const pBadge = document.createElement("span");
          pBadge.className = "tour-badge tour-badge-neutral";
          pBadge.textContent = day.stay_price_per_night != null
            ? `${day.stay_currency || plan.currency} ${Number(day.stay_price_per_night).toLocaleString()}/night`
            : "Check live rate";
          titleRow.appendChild(pBadge);
          stayBody.appendChild(titleRow);

          const linkRow = document.createElement("div");
          linkRow.className = "tour-citations";
          linkRow.style.marginTop = "6px";
          const mainLink = makeLinkEl(plat ? `View on ${plat.label} ↗` : "Open stay source ↗", day.stay_url);
          if (mainLink) linkRow.appendChild(mainLink);
          dayAltStays.forEach((alt) => {
            const aPlat = detectStayPlatform(alt.url);
            const aLnk = makeLinkEl(`Alt: ${aPlat ? aPlat.label + " · " : ""}${alt.name} ↗`, alt.url);
            if (aLnk) linkRow.appendChild(aLnk);
          });
          if (day.stay_action !== "check_out") {
            hubSearchLinks.forEach((sl) => {
              const lnk = makeLinkEl(sl.label, sl.url, sl.cls);
              if (lnk) linkRow.appendChild(lnk);
            });
          }
          stayBody.appendChild(linkRow);
        } else {
          const fallbackTxt = document.createElement("div");
          fallbackTxt.style.fontSize = "0.82rem";
          fallbackTxt.style.color = "var(--sand-700)";
          fallbackTxt.textContent = `No verified stay matched for ${dayBase} yet — check live Airbnb & hotel rates for this base:`;
          stayBody.appendChild(fallbackTxt);
          const linkRow = document.createElement("div");
          linkRow.className = "tour-citations";
          linkRow.style.marginTop = "6px";
          dayAltStays.forEach((alt) => {
            const aPlat = detectStayPlatform(alt.url);
            const aLnk = makeLinkEl(`${aPlat ? aPlat.label + " · " : ""}${alt.name} ↗`, alt.url);
            if (aLnk) linkRow.appendChild(aLnk);
          });
          hubSearchLinks.forEach((sl) => {
            const lnk = makeLinkEl(sl.label, sl.url, sl.cls);
            if (lnk) linkRow.appendChild(lnk);
          });
          stayBody.appendChild(linkRow);
        }
        stayBanner.append(stayLbl, stayBody);
        panelHost.appendChild(stayBanner);

        const panel = document.createElement("div");
        panel.className = "tour-day-panel";
        (day.slots || []).forEach((sl) => {
          const row = document.createElement("div");
          row.className = "tour-slot-row";
          const per = document.createElement("div");
          per.className = "tour-slot-period";
          per.textContent = sl.period;

          const body = document.createElement("div");
          const t = document.createElement("div");
          t.style.fontWeight = "700";
          t.style.color = "var(--sand-900)";
          t.textContent = sl.title;
          body.appendChild(t);

          const tags = document.createElement("div");
          tags.className = "tour-chip-row";
          tags.style.margin = "4px 0";
          if (sl.rain_swapped) {
            const b = document.createElement("span");
            b.className = "tour-badge tour-badge-warn";
            b.textContent = "Swapped indoors (rain)";
            tags.appendChild(b);
          } else if (sl.rain_warning) {
            const b = document.createElement("span");
            b.className = "tour-badge tour-badge-warn";
            b.textContent = "Outdoor · rain risk";
            tags.appendChild(b);
          }
          if (sl.estimated_cost != null) {
            const b = document.createElement("span");
            b.className = "tour-badge tour-badge-neutral";
            b.textContent = `${sl.cost_currency || plan.currency} ${Number(sl.estimated_cost).toLocaleString()} (source)`;
            tags.appendChild(b);
          }
          if (tags.children.length > 0) body.appendChild(tags);

          if (sl.description) {
            const desc = document.createElement("div");
            desc.style.color = "var(--sand-700)";
            desc.style.lineHeight = "1.45";
            desc.textContent = sl.description;
            body.appendChild(desc);
          }
          if (sl.transport_tip) {
            const tip = document.createElement("div");
            tip.style.marginTop = "4px";
            tip.style.fontSize = "0.78rem";
            tip.style.color = "var(--sand-600)";
            tip.textContent = `Transit: ${sl.transport_tip}`;
            body.appendChild(tip);
          }
          const lnk = makeLinkEl("Source ↗", sl.url);
          if (lnk) {
            lnk.style.marginTop = "6px";
            body.appendChild(lnk);
          }
          row.append(per, body);
          panel.appendChild(row);
        });
        panelHost.appendChild(panel);
      };

      plan.days.forEach((day, idx) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "tour-chip-btn" + (idx === 0 ? " is-selected" : "");
        const moveMark = day.stay_action === "switch_base" ? " ⇄" : "";
        b.textContent = `Day ${day.day_number}${moveMark}${day.rain_alert ? " 🌧" : ""}`;
        b.addEventListener("click", () => {
          tabs.querySelectorAll(".tour-chip-btn").forEach((x) => x.classList.remove("is-selected"));
          b.classList.add("is-selected");
          renderDay(day, idx);
        });
        tabs.appendChild(b);
      });
      renderDay(plan.days[0], 0);
      dCard.append(tabs, panelHost);
      dash.appendChild(dCard);
    }

    // 6. Interactive Packing Checklist (persisted in localStorage)
    if (Array.isArray(plan.packing_list) && plan.packing_list.length > 0) {
      const pCard = document.createElement("div");
      pCard.className = "tour-section-card";
      pCard.innerHTML = `<div class="tour-section-title"><span>🎒 Packing Checklist</span></div>`;
      const checked = loadCheckedPackItems();
      const grid = document.createElement("div");
      grid.className = "tour-packing-grid";
      plan.packing_list.forEach((itemText) => {
        const lbl = document.createElement("label");
        lbl.className = "tour-pack-item";
        const cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = checked.has(itemText);
        cb.addEventListener("change", () => {
          if (cb.checked) checked.add(itemText);
          else checked.delete(itemText);
          saveCheckedPackItems(checked);
        });
        const span = document.createElement("span");
        span.textContent = itemText;
        lbl.append(cb, span);
        grid.appendChild(lbl);
      });
      pCard.appendChild(grid);
      dash.appendChild(pCard);
    }

    // 7. Transit, Safety & Verified Citations
    if ((plan.transit_tips && plan.transit_tips.length) || (plan.safety_tips && plan.safety_tips.length) || (plan.citations && plan.citations.length)) {
      const cCard = document.createElement("div");
      cCard.className = "tour-section-card";
      cCard.innerHTML = `<div class="tour-section-title"><span>🔗 Logistics &amp; Verified Sources</span></div>`;
      const notes = [...(plan.transit_tips || []), ...(plan.safety_tips || [])];
      if (notes.length > 0) {
        const ul = document.createElement("ul");
        ul.style.margin = "0 0 10px";
        ul.style.paddingLeft = "1.2rem";
        ul.style.fontSize = "0.83rem";
        ul.style.color = "var(--sand-700)";
        notes.forEach((n) => {
          const li = document.createElement("li");
          li.textContent = n;
          ul.appendChild(li);
        });
        cCard.appendChild(ul);
      }
      if (Array.isArray(plan.citations) && plan.citations.length > 0) {
        const row = document.createElement("div");
        row.className = "tour-citations";
        plan.citations.forEach((ct) => {
          const lnk = makeLinkEl(`${ct.title} ↗`, ct.url);
          if (lnk) row.appendChild(lnk);
        });
        cCard.appendChild(row);
      }
      dash.appendChild(cCard);
    }

    // 8. Critic Warnings (honest disclosures)
    if (audit && Array.isArray(audit.warnings) && audit.warnings.length > 0) {
      const wBox = document.createElement("div");
      wBox.className = "tour-clarify-think";
      wBox.style.marginBottom = "0";
      wBox.textContent = `Audit notes: ${audit.warnings.join(" • ")}`;
      dash.appendChild(wBox);
    }

    // 9. Follow-Up Refinement & Export Bar
    const bar = document.createElement("div");
    bar.className = "tour-refine-bar";
    const refines = [
      { label: "Make it cheaper", query: "Refine this plan with cheaper stay and transit options using real sources." },
      { label: "Swap rainy outdoor plans", query: "Swap any outdoor activities on high-rain days for verified indoor alternatives." },
      { label: "Vegetarian focus", query: "Focus dining recommendations on verified vegetarian restaurants." },
    ];
    refines.forEach((rf) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "tour-chip-btn";
      b.textContent = rf.label;
      b.addEventListener("click", () => {
        submitTourRequest({ query: rf.query, action: "refine" });
      });
      bar.appendChild(b);
    });

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "tour-chip-btn";
    copyBtn.textContent = "Copy Markdown";
    copyBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(plan.markdown_export || "");
        notifyToast("Itinerary Markdown copied.", "success");
      } catch (_) {
        notifyToast("Clipboard unavailable.", "error");
      }
    });
    bar.appendChild(copyBtn);

    const dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.className = "tour-chip-btn";
    dlBtn.textContent = "Download .md";
    dlBtn.addEventListener("click", () => {
      const blob = new Blob([plan.markdown_export || ""], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      const slug = (plan.destination || "trip").toLowerCase().replace(/[^a-z0-9]+/g, "-");
      a.download = `${slug}-itinerary.md`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    bar.appendChild(dlBtn);
    dash.appendChild(bar);

    container.innerHTML = "";
    container.appendChild(dash);
  }

  // ── Thread History Restore (Markdown transcript + latest live snapshot) ────
  function mountSnapshotIntoHost(host, snap) {
    const inner = document.createElement("div");
    host.innerHTML = "";
    if (Array.isArray(snap.agent_traces) && snap.agent_traces.length > 0) {
      const strip = createSwarmStrip();
      snap.agent_traces.forEach((t) => updateLanePill(strip, t));
      host.appendChild(strip);
    }
    if (Array.isArray(snap.thinking_trace) && snap.thinking_trace.length > 0) {
      const tr = createTraceDrawer(false);
      snap.thinking_trace.forEach((e) => appendTraceEntry(tr, e.agent, e.text));
      host.appendChild(tr.details);
    }
    host.appendChild(inner);
    currentPhase = snap.phase || "empty";
    if (snap.phase === "plan" && snap.trip_plan) {
      renderTripDashboard(inner, snap.trip_plan, snap.critic_audit);
    } else if (snap.phase === "needs_clarification" && snap.clarification) {
      renderClarificationCard(inner, snap.clarification, "", snap.constraints);
    } else if (snap.phase === "failed") {
      renderFailureCard(inner, snap.error_summary, { query: lastSubmittedQuery, constraints: snap.constraints });
    }
  }

  async function loadThreadHistory() {
    const mySeq = ++historyLoadSeq;
    const requestedThreadId = currentThreadId;
    if (!getAuthToken()) {
      currentPhase = "empty";
      setHeroState(true);
      return;
    }
    try {
      const [res, snap] = await Promise.all([
        apiGetChatHistory(requestedThreadId).catch(() => null),
        apiGetTourThreadState(requestedThreadId),
      ]);
      // Ignore stale history response if user started a chat, switched thread, or sent a query meanwhile
      if (mySeq !== historyLoadSeq || requestedThreadId !== currentThreadId) return;
      const hasMsgs = Boolean(res && Array.isArray(res.messages) && res.messages.length > 0);
      const hasSnap = Boolean(snap && snap.phase && snap.phase !== "empty");

      if (hasMsgs) {
        setHeroState(false);
        chatHistory.innerHTML = "";
        let lastAssistantEl = null;
        res.messages.forEach((msg) => {
          const role = (msg.role || msg.type || "").toLowerCase();
          const isUser = role === "user" || role === "human";
          const msgDiv = document.createElement("div");
          msgDiv.className = `st-chat-message ${isUser ? "user" : "assistant"}`;
          msgDiv.innerHTML = `
            <div class="st-chat-avatar">${isUser ? "👤" : "🏡"}</div>
            <div class="st-chat-content">
              ${isUser ? `<strong>You</strong><br>${escapeHtml(msg.content)}` : `<div class="tour-live-host"><div class="st-markdown-body">${renderSafeMarkdown(msg.content)}</div></div>`}
            </div>
          `;
          chatHistory.appendChild(msgDiv);
          if (!isUser) lastAssistantEl = msgDiv;
        });

        // Upgrade ONLY the latest assistant bubble to the rich interactive dashboard/card/failure panel
        if (lastAssistantEl && hasSnap) {
          const host = lastAssistantEl.querySelector(".tour-live-host");
          if (host) mountSnapshotIntoHost(host, snap);
        }
        chatHistory.lastElementChild?.scrollIntoView({ behavior: "smooth" });
      } else if (hasSnap) {
        setHeroState(false);
        chatHistory.innerHTML = "";
        const msgDiv = document.createElement("div");
        msgDiv.className = "st-chat-message assistant";
        msgDiv.innerHTML = `<div class="st-chat-avatar">🏡</div><div class="st-chat-content"><div class="tour-live-host"></div></div>`;
        chatHistory.appendChild(msgDiv);
        mountSnapshotIntoHost(msgDiv.querySelector(".tour-live-host"), snap);
      } else {
        currentPhase = "empty";
        setHeroState(true);
      }
    } catch (e) {
      if (mySeq !== historyLoadSeq || requestedThreadId !== currentThreadId) return;
      console.warn("Could not load Tour chat history:", e);
      currentPhase = "empty";
      setHeroState(true);
    }
  }

  loadThreadHistory();

  function startNewChat() {
    historyLoadSeq++;
    stopActiveStream();
    currentThreadId = "tour-" + Math.random().toString(36).substring(2, 9);
    localStorage.setItem("portfolio_tour_thread_id", currentThreadId);
    lastSubmittedQuery = "";
    lastSubmittedConstraints = null;
    currentPhase = "empty";
    updateThreadUI();
    setHeroState(true);
    window.dispatchEvent(new CustomEvent("portfolio:thread_switched"));
  }

  window.addEventListener("portfolio:reload_tour_history", (e) => {
    if (e.detail?.threadId) {
      stopActiveStream();
      currentThreadId = e.detail.threadId;
      localStorage.setItem("portfolio_tour_thread_id", currentThreadId);
      updateThreadUI();
      loadThreadHistory();
      window.dispatchEvent(new CustomEvent("portfolio:thread_switched"));
    }
  });

  window.addEventListener("portfolio:reset_tour_chat", () => startNewChat());

  function handlePromptClick(promptEl) {
    if (!promptEl) return;
    const q = promptEl.getAttribute("data-query") || promptEl.getAttribute("data-prompt") || promptEl.textContent.trim();
    if (!q) return;
    submitTourRequest({ query: q, action: "query" });
  }

  document.getElementById("tab-tour")?.addEventListener("click", (e) => {
    const chip = e.target.closest(".st-agent-prompt-item, .st-suggestion-chip");
    if (chip) {
      e.preventDefault();
      e.stopPropagation();
      handlePromptClick(chip);
    }
  });

  const submitFromInput = (input, isBottomBar) => {
    const q = (input?.value || "").trim();
    if (!q) return;
    const action = isBottomBar && currentPhase === "plan" ? "refine" : "query";
    submitTourRequest({ query: q, action });
  };

  heroInput?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitFromInput(heroInput, false);
    }
  });
  bottomInput?.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      submitFromInput(bottomInput, true);
    }
  });

  heroSendBtn?.addEventListener("click", () => submitFromInput(heroInput, false));
  bottomSendBtn?.addEventListener("click", () => submitFromInput(bottomInput, true));

  function submitTourRequest({ query = "", constraints = null, action = "query", skip_clarification = false }) {
    if (!getAuthToken()) {
      window.dispatchEvent(new CustomEvent("portfolio:unauthorized", { detail: { feature: "Autonomous Tour Planner" } }));
      return;
    }

    const displayUserText =
      (query || "").trim() ||
      (skip_clarification ? "Skip clarification — use smart defaults" : `Trip details confirmed: ${constraints?.destination || ""}`);

    lastSubmittedQuery = query || lastSubmittedQuery;
    lastSubmittedConstraints = constraints || lastSubmittedConstraints;

    if (heroInput) heroInput.value = "";
    if (bottomInput) bottomInput.value = "";
    historyLoadSeq++;
    stopActiveStream();
    setButtonsDisabled(true);
    setHeroState(false);

    window.dispatchEvent(
      new CustomEvent("portfolio:chat_updated", {
        detail: {
          agent: "tour",
          agentName: "Tour",
          threadId: currentThreadId,
          title: displayUserText.length > 40 ? displayUserText.substring(0, 37) + "..." : displayUserText,
        },
      })
    );

    // 1. User bubble
    const userMsg = document.createElement("div");
    userMsg.className = "st-chat-message user";
    userMsg.innerHTML = `<div class="st-chat-avatar">👤</div><div class="st-chat-content"><strong>You</strong><br>${escapeHtml(displayUserText)}</div>`;
    chatHistory.appendChild(userMsg);

    // 2. Assistant bubble with status badge, live swarm strip, thinking trace, and output host
    const assistantMsg = document.createElement("div");
    assistantMsg.className = "st-chat-message assistant";
    const avatar = document.createElement("div");
    avatar.className = "st-chat-avatar";
    avatar.textContent = "🏡";
    const content = document.createElement("div");
    content.className = "st-chat-content";

    const statusBadge = document.createElement("div");
    statusBadge.className = "st-agent-status-badge";
    statusBadge.innerHTML = `<span class="st-spinner"></span><span class="st-status-label">Dispatching Tour Swarm... (0.0s)</span>`;
    const statusLabel = statusBadge.querySelector(".st-status-label");

    const strip = createSwarmStrip();
    const traceUI = createTraceDrawer(false);
    const resultHost = document.createElement("div");

    content.append(statusBadge, strip, traceUI.details, resultHost);
    assistantMsg.append(avatar, content);
    chatHistory.appendChild(assistantMsg);
    assistantMsg.scrollIntoView({ behavior: "smooth" });

    const reqStartMs = Date.now();
    let currentStepLabel = "Dispatching Tour Swarm...";
    activeTimer = setInterval(() => {
      if (statusLabel) {
        statusLabel.textContent = `${currentStepLabel} (${((Date.now() - reqStartMs) / 1000).toFixed(1)}s)`;
      }
    }, 100);

    const requestPayload = {
      query: query || "",
      session_id: currentThreadId,
      constraints,
      action,
      skip_clarification,
    };

    activeStream = streamTourSwarm(requestPayload, {
      onStatus: (data) => {
        currentStepLabel = data?.message || "Working...";
      },
      onAgentState: (trace) => updateLanePill(strip, trace),
      onThinking: (data) => appendTraceEntry(traceUI, data?.agent, data?.text),
      onToolResult: (data) => {
        if (data?.is_fallback) {
          appendTraceEntry(traceUI, `${data.tool} (fallback)`, data.output || "");
        }
      },
      onClarification: () => {
        // Rendered cleanly in onDone so all traces settle first
      },
      onDone: (data) => {
        if (activeTimer) {
          clearInterval(activeTimer);
          activeTimer = null;
        }
        activeStream = null;
        statusBadge.style.display = "none";
        setButtonsDisabled(false);

        if (Array.isArray(data.agent_traces)) {
          data.agent_traces.forEach((t) => updateLanePill(strip, t));
        }
        if (traceUI.body.children.length === 0 && Array.isArray(data.thinking_trace)) {
          data.thinking_trace.forEach((e) => appendTraceEntry(traceUI, e.agent, e.text));
        }
        currentPhase = data.phase || "empty";

        if (data.phase === "needs_clarification" && data.clarification) {
          renderClarificationCard(resultHost, data.clarification, query, data.constraints);
        } else if (data.phase === "failed") {
          const criticPill = strip.querySelector('[data-agent="critic"]');
          if (criticPill && !criticPill.classList.contains("is-ok") && !criticPill.classList.contains("is-degraded")) {
            updateLanePill(strip, { agent: "critic", status: "skipped", tool_used: "Not run", latency_ms: 0 });
            const stEl = criticPill.querySelector(".tour-lane-state");
            if (stEl) stEl.textContent = "skipped";
          }
          renderFailureCard(resultHost, data.error_summary, requestPayload);
        } else if (data.trip_plan) {
          renderTripDashboard(resultHost, data.trip_plan, data.critic_audit);
        } else if (data.content || data.full_text) {
          const md = document.createElement("div");
          md.className = "st-markdown-body";
          md.innerHTML = renderSafeMarkdown(data.content || data.full_text);
          resultHost.appendChild(md);
        }
        assistantMsg.scrollIntoView({ behavior: "smooth", block: "nearest" });
      },
      onError: (errMsg) => {
        if (activeTimer) {
          clearInterval(activeTimer);
          activeTimer = null;
        }
        activeStream = null;
        statusBadge.style.display = "none";
        setButtonsDisabled(false);
        renderFailureCard(resultHost, { reason: String(errMsg || "Unexpected error.") }, requestPayload);
      },
    });
  }
}
