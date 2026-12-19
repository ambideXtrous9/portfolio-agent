"""Tour Agent Pydantic Schemas."""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field

from backend.app.tour_swarm.schemas import (
    AgentTrace,
    ClarificationRequest,
    CriticAudit,
    FailureInfo,
    TripConstraints,
    TripPlan,
)


class TourPlanRequest(BaseModel):
    query: str = Field(default="", max_length=2000, description="Travel query, e.g. '3 days trip to Munnar from tomorrow'")
    destination: Optional[str] = Field(default=None, max_length=120)
    duration: Optional[int] = Field(default=3, ge=1, le=14)
    session_id: Optional[str] = Field(default=None, max_length=128, description="Optional thread/session ID for conversation continuity")
    constraints: Optional[TripConstraints] = Field(
        default=None,
        description="Structured trip details submitted via inline clarification card",
    )
    skip_clarification: bool = Field(default=False, description="Skip clarification card and proceed with smart defaults")
    action: Literal["query", "clarify_submit", "refine", "retry"] = Field(
        default="query",
        description="Client interaction action for the swarm",
    )


class TourPlanResponse(BaseModel):
    query: str
    thread_id: Optional[str] = None
    phase: Literal["plan", "needs_clarification", "failed"] = "plan"
    destination: str
    duration_days: int
    checkin: str
    checkout: str
    itinerary_markdown: str
    itinerary: Optional[str] = None
    accommodations: List[Dict[str, Any]] = Field(default_factory=list)
    weather_summary: Optional[str] = None
    airbnb_status: str
    execution_time_seconds: float
    constraints: Optional[TripConstraints] = None
    clarification: Optional[ClarificationRequest] = None
    trip_plan: Optional[TripPlan] = None
    agent_traces: List[AgentTrace] = Field(default_factory=list)
    thinking_trace: List[Dict[str, str]] = Field(default_factory=list)
    critic_audit: Optional[CriticAudit] = None
    error_summary: Optional[FailureInfo] = None


class TourThreadStateResponse(BaseModel):
    thread_id: str
    phase: Literal["empty", "plan", "needs_clarification", "failed"] = "empty"
    constraints: Optional[TripConstraints] = None
    clarification: Optional[ClarificationRequest] = None
    trip_plan: Optional[TripPlan] = None
    agent_traces: List[AgentTrace] = Field(default_factory=list)
    thinking_trace: List[Dict[str, str]] = Field(default_factory=list)
    critic_audit: Optional[CriticAudit] = None
    error_summary: Optional[FailureInfo] = None
