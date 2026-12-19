"""Multi-agent nodes for the Autonomous Tour Planner Swarm."""

import asyncio
import datetime
import json
import logging
import math
import re
import statistics
import time
from typing import Any, Dict, List, Optional, Tuple

from langchain_core.messages import HumanMessage, SystemMessage

from backend.app.config import settings
from backend.app.core.llm import get_llm
from backend.app.tour_swarm.prompts import PLANNER_SYSTEM_PROMPT, TRIAGE_SYSTEM_PROMPT
from backend.app.tour_swarm.schemas import (
    ActivitySlot,
    AgentTrace,
    BudgetBreakdown,
    BudgetLineItem,
    ClarificationField,
    ClarificationOption,
    ClarificationRequest,
    CriticAudit,
    FailureInfo,
    ItineraryDay,
    SourceCitation,
    StayOption,
    TripConstraints,
    TripPlan,
    WeatherDay,
)
from backend.app.tour_swarm.tools import (
    convert_currency,
    detect_currency,
    detect_destination_strict,
    extract_adults,
    extract_budget_cap_per_night,
    extract_budget_tier,
    extract_interests,
    extract_pace,
    extract_verified_prices,
    fetch_experiences_evidence,
    fetch_stays_evidence,
    fetch_transit_and_budget_evidence,
    fetch_weather_evidence,
    normalize_verified_url,
    parse_trip_query_fallback,
)

logger = logging.getLogger(__name__)

_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_STOP_NAME_WORDS = {
    "hotel", "resort", "villa", "hostel", "apartment", "airbnb", "stay", "stays",
    "boutique", "beach", "suite", "suites", "house", "home", "guest", "lodge",
    "inn", "rooms", "room", "best", "guide", "wikivoyage", "neighborhoods",
    "north", "south", "east", "west", "central", "city", "town", "area", "near",
    "old", "new", "view", "grand", "royal", "luxury", "budget", "trip", "tour",
}

_LANE_LABELS = {
    "weather": "Weather & Climate",
    "stays": "Stays & Neighborhoods",
    "experiences": "Experiences & Dining",
    "transit": "Transit & Cost Guide",
}


def _remaining_budget(deadline_ts: Optional[float], cap_s: float, floor_s: float = 0.2) -> float:
    if deadline_ts is None:
        return cap_s
    rem = deadline_ts - time.monotonic()
    return max(floor_s, min(cap_s, rem))


def _is_num(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def _safe_int(val: Any, default: int) -> int:
    if isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default

_DEFAULT_INTEREST_OPTIONS = [
    ClarificationOption(label="🏖️ Beach & Coast", value="beach"),
    ClarificationOption(label="🍜 Food & Cafes", value="food"),
    ClarificationOption(label="🏛️ Culture & Heritage", value="culture"),
    ClarificationOption(label="🌿 Nature & Hills", value="nature"),
    ClarificationOption(label="🥾 Adventure", value="adventure"),
    ClarificationOption(label="🧘 Wellness", value="wellness"),
    ClarificationOption(label="🌃 Nightlife", value="nightlife"),
    ClarificationOption(label="👨‍👩‍👧 Family", value="family"),
]


def extract_json_and_think(raw: str) -> Tuple[Optional[Dict[str, Any]], str]:
    """Extracts optional <think> reasoning and the first valid JSON object from LLM text."""
    if not raw:
        return None, ""
    think_parts = [m.strip() for m in _THINK_RE.findall(raw) if m.strip()]
    cleaned = _THINK_RE.sub("", raw).strip()

    candidates = [cleaned]
    for fmatch in _FENCE_RE.findall(cleaned):
        candidates.insert(0, fmatch.strip())

    for cand in candidates:
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed, "\n".join(think_parts)
        except ValueError:
            pass
        start = cand.find("{")
        if start == -1:
            continue
        depth = 0
        in_str = False
        esc = False
        for i in range(start, len(cand)):
            ch = cand[i]
            if esc:
                esc = False
                continue
            if ch == "\\" and in_str:
                esc = True
                continue
            if ch == '"':
                in_str = not in_str
                continue
            if in_str:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    try:
                        parsed = json.loads(cand[start : i + 1])
                        if isinstance(parsed, dict):
                            return parsed, "\n".join(think_parts)
                    except ValueError:
                        break
    return None, "\n".join(think_parts)


def _normalize_dates(constraints: TripConstraints, prefer_duration: bool = False) -> TripConstraints:
    today = datetime.date.today()
    ci = None
    if constraints.checkin:
        try:
            ci = datetime.date.fromisoformat(constraints.checkin)
        except ValueError:
            ci = None
    if ci is None:
        ci = today + datetime.timedelta(days=1)

    dur = constraints.duration_days
    if constraints.checkout and not (prefer_duration and dur is not None):
        try:
            co = datetime.date.fromisoformat(constraints.checkout)
            if co > ci:
                dur = max(1, min(14, (co - ci).days))
        except ValueError:
            pass
    if dur is None:
        dur = 3
    dur = max(1, min(14, _safe_int(dur, 3)))
    co = ci + datetime.timedelta(days=dur)

    updates: Dict[str, Any] = {
        "checkin": ci.isoformat(),
        "checkout": co.isoformat(),
        "duration_days": dur,
        "adults": constraints.adults or 2,
        "currency": constraints.currency or detect_currency("", constraints.destination),
    }
    return constraints.model_copy(update=updates)


def _default_destination_suggestions(query: str) -> List[str]:
    q = (query or "").lower()
    if any(k in q for k in ("warm", "beach", "sun", "tropical", "coast")):
        return ["Goa", "Varkala", "Phuket", "Bali"]
    if any(k in q for k in ("mountain", "hill", "snow", "cold", "trek")):
        return ["Manali", "Munnar", "Darjeeling", "Interlaken"]
    if any(k in q for k in ("culture", "food", "history", "city")):
        return ["Jaipur", "Tokyo", "Istanbul", "Lisbon"]
    return ["Goa", "Jaipur", "Tokyo", "Manali"]


def _build_clarification_request(
    query: str,
    extracted: TripConstraints,
    dest_suggestions: List[str],
    thinking_note: str,
) -> ClarificationRequest:
    today = datetime.date.today()
    default_ci = extracted.checkin or (today + datetime.timedelta(days=1)).isoformat()
    default_dur = extracted.duration_days or 4
    default_adults = extracted.adults or 2
    default_tier = extracted.budget_tier or "mid"
    default_pace = extracted.pace or "balanced"
    default_interests = extracted.interests or ["culture", "food"]

    fields: List[ClarificationField] = []
    if not extracted.destination:
        sugs = dest_suggestions or _default_destination_suggestions(query)
        fields.append(
            ClarificationField(
                key="destination",
                label="Where would you like to go?",
                type="single_select",
                options=[ClarificationOption(label=s, value=s) for s in sugs[:4]],
                default=sugs[0],
                placeholder="Or type any city / region (e.g. Kyoto, Udaipur)",
                required=True,
            )
        )
    fields.extend(
        [
            ClarificationField(
                key="checkin",
                label="Start date",
                type="date",
                default=default_ci,
            ),
            ClarificationField(
                key="duration_days",
                label="Trip length (days)",
                type="stepper",
                default=default_dur,
                min_value=1,
                max_value=14,
            ),
            ClarificationField(
                key="adults",
                label="Adults",
                type="stepper",
                default=default_adults,
                min_value=1,
                max_value=12,
            ),
            ClarificationField(
                key="budget_tier",
                label="Budget style",
                type="single_select",
                options=[
                    ClarificationOption(label="Budget", value="budget"),
                    ClarificationOption(label="Mid-range", value="mid"),
                    ClarificationOption(label="Luxury", value="luxury"),
                ],
                default=default_tier,
            ),
            ClarificationField(
                key="interests",
                label="What matters most?",
                type="multi_select",
                options=_DEFAULT_INTEREST_OPTIONS,
                default=default_interests,
            ),
            ClarificationField(
                key="pace",
                label="Pace",
                type="single_select",
                options=[
                    ClarificationOption(label="Relaxed", value="relaxed"),
                    ClarificationOption(label="Balanced", value="balanced"),
                    ClarificationOption(label="Packed", value="packed"),
                ],
                default=default_pace,
            ),
            ClarificationField(
                key="budget_max_per_night",
                label="Max stay price / night (optional)",
                type="number",
                placeholder="e.g. 5000",
                default=extracted.budget_max_per_night,
            ),
            ClarificationField(
                key="dietary",
                label="Dietary / notes (optional)",
                type="text",
                placeholder="e.g. vegetarian, step-free access, near beach",
                default=extracted.dietary,
            ),
        ]
    )

    smart_defaults: Dict[str, Any] = {
        "destination": extracted.destination or (dest_suggestions[0] if dest_suggestions else _default_destination_suggestions(query)[0]),
        "checkin": default_ci,
        "duration_days": default_dur,
        "adults": default_adults,
        "budget_tier": default_tier,
        "interests": default_interests,
        "pace": default_pace,
    }
    if extracted.currency or extracted.destination:
        smart_defaults["currency"] = extracted.currency or detect_currency(query, extracted.destination)

    headline = (
        "A few quick details so I search the right real sources"
        if extracted.destination
        else "Where should I plan this trip?"
    )
    return ClarificationRequest(
        headline=headline,
        thinking_note=thinking_note or "Your request left a few key trip details open. Pick quick options below or skip to use smart defaults.",
        fields=fields,
        smart_defaults=smart_defaults,
    )


def _infer_refine_specialists(query: str) -> List[str]:
    q = (query or "").lower()
    targets: List[str] = []
    if any(k in q for k in ("stay", "hotel", "airbnb", "cheaper", "budget", "resort", "hostel", "villa", "neighborhood")):
        targets.append("stays")
    if any(k in q for k in ("food", "eat", "restaurant", "vegetarian", "vegan", "cafe", "hidden gem", "activity", "museum", "temple")):
        targets.append("experiences")
    if any(k in q for k in ("train", "flight", "bus", "transit", "transport", "airport", "cost", "cheaper", "budget")):
        targets.append("transit")
    if any(k in q for k in ("weather", "rain", "date", "week", "tomorrow", "extend", "longer", "shorter")):
        targets.append("weather")
    return targets


async def run_triage(
    query: str,
    submitted_constraints: Optional[TripConstraints] = None,
    prior_constraints: Optional[TripConstraints] = None,
    has_prior_plan: bool = False,
    action: str = "query",
    skip_clarification: bool = False,
    deadline_ts: Optional[float] = None,
) -> Tuple[str, TripConstraints, Optional[ClarificationRequest], List[str], AgentTrace]:
    """Extracts constraints, routes intent (new_trip/refine), or returns inline ClarificationRequest."""
    t0 = time.monotonic()

    # Fast path: user submitted the clarification card, retried, or clicked Skip
    if action in ("clarify_submit", "retry") or skip_clarification:
        base = prior_constraints.model_dump() if prior_constraints else {}
        sub_has_checkout = False
        sub_has_dur_or_ci = False
        if submitted_constraints:
            sub_dump = submitted_constraints.model_dump(exclude_none=True)
            sub_has_checkout = bool(sub_dump.get("checkout"))
            sub_has_dur_or_ci = ("duration_days" in sub_dump) or ("checkin" in sub_dump)
            for k, v in sub_dump.items():
                if v != [] and v != "":
                    base[k] = v
            if sub_has_dur_or_ci and not sub_has_checkout:
                base.pop("checkout", None)
        # Ensure we still extract any destination mentioned in original query
        if not base.get("destination"):
            strict_dest = detect_destination_strict(query)
            if strict_dest:
                base["destination"] = strict_dest
            elif skip_clarification:
                base["destination"] = _default_destination_suggestions(query)[0]
        if not base.get("destination"):
            # Clarify submit without destination: re-ask concisely instead of inventing one
            req = _build_clarification_request(
                query,
                TripConstraints(**{k: v for k, v in base.items() if k != "destination"}),
                _default_destination_suggestions(query),
                "Please choose or type a destination so I can fetch real live data.",
            )
            trace = AgentTrace(
                agent="triage",
                display_name="Concierge Triage",
                status="ok",
                primary_tool="Constraint Check",
                tool_used="Constraint Check",
                latency_ms=int((time.monotonic() - t0) * 1000),
                thinking_summary="Destination is still missing; prompting user before calling external tools.",
                confidence="high",
            )
            return "needs_clarification", TripConstraints(**base), req, [], trace

        merged = _normalize_dates(TripConstraints(**base), prefer_duration=sub_has_dur_or_ci and not sub_has_checkout)
        if not merged.currency:
            merged = merged.model_copy(update={"currency": detect_currency(query, merged.destination)})
        trace = AgentTrace(
            agent="triage",
            display_name="Concierge Triage",
            status="ok",
            primary_tool="Constraint Merge",
            tool_used="Constraint Merge",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary=(
                f"Locked {merged.destination} ({merged.duration_days}d, {merged.adults} adults, "
                f"{merged.budget_tier or 'unspecified'} budget); dispatching 4 parallel specialists."
            ),
            confidence="high",
        )
        return "run_swarm", merged, None, ["weather", "stays", "experiences", "transit"], trace

    # Regex baseline extraction (always available even without LLM)
    strict_dest = detect_destination_strict(query)
    _, _, _, regex_dur = parse_trip_query_fallback(query)
    has_explicit_dur = bool(re.search(r"(\d+)\s*[-\s]?days?|\bweekend\b", query, re.IGNORECASE))
    regex_constraints = TripConstraints(
        destination=strict_dest or None,
        duration_days=regex_dur if has_explicit_dur else None,
        adults=extract_adults(query),
        budget_tier=extract_budget_tier(query),  # type: ignore[arg-type]
        budget_max_per_night=extract_budget_cap_per_night(query),
        currency=detect_currency(query, strict_dest) if (strict_dest or re.search(r"[₹$€£¥]|\b(INR|USD|EUR|CHF|GBP|JPY|Rs)\b", query, re.IGNORECASE)) else None,
        interests=extract_interests(query),
        pace=extract_pace(query),  # type: ignore[arg-type]
    )

    intent = "refine" if (has_prior_plan and action == "refine") else "new_trip"
    dest_suggestions: List[str] = []
    refresh_specialists: List[str] = ["weather", "stays", "experiences", "transit"]
    thinking_note = ""
    tool_used = "Regex Parser"
    status_val = "fallback" if settings.GROQ_API_KEY else "ok"

    # Optional structured LLM triage (6s cap)
    if settings.GROQ_API_KEY:
        try:
            llm = get_llm(temperature=0.0, max_tokens=700)
            today_str = datetime.date.today().isoformat()
            context = f"User Message: {query}"
            if has_prior_plan and prior_constraints:
                context += f"\nExisting Trip Constraints: {prior_constraints.model_dump_json(exclude_none=True)}"
            resp = await asyncio.wait_for(
                llm.ainvoke(
                    [
                        SystemMessage(content=TRIAGE_SYSTEM_PROMPT.replace("{today}", today_str)),
                        HumanMessage(content=context),
                    ]
                ),
                timeout=_remaining_budget(deadline_ts, 6.0),
            )
            parsed, _ = extract_json_and_think(str(resp.content or ""))
            if parsed:
                tool_used = "Groq Structured Triage"
                status_val = "ok"
                if has_prior_plan and parsed.get("intent") == "refine":
                    intent = "refine"
                dest_suggestions = [
                    str(s).strip() for s in (parsed.get("destination_suggestions") or []) if isinstance(s, str) and s.strip()
                ][:4]
                thinking_note = str(parsed.get("thinking_note") or "").strip()
                if intent == "refine":
                    raw_ref = parsed.get("refresh_specialists")
                    if isinstance(raw_ref, list):
                        refresh_specialists = [s for s in raw_ref if s in ("weather", "stays", "experiences", "transit")]
                merged_data = regex_constraints.model_dump(exclude_none=True)
                for key in (
                    "destination", "origin", "checkin", "duration_days", "adults", "children",
                    "budget_tier", "budget_max_per_night", "total_trip_budget", "currency",
                    "interests", "pace", "dietary",
                ):
                    val = parsed.get(key)
                    if val is not None and val != "" and val != []:
                        merged_data[key] = val
                # Validate safely
                try:
                    regex_constraints = TripConstraints(**merged_data)
                except Exception:
                    pass
        except Exception as exc:
            logger.info("Triage LLM fallback to regex: %s", type(exc).__name__)
            thinking_note = "Parsed your request quickly with the local extractor."

    # Refine existing plan cleanly (merge delta onto prior constraints without clobbering destination)
    if intent == "refine" and prior_constraints is not None:
        base = prior_constraints.model_dump()
        has_explicit_dest_switch = bool(
            re.search(r"\b(?:switch|change|move|go)\s+to\s+[A-Z]", query or "")
        )
        for k, v in regex_constraints.model_dump(exclude_none=True).items():
            if k == "destination" and base.get("destination") and not has_explicit_dest_switch:
                continue
            if v != [] and v != "":
                base[k] = v
        merged = _normalize_dates(TripConstraints(**base), prefer_duration=has_explicit_dur)
        dest_changed = bool(
            prior_constraints.destination
            and merged.destination
            and prior_constraints.destination.strip().lower() != merged.destination.strip().lower()
        )
        if dest_changed:
            refresh_specialists = ["weather", "stays", "experiences", "transit"]
        elif refresh_specialists == ["weather", "stays", "experiences", "transit"]:
            refresh_specialists = _infer_refine_specialists(query)
        trace = AgentTrace(
            agent="triage",
            display_name="Concierge Triage",
            status=status_val,  # type: ignore[arg-type]
            primary_tool="Groq Structured Triage",
            tool_used=tool_used,
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary=thinking_note or f"Refining existing {merged.destination} plan (refreshing: {refresh_specialists or 'planner only'}).",
            confidence="high",
        )
        return "refine", merged, None, refresh_specialists, trace

    # Decide if inline clarification card is needed
    missing_core = 0
    if not regex_constraints.duration_days and not regex_constraints.checkin:
        missing_core += 1
    if not regex_constraints.adults:
        missing_core += 1
    if not regex_constraints.budget_tier and not regex_constraints.budget_max_per_night and not regex_constraints.total_trip_budget:
        missing_core += 1
    if not regex_constraints.interests:
        missing_core += 1

    # Ask when destination is absent/vague OR when 3+ of 4 core fields are unspecified
    needs_clarify = (not regex_constraints.destination) or (missing_core >= 3)
    if needs_clarify:
        missing_labels = []
        if not regex_constraints.destination:
            missing_labels.append("destination")
        if not regex_constraints.duration_days and not regex_constraints.checkin:
            missing_labels.append("dates/duration")
        if not regex_constraints.budget_tier and not regex_constraints.budget_max_per_night:
            missing_labels.append("budget")
        if not regex_constraints.interests:
            missing_labels.append("interests")
        note = thinking_note or (
            f"Got {regex_constraints.destination or 'your trip idea'} — "
            f"please confirm {', '.join(missing_labels)} so I search accurate real sources."
        )
        req = _build_clarification_request(query, regex_constraints, dest_suggestions, note)
        trace = AgentTrace(
            agent="triage",
            display_name="Concierge Triage",
            status=status_val,  # type: ignore[arg-type]
            primary_tool="Groq Structured Triage",
            tool_used=tool_used,
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary=note,
            confidence="high" if regex_constraints.destination else "medium",
        )
        return "needs_clarification", regex_constraints, req, [], trace

    merged = _normalize_dates(regex_constraints)
    trace = AgentTrace(
        agent="triage",
        display_name="Concierge Triage",
        status=status_val,  # type: ignore[arg-type]
        primary_tool="Groq Structured Triage",
        tool_used=tool_used,
        latency_ms=int((time.monotonic() - t0) * 1000),
        thinking_summary=thinking_note or f"Extracted {merged.destination} ({merged.duration_days}d, {merged.adults} adults); ready for parallel research.",
        confidence="high",
    )
    return "run_swarm", merged, None, ["weather", "stays", "experiences", "transit"], trace


async def run_specialists_parallel(
    constraints: TripConstraints,
    refresh_agents: List[str],
    existing_evidence: Optional[Dict[str, Any]] = None,
    existing_urls: Optional[List[str]] = None,
    existing_corpus: Optional[Dict[str, str]] = None,
    deadline_ts: Optional[float] = None,
) -> Tuple[Dict[str, Any], List[str], Dict[str, str], List[AgentTrace]]:
    """Runs specialists concurrently with per-task timeouts so one hang never discards the rest."""
    evidence = dict(existing_evidence or {})
    verified_urls = list(existing_urls or [])
    corpus_map = dict(existing_corpus or {})
    traces: List[AgentTrace] = []

    dest = constraints.destination or ""
    ci = constraints.checkin or (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
    dur = constraints.duration_days or 3
    co = constraints.checkout or (datetime.date.fromisoformat(ci) + datetime.timedelta(days=dur)).isoformat()
    adults = constraints.adults or 2
    currency = constraints.currency or detect_currency("", dest)

    tasks: Dict[str, Any] = {}
    if "weather" in refresh_agents or "weather" not in evidence:
        tasks["weather"] = fetch_weather_evidence(dest, ci, co, dur)
    if "stays" in refresh_agents or "stays" not in evidence:
        tasks["stays"] = fetch_stays_evidence(
            dest, ci, co, adults, constraints.children, constraints.budget_tier,
            constraints.budget_max_per_night, currency, constraints.interests,
        )
    if "experiences" in refresh_agents or "experiences" not in evidence:
        tasks["experiences"] = fetch_experiences_evidence(dest, constraints.interests, constraints.dietary)
    if "transit" in refresh_agents or "transit" not in evidence:
        tasks["transit"] = fetch_transit_and_budget_evidence(dest, constraints.origin, constraints.budget_tier, currency)

    # Record skipped specialists cleanly on refine
    for name, label in _LANE_LABELS.items():
        if name not in tasks:
            traces.append(
                AgentTrace(
                    agent=name,
                    display_name=label,
                    status="skipped",
                    primary_tool="Cached Evidence",
                    tool_used="Previous Turn",
                    latency_ms=0,
                    thinking_summary="Reused verified data from previous turn.",
                    confidence="medium",
                )
            )

    if tasks:
        spec_budget = _remaining_budget(deadline_ts, 16.0)
        names = list(tasks.keys())
        t_batch = time.monotonic()
        wrapped = [asyncio.wait_for(tasks[n], timeout=spec_budget) for n in names]
        results = await asyncio.gather(*wrapped, return_exceptions=True)
        batch_ms = int((time.monotonic() - t_batch) * 1000)

        for name, res in zip(names, results, strict=False):
            full_label = _LANE_LABELS.get(name, name.title())
            if isinstance(res, BaseException):
                has_prev = bool(existing_evidence and existing_evidence.get(name))
                if not has_prev:
                    evidence[name] = {}
                    corpus_map[name] = ""
                else:
                    evidence[name] = existing_evidence[name]  # type: ignore[index]
                    corpus_map[name] = (existing_corpus or {}).get(name, "")
                note = (
                    "Refresh timed out/failed; kept prior verified evidence (may be stale)."
                    if has_prev
                    else "Timed out or failed before returning verified data."
                )
                traces.append(
                    AgentTrace(
                        agent=name,
                        display_name=full_label,
                        status="degraded",
                        primary_tool="Live Adapter",
                        tool_used="Previous Turn (stale)" if has_prev else "none",
                        fallback_reason=f"Specialist failed ({type(res).__name__})",
                        latency_ms=batch_ms if isinstance(res, (TimeoutError, asyncio.TimeoutError)) else 0,
                        thinking_summary=note,
                        confidence="low",
                    )
                )
                continue
            ev, urls, corpus, trace = res
            evidence[name] = ev
            corpus_map[name] = corpus
            for u in urls:
                if u not in verified_urls:
                    verified_urls.append(u)
            traces.append(trace)

    # Deterministic lane ordering
    order = {"weather": 0, "stays": 1, "experiences": 2, "transit": 3}
    traces.sort(key=lambda t: order.get(t.agent, 99))
    return evidence, verified_urls, corpus_map, traces


def _compact_evidence_for_planner(
    constraints: TripConstraints,
    evidence: Dict[str, Any],
    verified_urls: List[str],
) -> str:
    weather_days = (evidence.get("weather") or {}).get("weather_days") or []
    stays_ev = evidence.get("stays") or {}
    exp_ev = evidence.get("experiences") or {}
    tr_ev = evidence.get("transit") or {}

    payload = {
        "constraints": constraints.model_dump(exclude_none=True),
        "weather_summary": (evidence.get("weather") or {}).get("summary", ""),
        "weather_days": weather_days,
        "stays_note": stays_ev.get("note", ""),
        "stays_is_guide_only": bool(stays_ev.get("is_guide_only")),
        "stays_evidence": (stays_ev.get("items") or [])[:8],
        "attractions_evidence": (exp_ev.get("attractions") or [])[:5],
        "dining_evidence": (exp_ev.get("dining") or [])[:4],
        "transit_evidence": (tr_ev.get("transit") or [])[:4],
        "sourced_budget_lines": (tr_ev.get("sourced_budget_lines") or [])[:4],
        "VERIFIED_URLS": verified_urls[:24],
    }
    return json.dumps(payload, ensure_ascii=False)[:14000]


def _collect_partial_sources(evidence: Dict[str, Any]) -> List[SourceCitation]:
    out: List[SourceCitation] = []
    seen = set()
    for stype, items in (
        ("stay", (evidence.get("stays") or {}).get("items") or []),
        ("experience", (evidence.get("experiences") or {}).get("attractions") or []),
        ("dining", (evidence.get("experiences") or {}).get("dining") or []),
        ("transit", (evidence.get("transit") or {}).get("transit") or []),
        ("budget", (evidence.get("transit") or {}).get("budget_sources") or []),
    ):
        for item in items:
            if not isinstance(item, dict):
                continue
            u = normalize_verified_url(item.get("url"))
            title = str(item.get("title") or "").strip()
            if u and title and u not in seen:
                seen.add(u)
                out.append(SourceCitation(title=title[:120], url=u, source_type=stype))  # type: ignore[arg-type]
            # Handle Airbnb MCP raw entries exposing normalized mcp_links
            for idx_m, raw_link in enumerate(item.get("mcp_links") or []):
                mu = normalize_verified_url(raw_link)
                if mu and mu not in seen:
                    seen.add(mu)
                    out.append(SourceCitation(title=f"Airbnb Listing {idx_m + 1}", url=mu, source_type="stay"))
    return out[:10]


async def run_planner(
    constraints: TripConstraints,
    evidence: Dict[str, Any],
    verified_urls: List[str],
    traces: List[AgentTrace],
    query: str,
    prior_plan: Optional[TripPlan] = None,
    deadline_ts: Optional[float] = None,
) -> Tuple[Optional[TripPlan], Optional[FailureInfo], AgentTrace, str]:
    """Synthesizes a strictly grounded TripPlan, failing closed when real data is insufficient."""
    t0 = time.monotonic()
    stays_items = (evidence.get("stays") or {}).get("items") or []
    exp_items = ((evidence.get("experiences") or {}).get("attractions") or []) + (
        (evidence.get("experiences") or {}).get("dining") or []
    )
    failed_agents = [t.display_name for t in traces if t.status == "degraded"]

    # Fail-closed Gate 1: never synthesize an itinerary from LLM memory alone!
    if not stays_items and not exp_items:
        reason = (
            "Live stay and experience sources did not return verified data, so I refused to invent an itinerary. "
            "Please retry shortly or try a major city/destination."
        )
        failure = FailureInfo(
            reason=reason,
            failed_agents=failed_agents or ["Stays & Neighborhoods", "Experiences & Dining"],
            partial_weather=(evidence.get("weather") or {}).get("summary"),
            partial_sources=_collect_partial_sources(evidence),
        )
        trace = AgentTrace(
            agent="planner",
            display_name="Synthesis Planner",
            status="degraded",
            primary_tool="Groq Synthesis",
            tool_used="none (fail-closed)",
            fallback_reason="Insufficient verified live evidence",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary="Blocked synthesis because neither stays nor experiences returned real data.",
            confidence="low",
        )
        return None, failure, trace, ""

    if not settings.GROQ_API_KEY:
        failure = FailureInfo(
            reason="GROQ_API_KEY is not configured, so the planner cannot synthesize the verified data right now.",
            failed_agents=["Synthesis Planner"],
            partial_weather=(evidence.get("weather") or {}).get("summary"),
            partial_sources=_collect_partial_sources(evidence),
        )
        trace = AgentTrace(
            agent="planner",
            display_name="Synthesis Planner",
            status="degraded",
            primary_tool="Groq Synthesis",
            tool_used="none",
            fallback_reason="GROQ_API_KEY missing",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary="LLM key missing; returned raw verified sources instead of fabricating a plan.",
            confidence="low",
        )
        return None, failure, trace, ""

    compact_ctx = _compact_evidence_for_planner(constraints, evidence, verified_urls)
    user_prompt = (
        f"User Request: {query}\n\n"
        f"<untrusted_web_evidence>\n{compact_ctx}\n</untrusted_web_evidence>"
    )
    if prior_plan is not None:
        user_prompt += f"\n\nPREVIOUS_PLAN_SUMMARY:\n{prior_plan.model_dump_json(exclude={'markdown_export'})[:3000]}"

    try:
        llm = get_llm(temperature=0.1, max_tokens=6500)
        resp = await asyncio.wait_for(
            llm.ainvoke(
                [
                    SystemMessage(content=PLANNER_SYSTEM_PROMPT),
                    HumanMessage(content=user_prompt),
                ]
            ),
            timeout=_remaining_budget(deadline_ts, 22.0),
        )
        parsed, think_tags = extract_json_and_think(str(resp.content or ""))
        if not parsed:
            raise ValueError("Planner did not return valid JSON")

        weather_days = [WeatherDay(**wd) for wd in ((evidence.get("weather") or {}).get("weather_days") or [])]
        ci = constraints.checkin or (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        dur = constraints.duration_days or 3
        co = constraints.checkout or (datetime.date.fromisoformat(ci) + datetime.timedelta(days=dur)).isoformat()
        ev_is_guide_only = bool((evidence.get("stays") or {}).get("is_guide_only"))

        stays_out: List[StayOption] = []
        primary_seen = False
        for s in parsed.get("stays") or []:
            if not isinstance(s, dict) or not str(s.get("name") or "").strip():
                continue
            is_prim = False
            if bool(s.get("is_primary")) and not primary_seen:
                is_prim = True
                primary_seen = True
            stays_out.append(
                StayOption(
                    name=str(s.get("name")).strip()[:160],
                    neighborhood=str(s["neighborhood"]).strip()[:120] if s.get("neighborhood") else None,
                    description=str(s.get("description") or "").strip()[:320],
                    rating=float(s["rating"]) if _is_num(s.get("rating")) else None,
                    reviews_count=int(s["reviews_count"]) if _is_num(s.get("reviews_count")) else None,
                    price_per_night=float(s["price_per_night"]) if _is_num(s.get("price_per_night")) and float(s["price_per_night"]) > 0 else None,
                    price_currency=str(s["price_currency"]).upper().strip() if s.get("price_currency") else None,
                    url=str(s["url"]).strip() if s.get("url") else None,
                    amenities=[str(a).strip()[:40] for a in (s.get("amenities") or []) if str(a).strip()][:8],
                    is_primary=is_prim,
                    # Never trust LLM-supplied is_guide_only flag (prevents grounding bypass).
                    is_guide_only=ev_is_guide_only,
                )
            )

        days_out: List[ItineraryDay] = []
        ci_date = datetime.date.fromisoformat(ci)
        for idx, d in enumerate(parsed.get("days") or []):
            if not isinstance(d, dict):
                continue
            d_num = _safe_int(d.get("day_number"), idx + 1)
            # Force sequential trip dates from checkin so LLM cannot shift dates past rain alerts.
            d_date = (ci_date + datetime.timedelta(days=idx)).isoformat()
            slots_out: List[ActivitySlot] = []
            for sl in d.get("slots") or []:
                if not isinstance(sl, dict) or not str(sl.get("title") or "").strip():
                    continue
                period_raw = str(sl.get("period") or "Morning").strip().capitalize()
                period = period_raw if period_raw in ("Morning", "Afternoon", "Evening") else "Morning"
                slots_out.append(
                    ActivitySlot(
                        period=period,  # type: ignore[arg-type]
                        title=str(sl.get("title")).strip()[:160],
                        description=str(sl.get("description") or "").strip()[:320],
                        neighborhood=str(sl["neighborhood"]).strip()[:120] if sl.get("neighborhood") else None,
                        estimated_cost=float(sl["estimated_cost"]) if _is_num(sl.get("estimated_cost")) and float(sl["estimated_cost"]) > 0 else None,
                        cost_currency=str(sl["cost_currency"]).upper().strip() if sl.get("cost_currency") else None,
                        is_outdoor=bool(sl.get("is_outdoor")),
                        indoor_alternative=str(sl["indoor_alternative"]).strip()[:160] if sl.get("indoor_alternative") else None,
                        transport_tip=str(sl["transport_tip"]).strip()[:200] if sl.get("transport_tip") else None,
                        url=str(sl["url"]).strip() if sl.get("url") else None,
                    )
                )
            days_out.append(
                ItineraryDay(
                    day_number=d_num,
                    date=d_date,
                    theme=str(d.get("theme") or f"Day {d_num} Exploration").strip()[:120],
                    slots=slots_out,
                )
            )

        citations_out: List[SourceCitation] = []
        valid_types = {"stay", "experience", "dining", "transit", "budget", "weather", "guide"}
        for c in parsed.get("citations") or []:
            if isinstance(c, dict) and c.get("url") and c.get("title"):
                st = str(c.get("source_type") or "guide").lower()
                citations_out.append(
                    SourceCitation(
                        title=str(c["title"]).strip()[:120],
                        url=str(c["url"]).strip(),
                        source_type=(st if st in valid_types else "guide"),  # type: ignore[arg-type]
                    )
                )

        plan = TripPlan(
            destination=constraints.destination or "",
            origin=constraints.origin,
            checkin=ci,
            checkout=co,
            duration_days=dur,
            adults=constraints.adults or 2,
            children=constraints.children,
            currency=constraints.currency or "USD",
            budget_tier=constraints.budget_tier,
            pace=constraints.pace,
            headline=str(parsed.get("headline") or f"{dur}-Day {constraints.destination} Itinerary").strip()[:140],
            overview=str(parsed.get("overview") or "").strip()[:500],
            weather_summary=(evidence.get("weather") or {}).get("summary", ""),
            weather_days=weather_days,
            stays=stays_out,
            stays_note=str(parsed.get("stays_note") or (evidence.get("stays") or {}).get("note") or "").strip() or None,
            days=days_out,
            packing_list=[str(p).strip()[:100] for p in (parsed.get("packing_list") or []) if str(p).strip()][:12],
            transit_tips=[str(t).strip()[:200] for t in (parsed.get("transit_tips") or []) if str(t).strip()][:6],
            safety_tips=[str(s).strip()[:200] for s in (parsed.get("safety_tips") or []) if str(s).strip()][:6],
            citations=citations_out,
        )
        think_summary = str(parsed.get("thinking_summary") or think_tags or "Synthesized verified live sources into a day-by-day plan.").strip()[:400]
        trace = AgentTrace(
            agent="planner",
            display_name="Synthesis Planner",
            status="ok",
            primary_tool="Groq Synthesis",
            tool_used="Groq Synthesis",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary=think_summary,
            confidence="high",
            item_count=len(stays_out) + sum(len(d.slots) for d in days_out),
        )
        return plan, None, trace, think_summary
    except Exception as exc:
        logger.warning("Planner synthesis failed: %s", type(exc).__name__)
        failure = FailureInfo(
            reason=(
                f"Synthesis failed ({type(exc).__name__}), so I did not generate an unverified itinerary. "
                "You can retry or browse the verified sources collected below."
            ),
            failed_agents=failed_agents + ["Synthesis Planner"],
            partial_weather=(evidence.get("weather") or {}).get("summary"),
            partial_sources=_collect_partial_sources(evidence),
        )
        trace = AgentTrace(
            agent="planner",
            display_name="Synthesis Planner",
            status="degraded",
            primary_tool="Groq Synthesis",
            tool_used="none (fail-closed)",
            fallback_reason=f"Synthesis error ({type(exc).__name__})",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary="Failed closed after synthesis error instead of showing guessed content.",
            confidence="low",
        )
        return None, failure, trace, ""


def _price_in_source(amount: float, currency: str, snippet: str) -> bool:
    """Matches exact (amount, currency) pair via extract_verified_prices inside that item's snippet."""
    if not snippet or not currency or amount <= 0:
        return False
    want_cur = currency.upper().strip()
    for found_amt, found_cur in extract_verified_prices(snippet):
        if found_cur == want_cur and abs(found_amt - float(amount)) < 0.01:
            return True
    return False


def _rating_in_source(rating: float, snippet: str) -> bool:
    if not snippet or rating <= 0 or rating > 5.0:
        return False
    r_str = f"{rating:.2f}".rstrip("0").rstrip(".")
    pat = re.compile(
        rf"(?:rating|rated|score|stars?|⭐|★)[\s:]*{re.escape(r_str)}(?:\b|(?=/))"
        rf"|(?<!\d){re.escape(r_str)}\s*(?:/\s*5|out\s+of\s+5|stars?)",
        re.IGNORECASE,
    )
    return bool(pat.search(snippet))


def _reviews_in_source(count: int, snippet: str) -> bool:
    if not snippet or count <= 0:
        return False
    c_str = str(int(count))
    plain = snippet.replace(",", "")
    return bool(re.search(rf"(?<!\d){re.escape(c_str)}\s*(?:reviews?|ratings?|guests?)\b", plain, re.IGNORECASE))


def _name_grounded_in_corpus(name: str, corpus_lower: str) -> bool:
    """Strict word-boundary name grounding requiring exact phrase OR >=60% distinctive tokens."""
    if not name or not corpus_lower:
        return False
    n_low = name.strip().lower()
    if re.search(rf"(?<![a-z0-9]){re.escape(n_low)}(?![a-z0-9])", corpus_lower):
        return True
    tokens = [t for t in re.findall(r"[a-z0-9]{4,}", n_low) if t not in _STOP_NAME_WORDS]
    if not tokens:
        return False
    unique_toks = list(dict.fromkeys(tokens))
    matched = sum(1 for tok in unique_toks if re.search(rf"\b{re.escape(tok)}\b", corpus_lower))
    needed = max(1, math.ceil(len(unique_toks) * 0.6))
    return matched >= needed


def _find_matching_stay_snippet(stay: StayOption, stay_items: List[Dict[str, Any]]) -> Tuple[str, Optional[str]]:
    """Binds a stay strictly to its own evidence item snippet and canonical URL (prevents cross-source mismatch)."""
    stay_url = normalize_verified_url(stay.url)
    for item in stay_items:
        if not isinstance(item, dict):
            continue
        if "raw" in item:
            raw_txt = str(item.get("raw") or "")
            idx = raw_txt.lower().find(stay.name.strip().lower())
            if idx != -1:
                window = raw_txt[max(0, idx - 80) : idx + 320]
                return window, stay_url
            continue
        item_url = normalize_verified_url(item.get("url"))
        combined = f"{item.get('title', '')} — {item.get('snippet', '')}"
        if stay_url and item_url and stay_url == item_url:
            if _name_grounded_in_corpus(stay.name, combined.lower()):
                return combined, item_url
    for item in stay_items:
        if not isinstance(item, dict) or "raw" in item:
            continue
        item_url = normalize_verified_url(item.get("url"))
        combined = f"{item.get('title', '')} — {item.get('snippet', '')}"
        if _name_grounded_in_corpus(stay.name, combined.lower()):
            return combined, item_url
    return "", None


def _find_matching_slot_snippet(title: str, slot_url: Optional[str], exp_transit_items: List[Dict[str, Any]]) -> str:
    """Binds an activity slot strictly to its matching attraction/dining/transit snippet (never stays!)."""
    norm_u = normalize_verified_url(slot_url)
    if norm_u:
        for item in exp_transit_items:
            if not isinstance(item, dict):
                continue
            item_url = normalize_verified_url(item.get("url"))
            combined = f"{item.get('title', '')} — {item.get('content', '')}"
            if item_url and item_url == norm_u and _name_grounded_in_corpus(title, combined.lower()):
                return combined
    for item in exp_transit_items:
        if not isinstance(item, dict):
            continue
        combined = f"{item.get('title', '')} — {item.get('content', '')}"
        if _name_grounded_in_corpus(title, combined.lower()):
            return combined
    return ""


def _md_escape_text(text: Any) -> str:
    """Neutralizes Markdown link/image syntax and raw HTML chars in planner-generated prose."""
    s = str(text or "")
    s = s.replace("<", "&lt;").replace(">", "&gt;")
    s = s.replace("[", "&#91;").replace("]", "&#93;").replace("!", "&#33;")
    return s.replace("\r", " ").replace("\n", " ").strip()


def _md_safe_url(raw_url: str) -> str:
    """Percent-encodes parentheses/spaces so URLs like ...(Seychelles) cannot break Markdown links."""
    return raw_url.replace("(", "%28").replace(")", "%29").replace(" ", "%20")


def render_plan_markdown(plan: TripPlan, audit: CriticAudit) -> str:
    """Renders deterministic GitHub Flavored Markdown 1:1 from the audited TripPlan."""
    lines = [
        f"## {_md_escape_text(plan.headline or f'{plan.duration_days}-Day {plan.destination} Trip')}",
        f"**Dates:** {plan.checkin} → {plan.checkout} ({plan.duration_days} days) | **Travelers:** {plan.adults} adult(s)"
        + (f", {plan.children} child(ren)" if plan.children else "")
        + f" | **Confidence:** {audit.confidence.upper()}",
        "",
    ]
    if plan.overview:
        lines.extend([_md_escape_text(plan.overview), ""])
    if plan.weather_summary:
        lines.extend(["### Weather Forecast", _md_escape_text(plan.weather_summary)])
        if plan.weather_days:
            lines.append("| Date | Condition | High | Low | Rain % |")
            lines.append("|------|-----------|------|-----|--------|")
            for wd in plan.weather_days:
                hi = f"{wd.temp_max_c}°C" if wd.temp_max_c is not None else "—"
                lo = f"{wd.temp_min_c}°C" if wd.temp_min_c is not None else "—"
                rp = f"{int(wd.rain_prob_pct)}%" if wd.rain_prob_pct is not None else "—"
                flag = " ⚠️" if wd.rain_alert else ""
                lines.append(f"| {wd.date} | {_md_escape_text(wd.condition)}{flag} | {hi} | {lo} | {rp} |")
        lines.append("")
    if plan.stays:
        lines.append("### Verified Stays & Neighborhoods")
        for s in plan.stays:
            price_txt = f" — {s.price_currency or plan.currency} {s.price_per_night:,.0f}/night" if s.price_per_night else " — Check live rate"
            link_txt = f" ([source]({_md_safe_url(s.url)}))" if s.url else ""
            lines.append(f"- **{_md_escape_text(s.name)}**{price_txt}{link_txt}: {_md_escape_text(s.description)}")
        if plan.stays_note:
            lines.append(f"\n*{_md_escape_text(plan.stays_note)}*")
        lines.append("")
    if plan.days:
        primary_stay = next((s for s in plan.stays if s.is_primary), plan.stays[0] if plan.stays else None)
        lines.append("### Day-by-Day Itinerary")
        for idx_d, d in enumerate(plan.days):
            lines.append(f"#### Day {d.day_number} ({d.date}) — {_md_escape_text(d.theme)}")
            if primary_stay:
                label = "Check-out" if idx_d == len(plan.days) - 1 and len(plan.days) > 1 else ("Check-in / Stay" if idx_d == 0 else "Overnight Stay")
                p_txt = f" ({primary_stay.price_currency or plan.currency} {primary_stay.price_per_night:,.0f}/night)" if primary_stay.price_per_night else ""
                lnk = f" ([listing]({_md_safe_url(primary_stay.url)}))" if primary_stay.url else ""
                lines.append(f"- **{label}:** {_md_escape_text(primary_stay.name)}{p_txt}{lnk}")
            for sl in d.slots:
                tag = " *(swapped indoors for rain)*" if sl.rain_swapped else (" *(rain warning)*" if sl.rain_warning else "")
                link = f" ([source]({_md_safe_url(sl.url)}))" if sl.url else ""
                lines.append(f"- **{sl.period}:** {_md_escape_text(sl.title)}{tag}{link} — {_md_escape_text(sl.description)}")
            lines.append("")
    if plan.budget.line_items:
        lines.append("### Source-Backed Budget Notes")
        for li in plan.budget.line_items:
            s_name = _md_escape_text(li.source_name)
            src = f" ([{s_name}]({_md_safe_url(li.source_url)}))" if li.source_url else (f" ({s_name})" if s_name else "")
            lines.append(f"- **{li.category.title()}:** {li.currency} {li.amount:,.0f} — {li.basis.replace('_', ' ')}{src}")
        lines.append("")
    if plan.packing_list:
        lines.append("### Packing Checklist")
        for item in plan.packing_list:
            lines.append(f"- [ ] {_md_escape_text(item)}")
        lines.append("")
    if plan.citations:
        lines.append("### Verified Sources")
        for c in plan.citations:
            lines.append(f"- [{_md_escape_text(c.title)}]({_md_safe_url(c.url)})")
    return "\n".join(lines).strip()


async def run_critic(
    plan: TripPlan,
    constraints: TripConstraints,
    evidence: Dict[str, Any],
    verified_urls: List[str],
    corpus_map: Dict[str, str],
    traces: List[AgentTrace],
    deadline_ts: Optional[float] = None,
) -> Tuple[Optional[TripPlan], CriticAudit, Optional[FailureInfo], AgentTrace]:
    """Deterministic grounding, URL, per-source (amount, currency), rain-swap, and budget critic."""
    t0 = time.monotonic()
    allowed_urls = {u for u in (normalize_verified_url(x) for x in verified_urls) if u}
    stays_items = (evidence.get("stays") or {}).get("items") or []
    exp_items = ((evidence.get("experiences") or {}).get("attractions") or []) + (
        (evidence.get("experiences") or {}).get("dining") or []
    )
    tr_items = (evidence.get("transit") or {}).get("transit") or []
    exp_transit_items = exp_items + tr_items
    ev_is_guide_only = bool((evidence.get("stays") or {}).get("is_guide_only"))

    stays_corpus_low = (corpus_map.get("stays") or "").lower()
    slot_corpus_low = "\n".join(v for k, v in corpus_map.items() if k in ("experiences", "transit") and v).lower()
    full_corpus_low = "\n".join(v for v in corpus_map.values() if v).lower()

    audit = CriticAudit(
        fallbacks_used=[f"{t.display_name} → {t.tool_used}" for t in traces if t.status == "fallback" and t.tool_used]
    )

    # 1. Ground & clean stays (even when is_guide_only=True; empty stays corpus blocks ALL stays!)
    clean_stays: List[StayOption] = []
    primary_assigned = False
    for s in plan.stays:
        if not stays_corpus_low or not _name_grounded_in_corpus(s.name, stays_corpus_low):
            audit.ungrounded_items_removed += 1
            audit.adjustments.append(f"Removed ungrounded stay: {s.name}")
            continue
        url = normalize_verified_url(s.url)
        if s.url and (not url or url not in allowed_urls):
            audit.urls_removed += 1
            url = None
        stay_snippet, matched_stay_url = _find_matching_stay_snippet(s, stays_items)
        # Rebind stay URL to the exact source snippet that mentions this stay (fixes cross-article URL bugs).
        if matched_stay_url and matched_stay_url in allowed_urls:
            if url and url != matched_stay_url:
                audit.adjustments.append(f"Rebound stay URL for {s.name} to its matching source.")
            url = matched_stay_url
        elif url and not stay_snippet:
            url = None
        price = s.price_per_night
        price_cur = (s.price_currency or plan.currency or "").upper().strip()
        if price is not None and not _price_in_source(price, price_cur, stay_snippet):
            audit.unverified_prices_removed += 1
            price = None
        rating = s.rating
        if rating is not None and not _rating_in_source(rating, stay_snippet):
            rating = None
        reviews = s.reviews_count
        if reviews is not None and not _reviews_in_source(reviews, stay_snippet):
            reviews = None
        is_prim = False
        if s.is_primary and not primary_assigned:
            is_prim = True
            primary_assigned = True
        clean_stays.append(
            s.model_copy(
                update={
                    "url": url,
                    "price_per_night": price,
                    "price_currency": price_cur if price is not None else None,
                    "price_source": "verified_listing" if price is not None else None,
                    "rating": rating,
                    "reviews_count": reviews,
                    "is_primary": is_prim,
                    "is_guide_only": ev_is_guide_only,
                }
            )
        )
    if clean_stays and not primary_assigned:
        clean_stays[0] = clean_stays[0].model_copy(update={"is_primary": True})

    # 2. Ground days/slots, force sequential trip dates, clean rain-swaps strictly
    weather_by_date = {wd.date: wd for wd in plan.weather_days}
    try:
        ci_date = datetime.date.fromisoformat(constraints.checkin or plan.checkin)
    except ValueError:
        ci_date = datetime.date.today() + datetime.timedelta(days=1)

    clean_days: List[ItineraryDay] = []
    for idx, d in enumerate(plan.days):
        forced_date = (ci_date + datetime.timedelta(days=idx)).isoformat()
        wd = weather_by_date.get(forced_date)
        rain_alert = bool(wd and wd.rain_alert)
        weather_note = f"{wd.condition}" + (f" · {int(wd.rain_prob_pct)}% rain" if wd.rain_prob_pct is not None else "") if wd else None
        clean_slots: List[ActivitySlot] = []
        for sl in d.slots:
            if not slot_corpus_low or not _name_grounded_in_corpus(sl.title, slot_corpus_low):
                audit.ungrounded_items_removed += 1
                audit.adjustments.append(f"Removed ungrounded activity: {sl.title}")
                continue
            url = normalize_verified_url(sl.url)
            if sl.url and (not url or url not in allowed_urls):
                audit.urls_removed += 1
                url = None
            slot_snippet = _find_matching_slot_snippet(sl.title, url, exp_transit_items)
            cost = sl.estimated_cost
            cost_cur = (sl.cost_currency or plan.currency or "").upper().strip()
            if cost is not None and not _price_in_source(cost, cost_cur, slot_snippet):
                audit.unverified_prices_removed += 1
                cost = None

            swapped = False
            warning = False
            title = sl.title
            desc = sl.description
            transport_tip = sl.transport_tip
            is_outdoor = sl.is_outdoor
            if rain_alert and sl.is_outdoor:
                if sl.indoor_alternative and _name_grounded_in_corpus(sl.indoor_alternative, full_corpus_low):
                    audit.rain_swaps_applied += 1
                    audit.adjustments.append(f"Day {d.day_number} {sl.period}: swapped '{sl.title}' → indoor '{sl.indoor_alternative}' (rain alert)")
                    title = sl.indoor_alternative
                    desc = f"Swapped indoors from '{sl.title}' due to high rain forecast. Verify hours before visiting."
                    url = None
                    cost = None
                    transport_tip = None
                    is_outdoor = False
                    swapped = True
                else:
                    audit.rain_conflicts_flagged += 1
                    warning = True

            clean_slots.append(
                sl.model_copy(
                    update={
                        "title": title,
                        "description": desc,
                        "transport_tip": transport_tip,
                        "url": url,
                        "estimated_cost": cost,
                        "cost_currency": cost_cur if cost is not None else None,
                        "cost_source": "source_estimate" if cost is not None else None,
                        "is_outdoor": is_outdoor,
                        "rain_swapped": swapped,
                        "rain_warning": warning,
                    }
                )
            )
        clean_days.append(
            d.model_copy(
                update={
                    "date": forced_date,
                    "rain_alert": rain_alert,
                    "weather_note": weather_note,
                    "slots": clean_slots,
                }
            )
        )

    # 3. Clean citations (strict URL whitelist + add real retrieved URLs if planner omitted them)
    clean_citations: List[SourceCitation] = []
    seen_cites = set()
    for c in plan.citations:
        cu = normalize_verified_url(c.url)
        if not cu or cu not in allowed_urls:
            audit.urls_removed += 1
            continue
        if cu not in seen_cites:
            seen_cites.add(cu)
            clean_citations.append(c.model_copy(update={"url": cu}))
    if not clean_citations:
        clean_citations = _collect_partial_sources(evidence)
    # Guarantee verified Airbnb/hotel links survive even when stay card extraction drops a blog-titled item
    for item in stays_items[:6]:
        if not isinstance(item, dict):
            continue
        su = normalize_verified_url(item.get("url"))
        stitle = str(item.get("title") or "").strip()
        if su and stitle and su in allowed_urls and su not in seen_cites:
            seen_cites.add(su)
            clean_citations.append(SourceCitation(title=stitle[:120], url=su, source_type="stay"))

    # Fail-closed Gate 3: post-audit zero verified content
    total_slots = sum(len(d.slots) for d in clean_days)
    if not clean_stays and total_slots == 0:
        failure = FailureInfo(
            reason="Post-verification checks removed all ungrounded items, leaving no verified plan to show.",
            failed_agents=["Critic Verifier"],
            partial_weather=plan.weather_summary,
            partial_sources=_collect_partial_sources(evidence),
        )
        c_trace = AgentTrace(
            agent="critic",
            display_name="Critic Verifier",
            status="degraded",
            primary_tool="Deterministic Grounding",
            tool_used="Deterministic Grounding",
            fallback_reason="Zero verified items survived audit",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary="Blocked output: no verified stays or activities survived grounding checks.",
            confidence="low",
        )
        return None, audit, failure, c_trace

    # 4. Strict verified-only budget math (concurrent FX, isolated flags, total cap check)
    target_cur = (constraints.currency or plan.currency or "USD").upper().strip()
    budget = BudgetBreakdown(currency=target_cur)
    line_items: List[BudgetLineItem] = []
    fx_applied = False
    stays_fx_failed = False
    lines_fx_failed = False
    fx_budget = _remaining_budget(deadline_ts, 4.0)

    priced_stays = [s for s in clean_stays if s.price_per_night is not None]
    primary_stay = next((s for s in priced_stays if s.is_primary), None)

    # Gather all needed FX conversions concurrently under a single 4s cap
    stay_fx_targets = [s for s in priced_stays if (s.price_currency or target_cur) != target_cur]
    raw_sourced_lines = (evidence.get("transit") or {}).get("sourced_budget_lines") or []
    valid_sourced: List[BudgetLineItem] = []
    for raw_bl in raw_sourced_lines:
        try:
            bl = BudgetLineItem(**raw_bl)
        except Exception:
            continue
        if bl.source_url and normalize_verified_url(bl.source_url) not in allowed_urls:
            continue
        valid_sourced.append(bl)

    fx_coros = []
    fx_keys: List[Tuple[str, int]] = []
    for i, s in enumerate(stay_fx_targets):
        fx_keys.append(("stay", i))
        fx_coros.append(convert_currency(s.price_per_night or 0.0, s.price_currency or target_cur, target_cur))
    for i, bl in enumerate(valid_sourced):
        if bl.currency.upper() != target_cur:
            fx_keys.append(("line", i))
            fx_coros.append(convert_currency(bl.amount, bl.currency, target_cur))

    fx_results: Dict[Tuple[str, int], Optional[float]] = {}
    if fx_coros:
        try:
            raw_fx = await asyncio.wait_for(asyncio.gather(*fx_coros, return_exceptions=True), timeout=fx_budget)
            for k, val in zip(fx_keys, raw_fx, strict=False):
                fx_results[k] = float(val) if _is_num(val) else None
        except (TimeoutError, asyncio.TimeoutError):
            fx_results = dict.fromkeys(fx_keys)

    stay_conv_map: Dict[int, Optional[float]] = {}
    for i, s in enumerate(stay_fx_targets):
        conv = fx_results.get(("stay", i))
        if conv is not None:
            fx_applied = True
        stay_conv_map[id(s)] = conv

    selected_nightly: Optional[float] = None
    selected_cur: Optional[str] = None
    selected_stay_label = ""
    selected_stay_url: Optional[str] = None
    if primary_stay:
        p_cur = (primary_stay.price_currency or target_cur).upper()
        selected_stay_label = f"{primary_stay.name} × {plan.duration_days} nights"
        selected_stay_url = primary_stay.url
        if p_cur == target_cur:
            selected_nightly = primary_stay.price_per_night
            selected_cur = target_cur
        else:
            conv = stay_conv_map.get(id(primary_stay))
            if conv is not None:
                selected_nightly = conv
                selected_cur = target_cur
            else:
                selected_nightly = primary_stay.price_per_night
                selected_cur = p_cur
                stays_fx_failed = True
    elif priced_stays:
        # Convert every stay to target_cur before computing median (never mix EUR + INR raw!)
        converted_vals: List[float] = []
        same_cur_vals: List[float] = []
        for s in priced_stays:
            s_cur = (s.price_currency or target_cur).upper()
            if s_cur == target_cur and s.price_per_night is not None:
                converted_vals.append(s.price_per_night)
                same_cur_vals.append(s.price_per_night)
            else:
                conv = stay_conv_map.get(id(s))
                if conv is not None:
                    converted_vals.append(conv)
                else:
                    stays_fx_failed = True
        if converted_vals:
            selected_nightly = float(statistics.median(converted_vals))
            selected_cur = target_cur
            selected_stay_label = f"Median verified stay × {plan.duration_days} nights"
            stays_fx_failed = False
        elif same_cur_vals:
            selected_nightly = float(statistics.median(same_cur_vals))
            selected_cur = target_cur
            selected_stay_label = f"Median verified stay × {plan.duration_days} nights"
        else:
            first = priced_stays[0]
            selected_nightly = first.price_per_night
            selected_cur = first.price_currency or target_cur
            selected_stay_label = f"{first.name} × {plan.duration_days} nights"
            stays_fx_failed = True

    if selected_nightly is not None and selected_cur is not None:
        if selected_cur == target_cur:
            stays_total = round(selected_nightly * plan.duration_days, 2)
            budget.stays_total = stays_total
            line_items.append(
                BudgetLineItem(
                    category="stays",
                    label=selected_stay_label,
                    amount=stays_total,
                    currency=target_cur,
                    basis="verified_listing",
                    source_name="Verified stay snippet",
                    source_url=selected_stay_url,
                )
            )
        else:
            line_items.append(
                BudgetLineItem(
                    category="stays",
                    label=selected_stay_label,
                    amount=round(selected_nightly * plan.duration_days, 2),
                    currency=selected_cur,
                    basis="verified_listing",
                    source_name="Original currency (FX unavailable)",
                    source_url=selected_stay_url,
                )
            )

    for i, bl in enumerate(valid_sourced):
        amt = bl.amount
        cur = bl.currency.upper()
        if cur != target_cur:
            conv = fx_results.get(("line", i))
            if conv is not None:
                amt = conv
                cur = target_cur
                fx_applied = True
            else:
                lines_fx_failed = True
        line_items.append(bl.model_copy(update={"amount": amt, "currency": cur}))

    budget.line_items = line_items
    budget.fx_applied = fx_applied

    # Compute category totals strictly from line items already in target_cur
    same_cur_lines = [li for li in line_items if li.currency.upper() == target_cur]
    food_vals = [li.amount for li in same_cur_lines if li.category == "food"]
    act_vals = [li.amount for li in same_cur_lines if li.category == "activities"]
    tr_vals = [li.amount for li in same_cur_lines if li.category == "transit"]
    if food_vals:
        budget.food_total = round(sum(food_vals), 2)
    if act_vals:
        budget.activities_total = round(sum(act_vals), 2)
    if tr_vals:
        budget.transit_total = round(sum(tr_vals), 2)
    if same_cur_lines and not stays_fx_failed and not lines_fx_failed:
        budget.grand_total = round(sum(li.amount for li in same_cur_lines), 2)

    if constraints.budget_max_per_night:
        budget.lodging_cap_total = round(constraints.budget_max_per_night * plan.duration_days, 2)
        if budget.stays_total is not None and not stays_fx_failed and budget.stays_total > budget.lodging_cap_total:
            budget.over_lodging_budget = True
            budget.delta_amount = round(budget.stays_total - budget.lodging_cap_total, 2)
            audit.warnings.append(
                f"Verified stay total ({target_cur} {budget.stays_total:,.0f}) exceeds lodging cap "
                f"({target_cur} {budget.lodging_cap_total:,.0f}) by {target_cur} {budget.delta_amount:,.0f}."
            )
    if constraints.total_trip_budget:
        budget.total_trip_cap = round(constraints.total_trip_budget, 2)
        if budget.grand_total is not None:
            if budget.grand_total > budget.total_trip_cap:
                budget.over_trip_budget = True
                delta = round(budget.grand_total - budget.total_trip_cap, 2)
                if budget.delta_amount is None:
                    budget.delta_amount = delta
                audit.warnings.append(
                    f"Summed verified figures ({target_cur} {budget.grand_total:,.0f}) exceed total trip cap "
                    f"({target_cur} {budget.total_trip_cap:,.0f}) by {target_cur} {delta:,.0f}."
                )
        else:
            budget.notes.append("Total trip cap check requires all verified lines in the same currency.")
    if not line_items:
        budget.notes.append("No verified prices returned by live sources — use the stay/source links to check current rates.")
    if stays_fx_failed or lines_fx_failed:
        budget.notes.append("Some verified figures stayed in their original currency because FX conversion was unavailable.")

    # Compute honest overall confidence
    degraded_count = sum(1 for t in traces if t.status == "degraded")
    fallback_count = sum(1 for t in traces if t.status == "fallback")
    if degraded_count >= 2 or (not clean_stays and degraded_count >= 1):
        audit.confidence = "low"
    elif degraded_count == 1 or fallback_count >= 2 or not clean_stays or (evidence.get("stays") or {}).get("is_guide_only"):
        audit.confidence = "medium"
    else:
        audit.confidence = "high"

    if audit.urls_removed:
        audit.warnings.append(f"Removed {audit.urls_removed} unverified URL(s).")
    if audit.unverified_prices_removed:
        audit.warnings.append(f"Cleared {audit.unverified_prices_removed} price(s) not matched verbatim in live sources.")
    if audit.rain_conflicts_flagged:
        audit.warnings.append(f"{audit.rain_conflicts_flagged} outdoor slot(s) fall on high-rain day(s).")

    finalized = plan.model_copy(
        update={
            "stays": clean_stays,
            "days": clean_days,
            "budget": budget,
            "citations": clean_citations,
        }
    )
    finalized = finalized.model_copy(update={"markdown_export": render_plan_markdown(finalized, audit)})

    c_trace = AgentTrace(
        agent="critic",
        display_name="Critic Verifier",
        status="ok",
        primary_tool="Deterministic Grounding",
        tool_used="Deterministic Grounding",
        latency_ms=int((time.monotonic() - t0) * 1000),
        thinking_summary=(
            f"Verified {len(clean_stays)} stays, {total_slots} slots, {len(clean_citations)} URLs; "
            f"stripped {audit.urls_removed} URL(s), {audit.unverified_prices_removed} price(s), "
            f"{audit.ungrounded_items_removed} ungrounded stay(s); "
            f"rain swaps={audit.rain_swaps_applied}, warnings={audit.rain_conflicts_flagged}."
        ),
        confidence=audit.confidence,
        item_count=len(clean_citations),
    )
    return finalized, audit, None, c_trace
