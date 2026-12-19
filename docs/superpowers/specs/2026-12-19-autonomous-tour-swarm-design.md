# Autonomous Tour Planner Swarm Design

## Intent & Why
Transform the Autonomous Tour Planner from a fixed 3-node graph (`weatherAgent`, `airbnbAgent`, `tourAgent`) with a silent regex fallback into a production-grade, Vercel-safe multi-agent swarm that asks clarifying questions when inputs are ambiguous, shows its reasoning and tool fallbacks transparently, prevents hallucinated links and bad itineraries via a Critic pass, and presents everything in an editorial UI matching this portfolio's warm sand, canvas, terracotta, and sage theme.

## Goals
- Replace silent guessing (e.g., defaulting vague prompts to `"Munnar"` / 3 days) with a **Concierge Triage / Clarifier** that emits an interactive **inline clarification card** when essential trip details are missing or ambiguous, plus a *"Skip & use smart defaults"* path.
- Run **4 specialist agents in parallel** (`Weather & Climate`, `Stays & Neighborhoods`, `Experiences & Dining`, `Transit & Logistics`) with explicit, honest **tool fallback chains** that actually work on Vercel Serverless (using the already-configured `TAVILY_API_KEY`, Open-Meteo, and Wikipedia/Wikivoyage free APIs).
- Add a **Synthesis Planner** that emits a structured JSON trip plan (stays, weather strip, day-by-day timeline, budget breakdown, interactive packing checklist, verified citations) plus a Markdown export string.
- Add a **Deterministic Critic / Verifier** pass that checks weather-activity conflicts, budget math, day completeness, fallback disclosure, and strips any URL not returned verbatim by a real tool.
- Support **follow-up refinements** in the same thread (*"make it cheaper"*, *"swap Day 2 afternoon indoors"*, *"vegetarian only"*) without forcing redundant re-triage.
- Stream live **specialist lane status, thinking trace summaries, tool calls/fallbacks, and timing** into a warm editorial UI strictly matching existing CSS tokens (`--canvas`, `--sand-*`, `--terracotta-*`, `--sage-*`, serif headings, mono badges).
- Stay comfortably inside Vercel's `60s` serverless limit (`maxDuration: 60`) with zero new Python dependencies.

## Non-Goals
- Booking hotels/flights, processing payments, or storing traveler passport/payment data.
- Adding third-party frontend frameworks or new CDN scripts (must keep `test_static_hardening.py` SRI rules green).
- Replacing the shared `chat.py` history endpoints or altering the Harry Potter agent.
- Holding open serverless connections while the user fills out the clarification card (pause/resume is stateless via saved thread state).
- Running Node `npx` Airbnb MCP inside Vercel Serverless (explicitly skipped when `VERCEL` is set or `npx` is unavailable, so cold starts don't waste seconds failing).

## Anti-Goals
- **Fail closed, never hallucinate:** If live sources fail or return insufficient verified data, fail honestly (`phase="failed"` with retry controls and exact tool failure reasons) rather than inventing an itinerary, hotel, rating, price, or URL.
- **Strict tool-backed prices only:** Leave any stay, food, activity, or transit cost `null` unless extracted verbatim from a verified tool response. Never show LLM-guessed ballpark numbers or fake budget bars.
- Never silently swallow tool failures; always surface which tool answered, which fallback ran, and what could not be verified.
- Never exceed Vercel's `60s` `maxDuration` or hang waiting on an unreachable upstream tool.
- Never emit raw HTML from LLM output into the DOM (all Markdown goes through `renderSafeMarkdown` in `frontend/js/markdown.js`; structured card fields use `escapeHtml` / `textContent`).
- Never break existing regression tests (`test_tour_parse_trip_query_extracts_clean_destinations`, `test_tour_ws_requires_token` closing `4401`, `test_static_hardening.py` checking `msg.role` in `tour.js` and `marked.parse` only in `markdown.js`).

## Constraints
- **Existing stack & zero new Python deps:** FastAPI, LangGraph, `langchain-core`, `langchain-groq`, `httpx>=0.27.0`, `requests`, `pydantic>=2.9.0`, `sse-starlette`. Call Tavily over `httpx` directly (`POST https://api.tavily.com/search`) rather than adding `tavily-python`.
- **Available live env vars in Vercel Production:** `GROQ_API_KEY`, `TAVILY_API_KEY`, `LANGFUSE_*`, `DATABASE_URL` / Neon Postgres. `WEATHER_API_KEY` and `OPENROUTER_API_KEY` are currently unset in prod (must remain optional).
- **Vercel timeout:** `vercel.json` `maxDuration: 60`. Total worst-case swarm budget capped at `44s` (`triage <= 6s`, parallel specialists `<= 16s`, `planner <= 22s`, `critic < 0.1s`).
- **Deployment files:** Do not modify `.vercelignore` or `vercel.json` CSP/excludeFiles.
- **Auth & ownership:** Every `/api/tour/*` endpoint requires `get_current_active_user` (or WS `validate_token_and_get_user` + `close(code=4401)`) and checks `db_manager.ensure_thread_access(thread_id, user.id)`.
- **Observability:** Emit Langfuse callback config when `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are configured (graceful no-op otherwise) — my call to keep it optional/zero-crash.

## Approaches Considered
1. **LangGraph Hub-and-Spoke Swarm with Stateless Checkpointed Clarification & Deterministic Critic (Picked)**
   - Clean module split (`backend/app/tour_swarm/`), bounded parallel fan-out, honest tool fallbacks, zero open connections during human-in-the-loop pause, deterministic Critic verification, and structured editorial trip dashboard.
   - Tradeoff: Slightly larger modular surface and structured JSON contract, well within scope for a project.
2. **Unbounded ReAct Supervisor Loop** — Rejected: sequential LLM round-trips routinely blow past Vercel's `60s` cap and Groq rate limits, with unpredictable UI states.
3. **Minimal patch to existing 3-node graph** — Rejected: misses clarification pause/resume, dining/transit/budget specialists, Critic audit, and rich trip UI.

## Architecture & Module Layout
Create `backend/app/tour_swarm/` (keeping [backend/app/api/endpoints/tour.py](file:///home/sushovan/sushovan/STUDY/Streamlit-AI-Portfolio/backend/app/api/endpoints/tour.py) as a thin router that re-exports `parse_trip_query` and preserves `/plan`, `/stream`, and `/ws/tour`):
- `backend/app/tour_swarm/schemas.py` — Pydantic models for `TripConstraints`, `ClarificationField`, `ClarificationRequest`, `AgentTrace`, `WeatherDay`, `StayOption`, `ActivitySlot`, `ItineraryDay`, `BudgetBreakdown`, `CriticAudit`, `TripPlan`, and `TourSwarmResult`.
- `backend/app/tour_swarm/tools.py` — Async HTTPS tool adapters with explicit timeouts, verified URL capture, and fallback chains (Open-Meteo, WeatherAPI, Tavily, Wikipedia/Wikivoyage REST, optional Airbnb MCP when non-Vercel and `npx` exists).
- `backend/app/tour_swarm/prompts.py` — Concise system prompts for `triage`, `planner`, and `refine` modes (strict JSON output contracts + anti-hallucination rules).
- `backend/app/tour_swarm/agents.py` — Node implementations: `triage_node`, `weather_specialist`, `stays_specialist`, `experiences_specialist`, `transit_specialist`, `planner_node`, `critic_node`.
- `backend/app/tour_swarm/graph.py` — LangGraph `StateGraph` wiring (START -> `triage` -> conditional: END with `needs_clarification` OR fan-out to 4 parallel specialists -> `planner` -> `critic` -> END; plus `refine` branch skipping unchanged specialists).

## Detailed Design

### 1. Data & State Contracts (`schemas.py`)
**`TripConstraints`:**
- `destination: Optional[str]`
- `origin: Optional[str]`
- `checkin: Optional[str]` (YYYY-MM-DD)
- `checkout: Optional[str]` (YYYY-MM-DD)
- `duration_days: Optional[int]` (1..14)
- `adults: Optional[int]` (1..12)
- `children: int = 0`
- `budget_tier: Optional[Literal["budget", "mid", "luxury"]]`
- `budget_max_per_night: Optional[float]` (lodging cap per night, compared only against primary/median verified stay price)
- `total_trip_budget: Optional[float]` (optional whole-trip cap, compared only when all needed categories have verified prices in matching currency)
- `currency: Optional[str]` (detected from explicit user mention such as `₹`/`INR`, `$`/`USD`, `€`/`EUR`, `CHF`, `£`/`GBP`, `¥`/`JPY`; defaults to `INR` for Indian destinations and `USD` otherwise)
- `interests: list[str]` (e.g., `["beach", "food", "culture", "nature", "nightlife", "adventure", "wellness", "family"]`)
- `pace: Optional[Literal["relaxed", "balanced", "packed"]]`
- `dietary: Optional[str]`
- `constraints_notes: Optional[str]`

`StayOption` includes `is_primary: bool = False`, `price_per_night: Optional[float] = None`, `price_currency: Optional[str] = None`, `price_source_url: Optional[str] = None` (only populated when the price appears verbatim in a verified tool snippet).

Multi-currency conversion (builder call): use free no-key `https://api.frankfurter.app/latest` (`5s` timeout, daily in-memory cache) to normalize mismatched verified currencies when possible; if FX fails, preserve each item's original snippet currency and skip cross-currency `over_budget` math honestly.

**Intent classification in `triage`:**
- `new_trip` — fresh trip request.
- `clarify_answer` — user submitted the inline clarification card (merges submitted `constraints` directly and skips re-asking).
- `refine` — existing `trip_plan` present in thread and user asks a tweak (e.g., *"cheaper"*, *"more food"*, *"indoor swap for Day 2"*, *"vegetarian"*). Determines `refresh_specialists: list[str]` (often empty `[]` for pure re-scheduling or budget tweaks, giving `<10s` refinement latency; e.g. `["stays"]` for *"find cheaper stays"*, `["experiences"]` for *"more vegetarian restaurants"*).

**When `triage` asks vs proceeds (`needs_clarification`):**
- Always proceeds immediately if `skip_clarification=True` OR `action="clarify_submit"` OR all essential fields are present (`destination` + (`duration_days` or `checkin`/`checkout`) + (`budget_tier` or `budget_max_per_night`)).
- Asks when **destination is missing/ambiguous** (e.g., *"plan a trip"*, *"somewhere warm for 4 days"*, *"mountains near Bangalore"* -> suggests 3–4 concrete destination chips!) OR **2+ of {dates/duration, travelers, budget_tier, interests/pace} are missing** on a `new_trip`.
- Wait — **my call:** if a user gives destination + duration + at least one of {budget, guests, vibe} (like the existing hero prompt *"Find beachfront Airbnb in Goa under ₹5000/night"* or *"5 days scenic Switzerland itinerary"*), fill sensible defaults (`adults=2`, `tomorrow`) and **proceed directly** without nagging! Only pause when genuinely unclear.
- `ClarificationRequest` contains: `headline`, `thinking_note` (1–2 sentences explaining what was understood and what is missing), `fields[]` (each with `key`, `label`, `type` in `text|single_select|multi_select|date_range|stepper|number`, `options[]`, `default`, `required`), and `smart_defaults: dict` (shown as preview on *"Skip & use smart defaults"*).

### 2. Specialist Tool Fallback Chains (`tools.py`)
All external HTTP calls run via `httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0))` (per-call, event-loop safe for Vercel/pytest) and append every returned `https://` URL to `verified_urls: list[str]`. Every specialist produces an `AgentTrace` (`agent`, `display_name`, `status` in `ok|fallback|degraded|skipped`, `primary_tool`, `tool_used`, `fallback_reason`, `latency_ms`, `thinking_summary`, `confidence` in `high|medium|low`, `item_count`).

1. **Weather & Climate (`weather_specialist`):**
   - Primary: WeatherAPI (only if `settings.WEATHER_API_KEY` is set) -> Fallback 1: Open-Meteo Geocoding + Forecast (`https://geocoding-api.open-meteo.com`, `https://api.open-meteo.com`) -> Fallback 2: deterministic hemisphere/month seasonal climate note (`status="fallback"`, `confidence="low"`).
   - Flags `rain_alert=True` on days where `precipitation_probability_max >= 55%` (consumed by Critic!).
   - Also parses YYYY-MM-DD `checkin`..`checkout`: if trip is >14 days out (beyond live forecast horizon), uses Open-Meteo nearest summary / seasonal climate note and transparently marks `status="fallback"`, `fallback_reason="Trip dates exceed 14-day live forecast window"`.
2. **Stays & Neighborhoods (`stays_specialist`):**
   - Primary: Airbnb MCP (`get_airbnb_tools()`) — **ONLY** when `not os.getenv("VERCEL")` and `ENABLE_AIRBNB_MCP` is truthy and `shutil.which("npx")` exists, timeout `10s`. Otherwise skips immediately with `fallback_reason="Serverless runtime: MCP stdio unavailable"`.
   - Fallback 1: **Tavily** search (`https://api.tavily.com/search`) targeting stays/Airbnb/boutique hotels matching destination + budget tier + vibe (extracts real `title`, `url`, snippet, and any explicit currency price hint only if present in the snippet; never invents prices).
   - Fallback 2: **Wikivoyage MediaWiki API** (`https://en.wikivoyage.org/w/api.php`, free, no key) `"Sleep"` / neighborhood overview (`status="fallback"`, clearly marked *"Neighborhood guide — live rates unavailable"*).
   - Fallback 3: Honest degraded note (`status="degraded"`, `stays=[]`).
3. **Experiences & Dining (`experiences_specialist`):**
   - Primary: **Tavily** search (2 concurrent queries: top attractions/hidden gems matching `interests`, and dining matching `dietary`/local specialties).
   - Fallback 1: **Wikipedia REST summary + Wikivoyage API** (`https://en.wikipedia.org/api/rest_v1/page/summary/...` + Wikivoyage `"See"`/`"Eat"`, free, no key).
   - Fallback 2: Honest degraded note (`status="degraded"`).
4. **Transit & Logistics (`transit_specialist`):**
   - Runs **2 concurrent Tavily searches**: (a) transit/getting-around/rail passes/airport transfer/local tips (and origin→destination route when `origin` is provided), and (b) **real sourced daily budget guide** (e.g., `"<destination> daily budget food local transport cost"`) so any `food` / `activities` / `transit` cost estimate shown in the Budget Breakdown comes **verbatim from a fetched real web source** with its URL (clearly labeled `"Source est."`), never guessed by the LLM!
   - Fallback 1: Open-Meteo geocoding coordinates + Wikivoyage `"Get in"` / `"Get around"` / `"Stay safe"` notes (free, no key).
   - Fallback 2: Honest degraded note (`status="degraded"`).

### 3. Planner & Deterministic Critic (`agents.py`)
- **`planner_node`:**
  - **Fail-closed gate BEFORE synthesis:** If neither `stays` nor `experiences` returned verified live/API evidence (both `degraded`/empty), **skip the LLM completely** and return `phase="failed"` with exact per-tool failure reasons and a Retry suggestion. Never generate an itinerary from model memory alone!
  - Invokes Groq (`get_llm(temperature=0.1, max_tokens=4096)`) with compact summarized specialist evidence asking for strict JSON matching `TripPlan` schema (plus a concise `thinking_summary` explaining tradeoffs chosen). Instructs the model explicitly to leave unverified prices, ratings, hours, and addresses `null` rather than guessing.
  - Parses JSON robustly (strips code fences / `<think>...</think>` wrappers, extracts reasoning inside `<think>` as part of `thinking_trace`). If JSON parsing or LLM call fails/times out, **do NOT emit a guessed plan** — return `phase="failed"` with the verified raw specialist links/weather (clearly labeled *"Synthesis failed — raw verified sources below"*) or an honest retry card!
  - Renders `markdown_export` deterministically from the finalized `TripPlan` (guarantees Markdown export matches the structured dashboard 1:1 — zero drift and no second LLM call!).
- **`critic_node` (pure Python, `<10ms`, deterministic, fail-closed):**
  - **URL verification:** Checks every `url` in `stays[]`, `days[].slots[].url`, and `source_citations[]` against `verified_urls`. Removes any non-verified URL and increments `urls_removed`.
  - **Price & grounding verification:** Clears any `price_per_night` / `estimated_cost` whose numeric value cannot be matched verbatim against the fetched tool text for that source (`unverified_prices_removed`), and drops/flags any `StayOption` whose name does not appear in the fetched stays/Wikivoyage evidence (`ungrounded_items_removed`).
  - **Weather-conflict check:** For any day marked `rain_alert=True`, flags outdoor slots (`is_outdoor=True`); if a verified indoor alternative exists in `slot.indoor_alternative`, swaps it automatically and logs the adjustment in `critic_audit.adjustments[]`; otherwise adds a rain-warning badge.
  - **Strict budget math check:** Uses only surviving verified tool-backed amounts (converting via cached Frankfurter FX if currencies differ; skipping comparison if FX unavailable). Compares `primary` (or median priced) stay × `duration_days` against `budget_max_per_night * duration_days` (lodging cap), and compares verified grand total against `total_trip_budget` **only** when `total_trip_budget` is set and all categories are verified.
  - **Completeness & fail-closed gate:** Ensures days align with `checkin`..`checkout`, leaves missing categories honestly marked `"Unverified — live source unavailable"` (never padding with fictional activities!), records `fallbacks_used: list[str]`, and returns `phase="failed"` if post-audit verified items drop below minimum (0 verified stays AND 0 verified experiences/slots). Computes overall `confidence` (`high`, `medium`, `low`).

### 4. API & Persistence Contract (`endpoints/tour.py`, `schemas/tour.py`)
Keep existing routes backwards-compatible:
- `POST /api/tour/plan` (authed) — accepts `TourPlanRequest` (extended with optional `constraints`, `skip_clarification`, `action`; allows empty `query` when `action="clarify_submit"` or `skip_clarification=True`, synthesizing a human-readable user summary for chat history), returns `TourPlanResponse` (extended with optional `phase` in `plan|needs_clarification|failed`, `clarification`, `trip_plan`, `agent_traces`, `thinking_trace`, `critic_audit`, `error_summary`). On `needs_clarification` or `failed`, existing required fields remain non-null with honest empty/zero values (`destination=""`, `duration_days=0`, `checkin=""`, `checkout=""`, `itinerary_markdown=<headline or failure message>`, `airbnb_status="awaiting_clarification" | "failed"`) — never a guessed destination.
- `GET /api/tour/stream` (authed) — kept for backwards compatibility; streams SSE events using the same swarm generator.
- `POST /api/tour/stream` (authed, **new primary UI endpoint**) — accepts JSON `TourPlanRequest` and returns `EventSourceResponse` with typed events:
  - `status` (`{node, message, elapsed}`)
  - `agent_state` (`{agent, display_name, status, primary_tool, tool_used, fallback_reason, latency_ms, thinking_summary, confidence}`)
  - `thinking` (`{agent, text}`) — concise visible reasoning steps
  - `tool_call` / `tool_result` (existing format, with `is_fallback` flag)
  - `clarification` (`ClarificationRequest` payload)
  - `done` (`{phase, content, full_text, trip_plan, clarification, agent_traces, thinking_trace, critic_audit, constraints, error_summary, elapsed, thread_id}`)
  - `error` (`{message, node}`)
- `GET /api/tour/threads/{thread_id}/state` (authed, **read-only** `db_manager.get_thread_owner(thread_id)` returning **`404`** for both unknown and foreign threads — matching `chat.py`'s IDOR convention and never claiming unclaimed IDs on GET) — returns latest persisted `phase`, `constraints`, `clarification`, `trip_plan`, `agent_traces`, `thinking_trace`, `critic_audit`.
- `/ws/tour` (authed, keeps `close(code=4401)`) — runs the same `run_tour_swarm` stream events over WebSocket.
- **Persistence:** Stores every turn (including synthesized clarification summaries) in `db_manager.get_chat_history(thread_id)` as plain Markdown so `GET /api/chat/threads/{id}/history` stays untouched, while the latest structured state lives in the LangGraph checkpointer (`AsyncPostgresSaver` in prod, `MemorySaver` in tests/local). On thread reload in `tour.js`, prior turns render as Markdown and **only the latest assistant turn** renders as the interactive Trip Dashboard, Clarification Card, or Honest Failure Card.
- **Thread-state restore safety:** My call — if the checkpointer was cold/pruned in Postgres and `GET /api/tour/threads/{id}/state` returns `404`, `tour.js` gracefully falls back to rendering the Markdown history via `GET /api/chat/threads/{id}/history` (zero broken chats!).

### 5. Editorial UI & UX (`frontend/index.html`, `frontend/js/tour.js`, `frontend/js/api.js`, `frontend/css/style.css`)
Strictly using existing tokens (`--canvas`, `--sand-50..900`, `--terracotta-50..700`, `--sage-50..700`, `serif-heading`, `--st-font-mono`, `--st-radius*`):
1. **Inline Clarification Card** (`.tour-clarify-card`): Warm `--sand-50` card with terracotta left border, brief *"Thinking"* note explaining what was understood, interactive pill chips (`budget`/`mid`/`luxury`, interests, pace, destination suggestions), date range + guests steppers, optional dietary/notes input, primary **"Build My Trip"** button, and ghost **"Skip & use smart defaults"** button.
2. **Live Swarm Control Strip** (`.tour-swarm-strip`): 4 compact specialist lane pills (`Weather`, `Stays`, `Experiences`, `Transit`) + `Planner` + `Critic`, updating live in place: spinner while running, sage badge on `ok`, amber/terracotta badge on `fallback` (with hover/subtitle reason like *"Tavily fallback"* or *"Open-Meteo"*), live latency (`1.8s`), and verified count.
3. **Collapsible "Agent Thinking & Tool Trace" Drawer** (`.tour-trace-drawer`): Collapsed cleanly once done (expandable anytime), showing concise reasoning per agent, tool queries & fallback reasons, and Critic audit log (including any rain swaps or removed unverified URLs).
4. **Rich Editorial Trip Dashboard** (`.tour-dashboard`) rendered inside the assistant message:
   - **Header Band:** Destination serif title, dates, travelers, budget tier, confidence pill, and **Critic Audit Pill** (*"✓ Verified • Rain-safe • 0 unverified links"* or honest warning badge).
   - **Weather Strip:** Day cards with icon, high/low °C, rain %, and alert badge (plus seasonal/fallback note when applicable).
   - **Stays Cards Grid:** Verified source badge + link (`safeExternalLink` / `https://` only), price hint *only when verified*, neighborhood summary, fallback disclaimer when showing neighborhood guide.
   - **Budget Breakdown Bar:** Renders **only** verified tool-backed price categories (labeled with their source link/currency). When live tools return no verified prices, displays an honest *"No verified prices returned by live sources — use the stay/source links to check current rates"* panel instead of guessed numbers.
   - **Honest Failure Card** (`.tour-failure-card`, when `phase="failed"`): Clearly shows which live sources failed and why, displays any partial raw verified links/weather if retrieved, and offers **Retry** + **Adjust Inputs** buttons (never shows a fabricated itinerary!).
   - **Interactive Day-by-Day Timeline:** Day selector tabs (`Day 1`, `Day 2`, ...), Morning / Afternoon / Evening slots with icon, neighborhood, duration, estimated cost, indoor/outdoor + rain-swap badge, and transport tip.
   - **Packing Checklist & Tips:** Interactive checkboxes (persisted per thread in `localStorage`) + local transit/safety notes + verified source citations strip.
   - **Action & Refinement Chips:** *"Make it cheaper"*, *"Swap rainy outdoor plans"*, *"More food & hidden gems"*, *"Vegetarian focus"*, *"Copy Markdown"*, *"Download .md"*.
5. **Hero Quick Prompts:** Keep 4 warm prompt cards, adding one intentionally vague prompt (*"Plan a surprise 4-day getaway somewhere warm"*) so visitors can immediately experience the **inline clarification card** on click!
6. **Streaming transport:** Add `streamTourSwarm(payload, callbacks)` in `frontend/js/api.js` using `fetch` `POST /api/tour/stream` + incremental SSE parser (`ReadableStream` + `AbortController`) with automatic fallback to `POST /api/tour/plan` if streaming errors/times out — leaving existing `streamAgent("harry", ...)` untouched!

### 6. Security & Reliability Guardrails
- `safeExternalLink` / `https://` URL validation before rendering any link in cards; `escapeHtml` on every dynamic field; `renderSafeMarkdown` for Markdown fallback/history.
- `session_id` ownership verified on `/plan`, `/stream`, `/threads/{id}/state`, and `/ws/tour`.
- Per-user rate limit on `/api/tour/plan` and `/api/tour/stream` (`max_attempts=12, window_seconds=300.0`) to protect Groq/Tavily quota — my call.
- Zero secrets or raw tracebacks leaked in SSE error events or frontend messages.
- All tool failures isolated per specialist (`return_exceptions=True` + individual timeouts).

### 7. Testing Strategy
- Unit tests (`backend/tests/test_tour_swarm.py`):
  - `triage`: vague query triggers `needs_clarification` with smart defaults; complete query skips straight to swarm; `skip_clarification=True` skips; `clarify_submit` merges constraints; `refine` skips unaffected specialists; LLM failure falls back to regex `parse_trip_query`.
  - Tool fallback chains (mocked `httpx`): WeatherAPI→Open-Meteo→seasonal (incl. >14-day window); Airbnb MCP skipped when `VERCEL=1`→Tavily→Wikivoyage→degraded; Experiences Tavily→Wikipedia/Wikivoyage→degraded; Transit Tavily→Wikivoyage→degraded.
  - Planner: structured JSON parsing (with `<think>` tags + markdown fences); fail-closed when both stays and experiences are empty/degraded (LLM not even called!); malformed JSON/timeout returns `phase="failed"` with raw verified sources (never a fictional itinerary!); `markdown_export` matches structured plan.
  - Critic: strips hallucinated URLs not in `verified_urls`; clears unverified prices not present verbatim in tool text; drops ungrounded `StayOption` names; swaps/flags outdoor slots on `rain_alert=True`; separates lodging-cap check from `total_trip_budget` check and skips cross-currency math when FX unavailable; returns `phase="failed"` if post-audit verified items drop to zero.
  - API/SSE/State: `POST /api/tour/stream` emits typed events in order; `GET /api/tour/threads/{id}/state` uses read-only `get_thread_owner` returning `404` for unknown/foreign threads; `POST /api/tour/plan` keeps required fields non-null on `needs_clarification`/`failed` with honest empty/zero values and accepts empty `query` on `clarify_submit`/`skip_clarification`; rate limit works.
- Existing regressions: `test_sprint1_security.py`, `test_static_hardening.py`, `test_oauth_auth.py`, `test_session_stability.py`, `test_stock_scan_timeout.py` all stay green.
- Frontend verification: `node --check frontend/js/tour.js frontend/js/api.js` + headless Chromium smoke test verifying clarification card render/submit, skip-defaults flow, swarm strip + collapsible thinking trace, structured dashboard (tabs, packing checkbox, Critic pill, Copy/Export), zero XSS on malicious tool output, and mobile/desktop responsiveness in the warm sand/terracotta/sage theme.

## Left to the Builder
- Exact prompt phrasing and chip emoji selection.
- Exact CSS spacing/grid breakpoints within the existing `--canvas`/`--sand-*`/`--terracotta-*`/`--sage-*` tokens.
- Exact SVG/icon details and minor toast copy.
- How `backend/app/tour_swarm/graph.py` decomposes helper functions internally as long as the state, API, and test contracts above are met.
