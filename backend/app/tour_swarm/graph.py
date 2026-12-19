"""LangGraph StateGraph & streaming event runner for the Autonomous Tour Planner Swarm."""

import logging
import os
import time
from typing import Any, AsyncGenerator, Dict, List, Optional

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from typing_extensions import TypedDict

from backend.app.core.database import db_manager
from backend.app.tour_swarm.agents import (
    run_critic,
    run_planner,
    run_specialists_parallel,
    run_triage,
)
from backend.app.tour_swarm.schemas import (
    AgentTrace,
    TripConstraints,
    TripPlan,
)

logger = logging.getLogger(__name__)


class TourSwarmGraphState(TypedDict, total=False):
    phase: str  # "plan" | "needs_clarification" | "failed"
    constraints: Optional[Dict[str, Any]]
    clarification: Optional[Dict[str, Any]]
    trip_plan: Optional[Dict[str, Any]]
    agent_traces: List[Dict[str, Any]]
    thinking_trace: List[Dict[str, str]]
    critic_audit: Optional[Dict[str, Any]]
    error_summary: Optional[Dict[str, Any]]
    evidence: Dict[str, Any]
    verified_urls: List[str]
    corpus_map: Dict[str, str]


def _persist_noop_node(state: TourSwarmGraphState) -> Dict[str, Any]:
    """Stores the finalized swarm snapshot in the LangGraph checkpointer keyed by thread_id."""
    return state


def build_tour_swarm_graph(checkpointer=None):
    graph = StateGraph(TourSwarmGraphState)
    graph.add_node("snapshot", _persist_noop_node)
    graph.add_edge(START, "snapshot")
    graph.add_edge("snapshot", END)
    return graph.compile(checkpointer=checkpointer)


_snapshot_graph: Any = None
_snapshot_checkpointer: Any = None


def get_tour_snapshot_graph():
    global _snapshot_graph, _snapshot_checkpointer
    checkpointer = getattr(db_manager, "checkpointer", None) or InMemorySaver()
    if _snapshot_graph is None or _snapshot_checkpointer is not checkpointer:
        _snapshot_graph = build_tour_swarm_graph(checkpointer=checkpointer)
        _snapshot_checkpointer = checkpointer
    return _snapshot_graph


async def load_tour_thread_state(thread_id: str) -> Optional[Dict[str, Any]]:
    """Reads the latest persisted swarm snapshot for thread_id from the active checkpointer."""
    try:
        graph = get_tour_snapshot_graph()
        snap = await graph.aget_state({"configurable": {"thread_id": thread_id}})
        if snap and getattr(snap, "values", None):
            return dict(snap.values)
    except Exception as exc:
        logger.info("Could not load tour swarm state for %s: %s", thread_id, type(exc).__name__)
    return None


async def save_tour_thread_state(thread_id: str, values: Dict[str, Any], user_id: str = "") -> bool:
    """Persists the swarm snapshot and returns False if the checkpointer write failed."""
    try:
        graph = get_tour_snapshot_graph()
        await graph.ainvoke(
            values,
            config={
                "configurable": {"thread_id": thread_id},
                "metadata": {"user_id": user_id},
            },
        )
        return True
    except Exception as exc:
        logger.warning("Could not persist tour swarm state for %s: %s", thread_id, type(exc).__name__)
        return False


def synthesize_clarify_user_message(constraints: Optional[TripConstraints], skip_clarification: bool) -> str:
    if skip_clarification and (not constraints or not constraints.destination):
        return "Skipped clarification — used smart defaults."
    if not constraints:
        return "Proceed with smart defaults."
    parts = [p for p in [
        constraints.destination,
        f"{constraints.duration_days} days" if constraints.duration_days else None,
        f"{constraints.adults} adults" if constraints.adults else None,
        f"{constraints.budget_tier}" if constraints.budget_tier else None,
        f"max {constraints.currency or ''} {int(constraints.budget_max_per_night)}/night".strip() if constraints.budget_max_per_night else None,
        ", ".join(constraints.interests[:4]) if constraints.interests else None,
        constraints.pace,
        constraints.dietary,
    ] if p]
    prefix = "Smart defaults applied: " if skip_clarification else "Trip details confirmed: "
    return prefix + " • ".join(parts) if parts else prefix.rstrip(": ")


async def run_tour_swarm_events(
    *,
    query: str,
    thread_id: str,
    user_id: str,
    submitted_constraints: Optional[TripConstraints] = None,
    skip_clarification: bool = False,
    action: str = "query",
) -> AsyncGenerator[Dict[str, Any], None]:
    """Executes the full Tour Planner Swarm yielding structured progress, thinking, and final events."""
    t_start = time.monotonic()
    total_budget_s = 42.0 if os.getenv("VERCEL") else 50.0
    deadline_ts = t_start + total_budget_s
    thinking_trace: List[Dict[str, str]] = []
    all_traces: List[AgentTrace] = []

    def _elapsed() -> float:
        return round(time.monotonic() - t_start, 2)

    prior = await load_tour_thread_state(thread_id)
    prior_constraints = TripConstraints(**prior["constraints"]) if (prior and prior.get("constraints")) else None
    prior_plan = TripPlan(**prior["trip_plan"]) if (prior and prior.get("trip_plan")) else None
    prior_evidence = (prior or {}).get("evidence") or {}
    prior_urls = (prior or {}).get("verified_urls") or []
    prior_corpus = (prior or {}).get("corpus_map") or {}

    yield {
        "event": "status",
        "data": {"node": "triage", "message": "Concierge Triage analyzing your trip request...", "elapsed": _elapsed()},
    }

    decision, constraints, clarification, refresh_agents, triage_trace = await run_triage(
        query=query,
        submitted_constraints=submitted_constraints,
        prior_constraints=prior_constraints,
        has_prior_plan=prior_plan is not None,
        action=action,
        skip_clarification=skip_clarification,
        deadline_ts=deadline_ts,
    )
    all_traces.append(triage_trace)
    thinking_trace.append({"agent": "Concierge Triage", "text": triage_trace.thinking_summary})
    yield {"event": "agent_state", "data": triage_trace.model_dump()}
    yield {"event": "thinking", "data": {"agent": "Concierge Triage", "text": triage_trace.thinking_summary}}

    # Branch 1: Pause cleanly for inline clarification card (zero open serverless wait!)
    if decision == "needs_clarification" and clarification is not None:
        snapshot: TourSwarmGraphState = {
            "phase": "needs_clarification",
            "constraints": constraints.model_dump(),
            "clarification": clarification.model_dump(),
            "trip_plan": prior_plan.model_dump() if prior_plan else None,
            "agent_traces": [t.model_dump() for t in all_traces],
            "thinking_trace": thinking_trace,
            "critic_audit": None,
            "error_summary": None,
            "evidence": prior_evidence,
            "verified_urls": prior_urls,
            "corpus_map": prior_corpus,
        }
        persisted = await save_tour_thread_state(thread_id, dict(snapshot), user_id=user_id)
        yield {"event": "clarification", "data": clarification.model_dump()}
        yield {
            "event": "done",
            "data": {
                "phase": "needs_clarification",
                "thread_id": thread_id,
                "content": clarification.headline,
                "full_text": clarification.headline,
                "constraints": constraints.model_dump(),
                "clarification": clarification.model_dump(),
                "trip_plan": None,
                "agent_traces": [t.model_dump() for t in all_traces],
                "thinking_trace": thinking_trace,
                "critic_audit": None,
                "error_summary": None,
                "state_persisted": persisted,
                "elapsed": _elapsed(),
            },
        }
        return

    dest_changed = bool(
        prior_constraints
        and prior_constraints.destination
        and constraints.destination
        and prior_constraints.destination.strip().lower() != constraints.destination.strip().lower()
    )
    reuse_prior = (decision == "refine") and not dest_changed
    if dest_changed:
        refresh_agents = ["weather", "stays", "experiences", "transit"]

    # Branch 2: Announce parallel specialist lanes
    for agent_key, label, tool_hint in (
        ("weather", "Weather & Climate", "Open-Meteo"),
        ("stays", "Stays & Neighborhoods", "Tavily / MCP"),
        ("experiences", "Experiences & Dining", "Tavily / Wikivoyage"),
        ("transit", "Transit & Cost Guide", "Tavily / Wikivoyage"),
    ):
        will_run = (agent_key in refresh_agents) or (not reuse_prior) or (agent_key not in prior_evidence)
        yield {
            "event": "agent_state",
            "data": AgentTrace(
                agent=agent_key,
                display_name=label,
                status="running" if will_run else "skipped",
                primary_tool=tool_hint,
                thinking_summary="Searching verified live sources..." if will_run else "Reusing verified evidence.",
            ).model_dump(),
        }

    yield {
        "event": "status",
        "data": {
            "node": "specialists",
            "message": f"Dispatching {len(refresh_agents) or 0} live specialist(s) in parallel for {constraints.destination}...",
            "elapsed": _elapsed(),
        },
    }

    evidence, verified_urls, corpus_map, spec_traces = await run_specialists_parallel(
        constraints=constraints,
        refresh_agents=refresh_agents,
        existing_evidence=prior_evidence if reuse_prior else {},
        existing_urls=prior_urls if reuse_prior else [],
        existing_corpus=prior_corpus if reuse_prior else {},
        deadline_ts=deadline_ts,
    )
    for st in spec_traces:
        all_traces.append(st)
        thinking_trace.append({"agent": st.display_name, "text": st.thinking_summary})
        yield {"event": "agent_state", "data": st.model_dump()}
        yield {"event": "thinking", "data": {"agent": st.display_name, "text": st.thinking_summary}}
        if st.status != "skipped":
            yield {
                "event": "tool_result",
                "data": {
                    "tool": st.tool_used or st.primary_tool,
                    "output": st.thinking_summary,
                    "is_fallback": st.status == "fallback",
                },
            }

    # Branch 3: Planner Synthesis (fail-closed!)
    yield {
        "event": "status",
        "data": {"node": "planner", "message": "Synthesis Planner structuring verified itinerary...", "elapsed": _elapsed()},
    }
    yield {
        "event": "agent_state",
        "data": AgentTrace(
            agent="planner",
            display_name="Synthesis Planner",
            status="running",
            primary_tool="Groq Synthesis",
            thinking_summary="Building day-by-day schedule strictly from verified sources...",
        ).model_dump(),
    }

    plan, failure, planner_trace, _ = await run_planner(
        constraints=constraints,
        evidence=evidence,
        verified_urls=verified_urls,
        traces=spec_traces,
        query=query,
        prior_plan=prior_plan if reuse_prior else None,
        deadline_ts=deadline_ts,
    )
    all_traces.append(planner_trace)
    thinking_trace.append({"agent": planner_trace.display_name, "text": planner_trace.thinking_summary})
    yield {"event": "agent_state", "data": planner_trace.model_dump()}
    yield {"event": "thinking", "data": {"agent": planner_trace.display_name, "text": planner_trace.thinking_summary}}

    if plan is None and failure is not None:
        fail_md = f"### Unable to build a verified plan\n\n{failure.reason}"
        snapshot = {
            "phase": "failed",
            "constraints": constraints.model_dump(),
            "clarification": None,
            "trip_plan": None,
            "agent_traces": [t.model_dump() for t in all_traces],
            "thinking_trace": thinking_trace,
            "critic_audit": None,
            "error_summary": failure.model_dump(),
            "evidence": evidence,
            "verified_urls": verified_urls,
            "corpus_map": corpus_map,
        }
        persisted = await save_tour_thread_state(thread_id, dict(snapshot), user_id=user_id)
        yield {
            "event": "done",
            "data": {
                "phase": "failed",
                "thread_id": thread_id,
                "content": fail_md,
                "full_text": fail_md,
                "constraints": constraints.model_dump(),
                "clarification": None,
                "trip_plan": None,
                "agent_traces": [t.model_dump() for t in all_traces],
                "thinking_trace": thinking_trace,
                "critic_audit": None,
                "error_summary": failure.model_dump(),
                "state_persisted": persisted,
                "elapsed": _elapsed(),
            },
        }
        return

    # Branch 4: Deterministic Critic Grounding Audit
    yield {
        "event": "status",
        "data": {"node": "critic", "message": "Critic verifying URLs, prices, weather conflicts, and grounding...", "elapsed": _elapsed()},
    }
    audited_plan, audit, critic_failure, critic_trace = await run_critic(
        plan=plan,  # type: ignore[arg-type]
        constraints=constraints,
        evidence=evidence,
        verified_urls=verified_urls,
        corpus_map=corpus_map,
        traces=spec_traces,
        deadline_ts=deadline_ts,
    )
    all_traces.append(critic_trace)
    thinking_trace.append({"agent": critic_trace.display_name, "text": critic_trace.thinking_summary})
    yield {"event": "agent_state", "data": critic_trace.model_dump()}
    yield {"event": "thinking", "data": {"agent": critic_trace.display_name, "text": critic_trace.thinking_summary}}

    if audited_plan is None and critic_failure is not None:
        fail_md = f"### Verification blocked ungrounded output\n\n{critic_failure.reason}"
        snapshot = {
            "phase": "failed",
            "constraints": constraints.model_dump(),
            "clarification": None,
            "trip_plan": None,
            "agent_traces": [t.model_dump() for t in all_traces],
            "thinking_trace": thinking_trace,
            "critic_audit": audit.model_dump(),
            "error_summary": critic_failure.model_dump(),
            "evidence": evidence,
            "verified_urls": verified_urls,
            "corpus_map": corpus_map,
        }
        persisted = await save_tour_thread_state(thread_id, dict(snapshot), user_id=user_id)
        yield {
            "event": "done",
            "data": {
                "phase": "failed",
                "thread_id": thread_id,
                "content": fail_md,
                "full_text": fail_md,
                "constraints": constraints.model_dump(),
                "clarification": None,
                "trip_plan": None,
                "agent_traces": [t.model_dump() for t in all_traces],
                "thinking_trace": thinking_trace,
                "critic_audit": audit.model_dump(),
                "error_summary": critic_failure.model_dump(),
                "state_persisted": persisted,
                "elapsed": _elapsed(),
            },
        }
        return

    assert audited_plan is not None
    snapshot = {
        "phase": "plan",
        "constraints": constraints.model_dump(),
        "clarification": None,
        "trip_plan": audited_plan.model_dump(),
        "agent_traces": [t.model_dump() for t in all_traces],
        "thinking_trace": thinking_trace,
        "critic_audit": audit.model_dump(),
        "error_summary": None,
        "evidence": evidence,
        "verified_urls": verified_urls,
        "corpus_map": corpus_map,
    }
    persisted = await save_tour_thread_state(thread_id, dict(snapshot), user_id=user_id)

    yield {
        "event": "done",
        "data": {
            "phase": "plan",
            "thread_id": thread_id,
            "content": audited_plan.markdown_export,
            "full_text": audited_plan.markdown_export,
            "constraints": constraints.model_dump(),
            "clarification": None,
            "trip_plan": audited_plan.model_dump(),
            "agent_traces": [t.model_dump() for t in all_traces],
            "thinking_trace": thinking_trace,
            "critic_audit": audit.model_dump(),
            "error_summary": None,
            "state_persisted": persisted,
            "elapsed": _elapsed(),
        },
    }
