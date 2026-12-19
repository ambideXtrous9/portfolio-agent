# Autonomous Tour Planner Swarm Implementation Plan

> **For agentic workers:** Execute task-by-task on branch `feat/tour-planner-swarm` using TDD (RED -> GREEN) and end with a fresh read-only review + headless Chromium UI test.

**Goal:** Upgrade the Autonomous Tour Planner into a fail-closed, real-data-only, Vercel-safe LangGraph multi-agent swarm with inline clarification cards, live specialist lanes, thinking/tool trace, deterministic Critic grounding audit, and an editorial sand/terracotta/sage trip dashboard.

**Architecture:** Modular `backend/app/tour_swarm/` package (`schemas.py`, `tools.py`, `prompts.py`, `agents.py`, `graph.py`) wrapped by thin FastAPI router [tour.py](file:///home/sushovan/sushovan/STUDY/Streamlit-AI-Portfolio/backend/app/api/endpoints/tour.py), streaming SSE over `POST /api/tour/stream` (plus backwards-compatible `GET /api/tour/stream`, `POST /api/tour/plan`, `GET /api/tour/threads/{id}/state`, and `/ws/tour`).

**Tech Stack:** FastAPI, LangGraph, `langchain-core`, `langchain-groq`, `httpx`, `pydantic`, `sse-starlette`, vanilla HTML/CSS/JS SPA (existing tokens `--canvas`, `--sand-*`, `--terracotta-*`, `--sage-*`), pytest.

**Spec:** [docs/superpowers/specs/2026-12-19-autonomous-tour-swarm-design.md](../specs/2026-12-19-autonomous-tour-swarm-design.md)

## Global Constraints
- Zero new Python dependencies (`pyproject.toml`, `requirements.txt` untouched). Call Tavily/Open-Meteo/Wikivoyage/Wikipedia/Frankfurter over `httpx.AsyncClient(timeout=Timeout(8.0, connect=4.0))`.
- Do NOT touch `vercel.json` or `.vercelignore`.
- Total worst-case swarm runtime `<= 44s` (`triage <= 6s`, parallel specialists `<= 16s`, `planner <= 22s`, `critic < 0.1s`) — comfortably under Vercel's `60s` `maxDuration`.
- Fail closed, real data only: never invent hotels, ratings, prices, or URLs. Leave missing prices `null` (or source-backed verbatim `"Source est."` from Tavily cost-guide results). Return `phase="failed"` if neither stays nor experiences have verified real data, or if synthesis fails/times out.
- Preserve existing regression tests: `test_tour_parse_trip_query_extracts_clean_destinations`, `test_tour_ws_requires_token` (`close(code=4401)`), `test_static_hardening.py` (`msg.role` in `tour.js`, `marked.parse` only in `markdown.js`, SRI pins).
- All DOM rendering uses `escapeHtml` / `renderSafeMarkdown` / DOM APIs (`https://` only links). Zero raw HTML from LLM.
- `GET /api/tour/threads/{thread_id}/state` uses read-only `get_thread_owner` returning `404` for unknown or foreign threads.

## Tasks
1. **Task 1 — Schemas & Pure Helpers (`backend/app/tour_swarm/schemas.py`, `backend/app/schemas/tour.py`, `backend/app/tour_swarm/prompts.py`)**
   - Define typed Pydantic models (`TripConstraints`, `ClarificationField`, `ClarificationRequest`, `AgentTrace`, `WeatherDay`, `StayOption`, `ActivitySlot`, `ItineraryDay`, `BudgetLineItem`, `BudgetBreakdown`, `CriticAudit`, `TripPlan`, `TourSwarmResult`).
   - Extend `TourPlanRequest` (`constraints`, `skip_clarification`, `action`) and `TourPlanResponse` (`phase`, `clarification`, `trip_plan`, `agent_traces`, `thinking_trace`, `critic_audit`, `error_summary`, `constraints`) keeping existing required fields non-null.
   - Author concise, anti-hallucination prompts for `triage`, `planner`, and `refine`.
2. **Task 2 — Real-Data Tool Adapters with Fallback Chains (`backend/app/tour_swarm/tools.py`)**
   - `parse_trip_query_fallback(query)` preserving exact behavior of existing `parse_trip_query`.
   - Currency detector (`INR`/`USD`/`EUR`/`CHF`/`GBP`/`JPY`) + daily-cached Frankfurter FX helper (`5s` timeout, returns `None` on failure).
   - Safe `https://` URL normalizer & verbatim numeric/price extractor helper.
   - Weather chain: WeatherAPI (if key set) → Open-Meteo geocoding + forecast (handles >14-day window honestly) → deterministic seasonal note (`fallback`, `low`).
   - Stays chain: Airbnb MCP (ONLY non-Vercel + `ENABLE_AIRBNB_MCP` + `npx` present, `10s` timeout) → Tavily stays search → Wikivoyage `"Sleep"` section → `degraded`.
   - Experiences chain: Tavily concurrent attractions + dining queries → Wikipedia REST summary + Wikivoyage `"See"`/`"Eat"` → `degraded`.
   - Transit & Cost Guide chain: Tavily concurrent transit + daily budget guide queries → Open-Meteo geocoding + Wikivoyage `"Get in"`/`"Get around"`/`"Stay safe"` → `degraded`.
   - Every adapter returns `(evidence_payload, verified_urls, verified_text_corpus, trace)` cleanly isolated from exceptions.
3. **Task 3 — LangGraph Swarm Agents, Critic Grounding Audit, & Graph (`backend/app/tour_swarm/agents.py`, `backend/app/tour_swarm/graph.py`)**
   - `triage_node`: detects `new_trip`, `clarify_answer`, `refine`; calls Groq LLM with `6s` timeout (regex fallback on error/timeout); pauses with `ClarificationRequest` when destination missing/ambiguous or `2+` core fields missing (unless `skip_clarification`, `clarify_submit`, or complete query).
   - 4 parallel specialists (`weather`, `stays`, `experiences`, `transit`) running concurrently under `16s` wall-clock cap with `return_exceptions=True`; skips unchanged specialists on `refine`.
   - `planner_node`: **fail-closed gate** if both stays and experiences are empty/degraded (LLM skipped -> `phase="failed"`). Parses strict JSON (strips `<think>` into `thinking_trace` + markdown fences). On LLM error/bad JSON/timeout -> `phase="failed"` with raw verified sources. Generates deterministic `markdown_export` from `TripPlan` so Markdown matches dashboard 1:1.
   - `critic_node`: strips unverified URLs (`urls_removed`), clears prices not matched verbatim in `verified_text_corpus` (`unverified_prices_removed`), drops ungrounded `StayOption` names (`ungrounded_items_removed`), swaps/flags `is_outdoor` slots on `rain_alert=True`, checks lodging cap vs `budget_max_per_night * duration_days` and grand total vs `total_trip_budget` (same-currency only / FX-converted), returns `phase="failed"` if post-audit verified items drop to zero.
   - `build_tour_swarm_graph(checkpointer)` + `run_tour_swarm_events(...)` yielding typed SSE/WS events (`status`, `agent_state`, `thinking`, `tool_call`, `tool_result`, `clarification`, `done`, `error`) + Langfuse callback hook when configured.
4. **Task 4 — Thin FastAPI Router (`backend/app/api/endpoints/tour.py`)**
   - Keep `parse_trip_query` re-export and `/ws/tour` `4401` auth check.
   - Add `POST /api/tour/stream`, keep `GET /api/tour/stream` & `POST /api/tour/plan` backwards-compatible, accept empty `query` on `clarify_submit` / `skip_clarification` (synthesizing summary message saved in chat history).
   - Add `GET /api/tour/threads/{thread_id}/state` using read-only `db_manager.get_thread_owner` returning `404` for unknown/foreign threads.
   - Add per-user rate limit (`12` per `300s`) on `/plan` and `/stream`.
5. **Task 5 — Editorial UI & Streaming Client (`frontend/js/api.js`, `frontend/index.html`, `frontend/css/style.css`, `frontend/js/tour.js`)**
   - `streamTourSwarm(payload, callbacks)` in `api.js` using `fetch` `POST /api/tour/stream` + incremental SSE parser + REST fallback.
   - Hero prompt cards including 1 vague prompt (*"Plan a surprise 4-day getaway somewhere warm"*) to showcase clarification immediately.
   - Inline Clarification Card (chips, steppers, date inputs, budget tier, optional lodging cap / total budget, dietary/notes, **"Build My Trip"** + **"Skip & use smart defaults"**).
   - Live Swarm Control Strip (4 specialist lanes + Planner + Critic, live timers, `ok`/`fallback`/`degraded` badges).
   - Collapsible **Agent Thinking & Tool Trace** drawer (reasoning, tool calls, fallback reasons, Critic audit actions).
   - Rich Editorial Trip Dashboard (header band + Critic Audit Pill, Weather Strip, Stays Grid with verified links & honest missing-rate badges, Source-Backed Budget Panel, Tabbed Day-by-Day Timeline, checkable Packing List persisted in `localStorage`, Verified Citations, Follow-up Refinement Chips, Copy/Download `.md`).
   - Honest Failure Card (`phase="failed"`) listing failed tools, any raw verified sources retrieved, and **Retry / Adjust Inputs** controls.
   - Thread reload restores full history as Markdown and hydrates only the **latest** assistant turn from `GET /api/tour/threads/{id}/state` (falling back gracefully to Markdown on `404`).
6. **Task 6 — Comprehensive Tests, Headless Chromium Verification & Fresh Security Review**
   - `backend/tests/test_tour_swarm.py` covering triage, clarification, skip defaults, refine, all 4 tool fallback chains (mocked httpx, `VERCEL=1` skipping MCP, >14-day weather), FX conversion & failure skip, planner fail-closed gates, Critic URL/price/grounding/rain/budget checks, `POST /stream`, `GET /threads/{id}/state` 404 IDOR, empty-query `clarify_submit`, rate limit, and zero-exception isolation.
   - Run full pytest suite + `node --check` + `compileall`.
   - Real headless Chromium verification of clarification card, swarm lanes, thinking trace, dashboard tabs, packing checkbox, failure card, XSS escaping, and warm sand/terracotta/sage visual polish (plus screenshot inspection!).
   - Dispatch fresh read-only reviewer subagent before finishing.
