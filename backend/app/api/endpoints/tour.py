"""Autonomous Tour Planner API Router backed by the Tour Swarm LangGraph engine."""

import json
import logging
import re
import time
import uuid
from typing import Any, AsyncGenerator, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError
from sse_starlette.sse import EventSourceResponse

from backend.app.api.deps import get_current_active_user, validate_token_and_get_user
from backend.app.config import settings
from backend.app.core.database import db_manager
from backend.app.core.ratelimit import check_rate_limit, rate_limit
from backend.app.schemas.auth import UserResponse
from backend.app.schemas.tour import (
    TourPlanRequest,
    TourPlanResponse,
    TourThreadStateResponse,
)
from backend.app.tour_swarm.graph import (
    load_tour_thread_state,
    run_tour_swarm_events,
    synthesize_clarify_user_message,
)
from backend.app.tour_swarm.schemas import (
    AgentTrace,
    ClarificationRequest,
    CriticAudit,
    FailureInfo,
    TripConstraints,
    TripPlan,
)
from backend.app.tour_swarm.tools import parse_trip_query_fallback

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tour", tags=["Tour Agent"])

# Re-export for backwards compatibility with existing callers and regression tests.
parse_trip_query = parse_trip_query_fallback


def _resolve_user_message(req: TourPlanRequest) -> str:
    raw = (req.query or "").strip()
    if raw:
        return raw
    if req.action in ("clarify_submit", "retry") and (req.constraints is not None or req.skip_clarification):
        return synthesize_clarify_user_message(req.constraints, req.skip_clarification)
    if req.skip_clarification:
        return synthesize_clarify_user_message(req.constraints, True)
    raise HTTPException(status_code=400, detail="Query cannot be empty or whitespace.")


def _origin_allowed(origin: Optional[str]) -> bool:
    if not origin:
        return True
    cleaned = origin.strip().rstrip("/")
    if cleaned in {o.rstrip("/") for o in settings.CORS_ORIGINS}:
        return True
    if settings.CORS_ORIGIN_REGEX and re.fullmatch(settings.CORS_ORIGIN_REGEX, cleaned):
        return True
    return False


async def _persist_turn(thread_id: str, user_msg: str, assistant_msg: str) -> None:
    try:
        history = await db_manager.get_chat_history(thread_id)
        await history.aadd_messages(
            [
                HumanMessage(content=user_msg),
                AIMessage(content=assistant_msg or "Unable to produce a verified plan."),
            ]
        )
    except Exception as exc:
        logger.warning("Tour chat history saving note: %s", type(exc).__name__)


def _build_plan_response(done: Dict[str, Any], query_text: str, elapsed: float) -> TourPlanResponse:
    phase = done.get("phase") or "plan"
    raw_constraints = done.get("constraints") or {}
    raw_plan = done.get("trip_plan")
    trip_plan = TripPlan(**raw_plan) if raw_plan else None
    clarification = ClarificationRequest(**done["clarification"]) if done.get("clarification") else None
    audit = CriticAudit(**done["critic_audit"]) if done.get("critic_audit") else None
    err_info = FailureInfo(**done["error_summary"]) if done.get("error_summary") else None
    traces = [AgentTrace(**t) for t in (done.get("agent_traces") or [])]

    stays_trace = next((t for t in traces if t.agent == "stays"), None)
    if phase == "needs_clarification":
        airbnb_status = "awaiting_clarification"
    elif phase == "failed":
        airbnb_status = "failed"
    else:
        airbnb_status = (stays_trace.tool_used or stays_trace.status) if stays_trace else "unknown"

    md_text = done.get("content") or done.get("full_text") or ""
    if trip_plan is not None:
        dest = trip_plan.destination
        dur = trip_plan.duration_days
        ci = trip_plan.checkin
        co = trip_plan.checkout
        accom = [s.model_dump() for s in trip_plan.stays]
        w_sum = trip_plan.weather_summary
    else:
        dest = ""
        dur = 0
        ci = ""
        co = ""
        accom = []
        w_sum = err_info.partial_weather if err_info else None

    return TourPlanResponse(
        query=query_text,
        thread_id=done.get("thread_id"),
        phase=phase,
        destination=dest,
        duration_days=dur,
        checkin=ci,
        checkout=co,
        itinerary_markdown=md_text,
        itinerary=md_text,
        accommodations=accom,
        weather_summary=w_sum,
        airbnb_status=airbnb_status,
        execution_time_seconds=elapsed,
        constraints=TripConstraints(**raw_constraints) if raw_constraints else None,
        clarification=clarification,
        trip_plan=trip_plan,
        agent_traces=traces,
        thinking_trace=done.get("thinking_trace") or [],
        critic_audit=audit,
        error_summary=err_info,
    )


def _stream_response(
    req: TourPlanRequest,
    user_msg: str,
    current_user: UserResponse,
    thread_id: str,
) -> EventSourceResponse:
    async def event_generator() -> AsyncGenerator[Dict[str, Any], None]:
        done_payload: Optional[Dict[str, Any]] = None
        try:
            async for ev in run_tour_swarm_events(
                query=user_msg,
                thread_id=thread_id,
                user_id=current_user.id,
                submitted_constraints=req.constraints,
                skip_clarification=req.skip_clarification,
                action=req.action,
            ):
                ev_name = ev.get("event", "status")
                ev_data = ev.get("data", {})
                if ev_name == "done":
                    done_payload = ev_data
                yield {"event": ev_name, "data": json.dumps(ev_data, ensure_ascii=False)}

            if done_payload is not None:
                await _persist_turn(thread_id, user_msg, done_payload.get("content") or "")
        except Exception as exc:
            logger.error("Tour SSE stream exception: %s", type(exc).__name__)
            yield {
                "event": "error",
                "data": json.dumps({"message": "Tour planner encountered an unexpected error. Please retry.", "node": "error"}),
            }

    return EventSourceResponse(event_generator())


@router.post("/plan", response_model=TourPlanResponse)
async def generate_tour_plan(
    request: TourPlanRequest,
    http_request: Request,
    current_user: UserResponse = Depends(get_current_active_user),
):
    """Executes the Autonomous Tour Planner Swarm and returns structured JSON + Markdown."""
    rate_limit(http_request, "tour", max_attempts=15, window_seconds=300.0, extra_key=current_user.id)
    user_msg = _resolve_user_message(request)
    thread_id = (request.session_id or "").strip() or str(uuid.uuid4())
    try:
        await db_manager.ensure_thread_access(thread_id, current_user.id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Tour thread not found.") from exc

    t0 = time.monotonic()
    done_payload: Optional[Dict[str, Any]] = None
    async for ev in run_tour_swarm_events(
        query=user_msg,
        thread_id=thread_id,
        user_id=current_user.id,
        submitted_constraints=request.constraints,
        skip_clarification=request.skip_clarification,
        action=request.action,
    ):
        if ev.get("event") == "done":
            done_payload = ev.get("data") or {}

    elapsed = round(time.monotonic() - t0, 2)
    done_payload = done_payload or {"phase": "failed", "thread_id": thread_id, "content": "Tour swarm did not emit a result."}
    await _persist_turn(thread_id, user_msg, done_payload.get("content") or "")
    return _build_plan_response(done_payload, user_msg, elapsed)


@router.post("/stream")
async def stream_tour_sse_post(
    request: TourPlanRequest,
    http_request: Request,
    current_user: UserResponse = Depends(get_current_active_user),
):
    """Primary SSE streaming endpoint accepting structured constraints and clarification submits."""
    rate_limit(http_request, "tour", max_attempts=15, window_seconds=300.0, extra_key=current_user.id)
    user_msg = _resolve_user_message(request)
    thread_id = (request.session_id or "").strip() or str(uuid.uuid4())
    try:
        await db_manager.ensure_thread_access(thread_id, current_user.id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Tour thread not found.") from exc
    return _stream_response(request, user_msg, current_user, thread_id)


@router.get("/stream")
async def stream_tour_sse(
    http_request: Request,
    query: str = Query(..., min_length=1, max_length=2000),
    session_id: Optional[str] = Query(default=None, max_length=128),
    skip_clarification: bool = False,
    current_user: UserResponse = Depends(get_current_active_user),
):
    """Backwards-compatible GET SSE streaming endpoint."""
    rate_limit(http_request, "tour", max_attempts=15, window_seconds=300.0, extra_key=current_user.id)
    req = TourPlanRequest(
        query=query,
        session_id=session_id,
        skip_clarification=skip_clarification,
    )
    user_msg = _resolve_user_message(req)
    thread_id = (req.session_id or "").strip() or str(uuid.uuid4())
    try:
        await db_manager.ensure_thread_access(thread_id, current_user.id)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="Tour thread not found.") from exc
    return _stream_response(req, user_msg, current_user, thread_id)


@router.get("/threads/{thread_id}/state", response_model=TourThreadStateResponse)
async def get_tour_thread_state(
    thread_id: str,
    current_user: UserResponse = Depends(get_current_active_user),
):
    """Read-only endpoint returning the latest structured swarm state for an owned thread."""
    owner = await db_manager.get_thread_owner(thread_id)
    if not owner or str(owner) != str(current_user.id):
        raise HTTPException(status_code=404, detail="Tour thread not found.")

    snap = await load_tour_thread_state(thread_id)
    if not snap:
        raise HTTPException(status_code=404, detail="Tour thread state not found.")

    return TourThreadStateResponse(
        thread_id=thread_id,
        phase=snap.get("phase") or "empty",
        constraints=TripConstraints(**snap["constraints"]) if snap.get("constraints") else None,
        clarification=ClarificationRequest(**snap["clarification"]) if snap.get("clarification") else None,
        trip_plan=TripPlan(**snap["trip_plan"]) if snap.get("trip_plan") else None,
        agent_traces=[AgentTrace(**t) for t in (snap.get("agent_traces") or [])],
        thinking_trace=snap.get("thinking_trace") or [],
        critic_audit=CriticAudit(**snap["critic_audit"]) if snap.get("critic_audit") else None,
        error_summary=FailureInfo(**snap["error_summary"]) if snap.get("error_summary") else None,
    )


@router.websocket("/ws")
async def websocket_tour(websocket: WebSocket):
    """Real-time WebSocket endpoint running the Tour Swarm with mandatory handshake auth."""
    await websocket.accept()

    origin = websocket.headers.get("origin")
    if not _origin_allowed(origin):
        await websocket.send_json({"type": "error", "message": "Origin not allowed."})
        await websocket.close(code=4403)
        return

    token = websocket.query_params.get("token") or websocket.cookies.get("access_token")
    user = None
    if token:
        try:
            user = await validate_token_and_get_user(token)
        except Exception:
            user = None

    if user is None:
        await websocket.send_json({"type": "error", "message": "Authentication required. Invalid or expired token."})
        await websocket.close(code=4401)
        return

    try:
        while True:
            data = await websocket.receive_json()
            try:
                check_rate_limit(f"tour:{user.id}", max_attempts=15, window_seconds=300.0)
            except HTTPException:
                await websocket.send_json({"type": "error", "message": "Too many attempts. Please try again later."})
                continue

            raw_constraints = data.get("constraints")
            try:
                parsed_constraints = TripConstraints(**raw_constraints) if isinstance(raw_constraints, dict) else None
                req = TourPlanRequest(
                    query=str(data.get("query") or data.get("prompt") or ""),
                    session_id=data.get("thread_id") or data.get("session_id"),
                    constraints=parsed_constraints,
                    skip_clarification=bool(data.get("skip_clarification")),
                    action=data.get("action") if data.get("action") in ("query", "clarify_submit", "refine", "retry") else "query",
                )
            except ValidationError:
                await websocket.send_json({"type": "error", "message": "Invalid tour request payload or constraints."})
                continue

            try:
                user_msg = _resolve_user_message(req)
            except HTTPException:
                await websocket.send_json({"type": "error", "message": "Empty query received"})
                continue

            thread_id = (req.session_id or "").strip() or str(uuid.uuid4())
            try:
                await db_manager.ensure_thread_access(thread_id, user.id)
            except PermissionError:
                await websocket.send_json({"type": "error", "message": "Tour thread not found."})
                continue

            done_payload: Optional[Dict[str, Any]] = None
            async for ev in run_tour_swarm_events(
                query=user_msg,
                thread_id=thread_id,
                user_id=user.id,
                submitted_constraints=req.constraints,
                skip_clarification=req.skip_clarification,
                action=req.action,
            ):
                ev_name = ev.get("event", "status")
                ev_data = ev.get("data", {})
                if ev_name == "done":
                    done_payload = ev_data
                await websocket.send_json({"type": ev_name, **ev_data})

            if done_payload is not None:
                await _persist_turn(thread_id, user_msg, done_payload.get("content") or "")
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("Tour WebSocket exception: %s", type(exc).__name__)
        try:
            await websocket.send_json({"type": "error", "message": "Tour planner error. Please retry."})
        except Exception:
            pass
