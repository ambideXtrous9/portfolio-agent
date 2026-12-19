"""Typed Pydantic contracts for the Autonomous Tour Planner Swarm."""

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


class TripConstraints(BaseModel):
    destination: Optional[str] = Field(default=None, max_length=120)
    origin: Optional[str] = Field(default=None, max_length=120)
    checkin: Optional[str] = Field(default=None, max_length=32)
    checkout: Optional[str] = Field(default=None, max_length=32)
    duration_days: Optional[int] = Field(default=None, ge=1, le=14)
    adults: Optional[int] = Field(default=None, ge=1, le=12)
    children: int = Field(default=0, ge=0, le=10)
    budget_tier: Optional[Literal["budget", "mid", "luxury"]] = None
    budget_max_per_night: Optional[float] = Field(default=None, gt=0)
    total_trip_budget: Optional[float] = Field(default=None, gt=0)
    currency: Optional[str] = Field(default=None, max_length=8)
    interests: List[str] = Field(default_factory=list, max_length=12)
    pace: Optional[Literal["relaxed", "balanced", "packed"]] = None
    dietary: Optional[str] = Field(default=None, max_length=120)
    constraints_notes: Optional[str] = Field(default=None, max_length=400)
    route_bases: List[str] = Field(default_factory=list, max_length=4)


class ClarificationOption(BaseModel):
    label: str
    value: str


class ClarificationField(BaseModel):
    key: str
    label: str
    type: Literal["text", "single_select", "multi_select", "date", "stepper", "number"]
    options: List[ClarificationOption] = Field(default_factory=list)
    default: Any = None
    placeholder: Optional[str] = None
    required: bool = False
    min_value: Optional[int] = None
    max_value: Optional[int] = None


class ClarificationRequest(BaseModel):
    headline: str
    thinking_note: str
    fields: List[ClarificationField] = Field(default_factory=list)
    smart_defaults: Dict[str, Any] = Field(default_factory=dict)


class AgentTrace(BaseModel):
    agent: str
    display_name: str
    status: Literal["pending", "running", "ok", "fallback", "degraded", "skipped"]
    primary_tool: str
    tool_used: Optional[str] = None
    fallback_reason: Optional[str] = None
    latency_ms: int = 0
    thinking_summary: str = ""
    confidence: Literal["high", "medium", "low"] = "medium"
    item_count: int = 0


class WeatherDay(BaseModel):
    date: str
    condition: str = "Forecast"
    temp_max_c: Optional[float] = None
    temp_min_c: Optional[float] = None
    humidity_pct: Optional[float] = None
    wind_kph: Optional[float] = None
    rain_prob_pct: Optional[float] = None
    rain_alert: bool = False
    source: str = "Open-Meteo"


class StayOption(BaseModel):
    name: str
    neighborhood: Optional[str] = None
    description: str = ""
    rating: Optional[float] = None
    reviews_count: Optional[int] = None
    price_per_night: Optional[float] = None
    price_currency: Optional[str] = None
    price_source: Optional[str] = None
    url: Optional[str] = None
    amenities: List[str] = Field(default_factory=list)
    is_primary: bool = False
    is_guide_only: bool = False
    base_location: Optional[str] = None
    nights_label: Optional[str] = None


class ActivitySlot(BaseModel):
    period: Literal["Morning", "Afternoon", "Evening"] = "Morning"
    title: str
    description: str = ""
    neighborhood: Optional[str] = None
    estimated_cost: Optional[float] = None
    cost_currency: Optional[str] = None
    cost_source: Optional[str] = None
    is_outdoor: bool = False
    indoor_alternative: Optional[str] = None
    transport_tip: Optional[str] = None
    url: Optional[str] = None
    rain_swapped: bool = False
    rain_warning: bool = False


class ItineraryDay(BaseModel):
    day_number: int
    date: str
    theme: str
    weather_note: Optional[str] = None
    rain_alert: bool = False
    overnight_base: Optional[str] = None
    stay_action: Optional[Literal["check_in", "stay", "switch_base", "check_out"]] = None
    stay_name: Optional[str] = None
    stay_neighborhood: Optional[str] = None
    stay_price_per_night: Optional[float] = None
    stay_currency: Optional[str] = None
    stay_url: Optional[str] = None
    stay_checkin: Optional[str] = None
    stay_checkout: Optional[str] = None
    transit_from_prev: Optional[str] = None
    transit_url: Optional[str] = None
    slots: List[ActivitySlot] = Field(default_factory=list)


class BudgetLineItem(BaseModel):
    category: Literal["stays", "food", "activities", "transit"]
    label: str
    amount: float
    currency: str
    basis: Literal["verified_listing", "source_estimate"] = "source_estimate"
    source_name: str = ""
    source_url: Optional[str] = None


class BudgetBreakdown(BaseModel):
    currency: str = "USD"
    stays_total: Optional[float] = None
    food_total: Optional[float] = None
    activities_total: Optional[float] = None
    transit_total: Optional[float] = None
    grand_total: Optional[float] = None
    lodging_cap_total: Optional[float] = None
    total_trip_cap: Optional[float] = None
    over_lodging_budget: bool = False
    over_trip_budget: bool = False
    delta_amount: Optional[float] = None
    fx_applied: bool = False
    notes: List[str] = Field(default_factory=list)
    line_items: List[BudgetLineItem] = Field(default_factory=list)


class SourceCitation(BaseModel):
    title: str
    url: str
    source_type: Literal["stay", "experience", "dining", "transit", "budget", "weather", "guide"] = "guide"


class CriticAudit(BaseModel):
    passed: bool = True
    confidence: Literal["high", "medium", "low"] = "medium"
    urls_removed: int = 0
    unverified_prices_removed: int = 0
    ungrounded_items_removed: int = 0
    rain_conflicts_flagged: int = 0
    rain_swaps_applied: int = 0
    fallbacks_used: List[str] = Field(default_factory=list)
    adjustments: List[str] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)


class TripPlan(BaseModel):
    destination: str
    origin: Optional[str] = None
    checkin: str
    checkout: str
    duration_days: int
    adults: int = 2
    children: int = 0
    currency: str = "USD"
    budget_tier: Optional[str] = None
    pace: Optional[str] = None
    headline: str = ""
    overview: str = ""
    weather_summary: str = ""
    weather_days: List[WeatherDay] = Field(default_factory=list)
    stays: List[StayOption] = Field(default_factory=list)
    stays_note: Optional[str] = None
    route_bases: List[str] = Field(default_factory=list)
    base_blocks: List[Dict[str, Any]] = Field(default_factory=list)
    days: List[ItineraryDay] = Field(default_factory=list)
    budget: BudgetBreakdown = Field(default_factory=BudgetBreakdown)
    packing_list: List[str] = Field(default_factory=list)
    transit_tips: List[str] = Field(default_factory=list)
    safety_tips: List[str] = Field(default_factory=list)
    citations: List[SourceCitation] = Field(default_factory=list)
    markdown_export: str = ""


class FailureInfo(BaseModel):
    reason: str
    failed_agents: List[str] = Field(default_factory=list)
    partial_weather: Optional[str] = None
    partial_sources: List[SourceCitation] = Field(default_factory=list)
