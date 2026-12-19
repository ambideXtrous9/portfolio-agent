"""Real-data async tool adapters with explicit fallback chains for the Tour Swarm.

Every adapter:
- Uses per-call httpx.AsyncClient with bounded timeouts (event-loop safe on Vercel).
- Records only normalized https:// URLs actually returned by the upstream tool.
- Never fabricates listings, ratings, prices, or forecasts when tools fail.
"""

import asyncio
import datetime
import logging
import os
import re
import shutil
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlsplit

import httpx

from backend.app.config import settings
from backend.app.core.mcp import get_airbnb_tools
from backend.app.tour_swarm.schemas import AgentTrace, BudgetLineItem, WeatherDay

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)
_FX_TIMEOUT = httpx.Timeout(5.0, connect=3.0)
_TAVILY_SEARCH_URL = "https://api.tavily.com/search"
_WIKIVOYAGE_API_URL = "https://en.wikivoyage.org/w/api.php"
_WIKIPEDIA_SUMMARY_URL = "https://en.wikipedia.org/api/rest_v1/page/summary"
_OPEN_METEO_GEO_URL = "https://geocoding-api.open-meteo.com/v1/search"
_OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
_WEATHERAPI_URL = "https://api.weatherapi.com/v1/forecast.json"
_FRANKFURTER_URL = "https://api.frankfurter.app/latest"
_USER_AGENT = "ambideXtrous-AI-Portfolio-TourSwarm/1.0 (https://sushovan-ai-portfolio.vercel.app)"

# Canonical disambiguation for destinations where Open-Meteo top-1 returns the wrong city/country.
# Tuple: (search_name, country_code, optional admin1_substring)
_CANONICAL_GEO: Dict[str, Tuple[str, str, Optional[str]]] = {
    "goa": ("Panaji", "IN", "Goa"),
    "manali": ("Manali", "IN", "Himachal Pradesh"),
    "bali": ("Denpasar", "ID", "Bali"),
    "kerala": ("Kochi", "IN", "Kerala"),
    "kashmir": ("Srinagar", "IN", None),
    "ladakh": ("Leh", "IN", None),
    "sikkim": ("Gangtok", "IN", "Sikkim"),
    "meghalaya": ("Shillong", "IN", "Meghalaya"),
    "rajasthan": ("Jaipur", "IN", "Rajasthan"),
    "himachal": ("Shimla", "IN", "Himachal Pradesh"),
    "himachal pradesh": ("Shimla", "IN", "Himachal Pradesh"),
    "uttarakhand": ("Dehradun", "IN", "Uttarakhand"),
    "andaman": ("Port Blair", "IN", None),
    "coorg": ("Madikeri", "IN", "Karnataka"),
    "spiti": ("Kaza", "IN", "Himachal Pradesh"),
    "wayanad": ("Kalpetta", "IN", "Kerala"),
    "switzerland": ("Zurich", "CH", None),
}

_NON_LOCATION_WORDS = {
    "find", "search", "plan", "create", "build", "make", "give", "show", "suggest",
    "explore", "exploration", "cultural", "scenic", "beachfront", "beach", "mountain",
    "mountains", "weekend", "getaway", "retreat", "vacation", "holiday", "trip", "tour",
    "guide", "itinerary", "travel", "days", "day", "night", "nights", "week", "tomorrow",
    "next", "from", "for", "with", "under", "above", "around", "near", "into", "somewhere",
    "anywhere", "warm", "cold", "sunny", "surprise", "random", "nice", "good", "stay",
    "stays", "hotel", "hotels", "airbnb", "accommodations", "accommodation", "booking",
    "cheap", "best", "luxury", "budget", "breakdown", "live", "availability", "weather",
    "forecast", "train", "trains", "routes", "route", "adults", "adult", "kids",
    "children", "guests", "couple", "family", "solo", "and", "the", "per", "me", "my",
    "need", "want", "looking", "help", "food", "vegetarian", "vegan", "focus", "swap",
    "change", "switch", "keep", "add", "remove", "replace", "refine", "update", "adjust",
    "only", "more", "less", "cheaper", "better", "dining", "restaurant", "restaurants",
    "cafe", "cafes", "indoor", "outdoor", "please", "prefer", "rainy", "lower", "higher",
}

_INDIA_PLACE_HINTS = {
    "india", "goa", "munnar", "manali", "rishikesh", "shimla", "jaipur", "udaipur",
    "jodhpur", "kerala", "kochi", "alleppey", "varkala", "wayanad", "ooty", "coorg",
    "ladakh", "leh", "srinagar", "kashmir", "darjeeling", "gangtok", "sikkim", "shillong",
    "meghalaya", "assam", "kolkata", "mumbai", "delhi", "bangalore", "bengaluru",
    "hyderabad", "chennai", "pune", "varanasi", "agra", "amritsar", "pondicherry",
    "puducherry", "andaman", "havelock", "gokarna", "hampi", "mysore", "mysuru",
    "kodaikanal", "lonavala", "mahabaleshwar", "nainital", "mussoorie", "kasol",
    "dharamshala", "spiti", "gujarat", "rajasthan", "himachal", "uttarakhand",
}

_CURRENCY_PATTERNS: List[Tuple[str, re.Pattern]] = [
    ("INR", re.compile(r"(?:₹|\bINR\b|\bRs\.?\b)", re.IGNORECASE)),
    ("CHF", re.compile(r"\bCHF\b", re.IGNORECASE)),
    ("EUR", re.compile(r"(?:€|\bEUR\b)", re.IGNORECASE)),
    ("GBP", re.compile(r"(?:£|\bGBP\b)", re.IGNORECASE)),
    ("JPY", re.compile(r"(?:¥|\bJPY\b|\byen\b)", re.IGNORECASE)),
    ("USD", re.compile(r"(?:\$|\bUSD\b)", re.IGNORECASE)),
]

_PRICE_EXTRACT_RE = re.compile(
    r"(?:(?P<sym>₹|€|£|\$|¥|INR|USD|EUR|CHF|GBP|JPY|Rs\.?)\s*(?P<amt1>\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?))"
    r"|(?:(?P<amt2>\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?P<suf>INR|USD|EUR|CHF|GBP|JPY))",
    re.IGNORECASE,
)

_SYM_TO_CUR = {
    "₹": "INR",
    "rs": "INR",
    "rs.": "INR",
    "inr": "INR",
    "$": "USD",
    "usd": "USD",
    "€": "EUR",
    "eur": "EUR",
    "£": "GBP",
    "gbp": "GBP",
    "¥": "JPY",
    "jpy": "JPY",
    "chf": "CHF",
}

_fx_cache: Dict[str, Dict[str, Any]] = {}


def normalize_verified_url(raw_url: Any) -> Optional[str]:
    """Accepts only well-formed https:// URLs without credentials or control chars."""
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 1024 or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return cleaned.rstrip("/")


def detect_destination_strict(query: str) -> str:
    """Extracts an explicitly named destination, returning '' when the query is vague/ambiguous."""
    if not query:
        return ""
    if re.search(r"\b(somewhere|anywhere|surprise|random|where should|suggest a place)\b", query, re.IGNORECASE):
        # Still allow explicit country/city after prepositions like "somewhere in Kerala"
        explicit_in = re.search(r"\b(?:in|to)\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)", query)
        if not explicit_in:
            return ""
        words = [w for w in explicit_in.group(1).split() if w.lower() not in _NON_LOCATION_WORDS]
        return " ".join(words)

    prep_match = re.search(
        r"\b(?:in|to|near|at|visit|visiting|around)\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)",
        query,
    )
    if prep_match:
        cand_words = [w for w in prep_match.group(1).split() if w.lower() not in _NON_LOCATION_WORDS]
        if cand_words:
            return " ".join(cand_words)

    tokens = re.findall(r"[A-Za-z]+", query)
    cap_candidates = [
        t for t in tokens if len(t) > 2 and t[0].isupper() and t.lower() not in _NON_LOCATION_WORDS
    ]
    if cap_candidates:
        return " ".join(cap_candidates[:2])
    return ""


def parse_trip_query_fallback(query: str) -> Tuple[str, str, str, int]:
    """Backwards-compatible parser matching the original parse_trip_query contract."""
    today = datetime.date.today()
    checkin = today + datetime.timedelta(days=1)

    days_match = re.search(r"(\d+)\s*[-\s]?days?", query, re.IGNORECASE)
    if days_match:
        duration = max(1, min(14, int(days_match.group(1))))
    elif re.search(r"\bweekend\b", query, re.IGNORECASE):
        duration = 3
    else:
        duration = 3
    checkout = checkin + datetime.timedelta(days=duration)

    location = detect_destination_strict(query)
    if not location:
        tokens = re.findall(r"[A-Za-z]+", query)
        remaining = [t.capitalize() for t in tokens if len(t) > 2 and t.lower() not in _NON_LOCATION_WORDS]
        location = " ".join(remaining[:2]) if remaining else "Munnar"

    return location, checkin.strftime("%Y-%m-%d"), checkout.strftime("%Y-%m-%d"), duration


def detect_currency(query: str, destination: Optional[str] = None) -> str:
    """Infers currency from explicit mention, else INR for Indian destinations and USD otherwise."""
    text = query or ""
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(text):
            return code
    dest_tokens = set(re.findall(r"[a-z]+", (destination or "").lower()))
    if dest_tokens & _INDIA_PLACE_HINTS:
        return "INR"
    return "USD"


def extract_verified_prices(text: str) -> List[Tuple[float, str]]:
    """Extracts verbatim (amount, currency_code) pairs present in a fetched tool snippet."""
    found: List[Tuple[float, str]] = []
    if not text:
        return found
    for match in _PRICE_EXTRACT_RE.finditer(text):
        raw_cur = (match.group("sym") or match.group("suf") or "").strip().lower()
        cur = _SYM_TO_CUR.get(raw_cur)
        raw_amt = (match.group("amt1") or match.group("amt2") or "").replace(",", "")
        if not cur or not raw_amt:
            continue
        try:
            amt = float(raw_amt)
        except ValueError:
            continue
        if amt <= 0:
            continue
        found.append((amt, cur))
    return found


def extract_budget_tier(query: str) -> Optional[str]:
    q = (query or "").lower()
    if any(k in q for k in ("luxury", "5-star", "5 star", "premium", "upscale", "boutique villa")):
        return "luxury"
    if any(k in q for k in ("budget", "cheap", "backpack", "hostel", "affordable", "low cost")):
        return "budget"
    if any(k in q for k in ("mid-range", "midrange", "moderate", "comfort")):
        return "mid"
    return None


def extract_budget_cap_per_night(query: str) -> Optional[float]:
    q = query or ""
    m = re.search(
        r"(?:under|below|max|within|upto|up to)\s*(?:₹|rs\.?|inr|\$|usd|€|eur|£|gbp|chf|¥)?\s*(\d[\d,]*(?:\.\d+)?)\s*(?:/|\s*per\s*)?(?:night|nt)?",
        q,
        re.IGNORECASE,
    )
    if not m:
        return None
    tail = q[m.end() :]
    if re.match(r"^\s*(?:total|trip|overall|all[- ]in|package)\b", tail, re.IGNORECASE):
        return None
    raw = m.group(1).replace(",", "")
    try:
        val = float(raw)
    except ValueError:
        return None
    # Distinguish obvious per-night caps from tiny counts (e.g. "under 2 hours")
    segment = m.group(0).lower()
    if any(k in segment for k in ("night", "nt", "₹", "$", "€", "£", "rs", "inr", "usd", "eur", "chf")):
        return val if val > 0 else None
    return None


def extract_adults(query: str) -> Optional[int]:
    q = (query or "").lower()
    m = re.search(r"(\d+)\s*(?:adults?|people|persons?|travelers?|travellers?|guests?)", q)
    if m:
        return max(1, min(12, int(m.group(1))))
    if "solo" in q or "just me" in q:
        return 1
    if "couple" in q or "honeymoon" in q:
        return 2
    return None


def extract_interests(query: str) -> List[str]:
    q = (query or "").lower()
    mapping = {
        "beach": ("beach", "coastal", "sea", "island", "surf"),
        "culture": ("culture", "cultural", "museum", "heritage", "temple", "history", "historic", "art"),
        "food": ("food", "dining", "cafe", "street food", "culinary", "restaurant", "eat"),
        "nature": ("nature", "mountain", "trek", "hike", "forest", "lake", "scenic", "wildlife"),
        "nightlife": ("nightlife", "party", "bar", "pub", "club"),
        "adventure": ("adventure", "rafting", "diving", "scuba", "paragliding", "ski"),
        "wellness": ("wellness", "spa", "yoga", "retreat", "ayurveda"),
        "family": ("family", "kids", "children", "theme park"),
    }
    hits = [tag for tag, words in mapping.items() if any(w in q for w in words)]
    return hits


def extract_pace(query: str) -> Optional[str]:
    q = (query or "").lower()
    if any(k in q for k in ("relaxed", "slow", "chill", "easygoing", "laid-back")):
        return "relaxed"
    if any(k in q for k in ("packed", "fast", "everything", "intensive")):
        return "packed"
    if "balanced" in q:
        return "balanced"
    return None


async def convert_currency(amount: float, from_currency: str, to_currency: str) -> Optional[float]:
    """Converts currency via Frankfurter (ECB daily rates, no key). Returns None on failure."""
    src = (from_currency or "").upper().strip()
    dst = (to_currency or "").upper().strip()
    if not src or not dst:
        return None
    if src == dst:
        return round(float(amount), 2)

    today_prefix = datetime.date.today().isoformat()
    today_key = f"{today_prefix}:{src}"
    cached = _fx_cache.get(today_key)
    rates: Optional[Dict[str, float]] = None
    if cached:
        rates = cached.get("rates")
    else:
        # Evict stale dates so long-lived containers never grow unbounded
        for stale_k in [k for k in list(_fx_cache.keys()) if not k.startswith(today_prefix)]:
            _fx_cache.pop(stale_k, None)
        try:
            async with httpx.AsyncClient(timeout=_FX_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
                resp = await client.get(_FRANKFURTER_URL, params={"from": src})
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and isinstance(data.get("rates"), dict):
                        rates = data["rates"]
                        _fx_cache[today_key] = {"rates": rates}
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("FX lookup unavailable (%s->%s): %s", src, dst, type(exc).__name__)
            return None

    rate = rates.get(dst) if rates else None
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate <= 0:
        return None
    return round(float(amount) * float(rate), 2)


_TAVILY_EXCLUDED_DOMAINS = [
    "instagram.com",
    "facebook.com",
    "pinterest.com",
    "tiktok.com",
    "slideshare.net",
    "youtube.com",
    "quora.com",
]


async def _tavily_search(
    client: httpx.AsyncClient,
    query: str,
    max_results: int = 5,
    include_domains: Optional[List[str]] = None,
) -> List[Dict[str, str]]:
    """Queries Tavily Search API over HTTPS (no SDK dependency)."""
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("TAVILY_API_KEY not configured")
    body: Dict[str, Any] = {
        "api_key": api_key,
        "query": query,
        "search_depth": "basic",
        "max_results": max_results,
        "include_answer": False,
    }
    if include_domains:
        body["include_domains"] = include_domains
    else:
        body["exclude_domains"] = _TAVILY_EXCLUDED_DOMAINS
    resp = await client.post(_TAVILY_SEARCH_URL, json=body)
    if resp.status_code != 200:
        raise RuntimeError(f"Tavily HTTP {resp.status_code}")
    data = resp.json()
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return []
    cleaned: List[Dict[str, str]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        url = normalize_verified_url(item.get("url"))
        title = str(item.get("title") or "").strip()
        content = str(item.get("content") or "").strip()
        if url and title:
            cleaned.append({"title": title[:160], "url": url, "content": content[:600]})
    return cleaned


async def _fetch_wikivoyage_extract(
    client: httpx.AsyncClient,
    destination: str,
) -> Tuple[Optional[str], Optional[str]]:
    """Fetches plain-text Wikivoyage travel guide extract and canonical HTTPS URL."""
    params = {
        "action": "query",
        "prop": "extracts",
        "explaintext": "1",
        "redirects": "1",
        "titles": destination,
        "format": "json",
    }
    resp = await client.get(_WIKIVOYAGE_API_URL, params=params)
    if resp.status_code != 200:
        return None, None
    data = resp.json()
    pages = (data.get("query") or {}).get("pages") or {}
    for page_id, page in pages.items():
        if str(page_id) == "-1" or not isinstance(page, dict):
            continue
        extract = str(page.get("extract") or "").strip()
        title = str(page.get("title") or destination).strip().replace(" ", "_")
        if extract:
            url = normalize_verified_url(f"https://en.wikivoyage.org/wiki/{quote(title)}")
            return extract, url
    return None, None


def _slice_wikivoyage_section(full_text: str, section_names: Tuple[str, ...], max_chars: int = 1000) -> str:
    """Extracts one or more top-level Wikivoyage sections (== Sleep ==, == See ==, etc.)."""
    if not full_text:
        return ""
    parts: List[str] = []
    for sec in section_names:
        pat = re.compile(rf"==\s*{re.escape(sec)}\s*==\s*(.*?)(?=\n==\s*[^=]|\Z)", re.IGNORECASE | re.DOTALL)
        m = pat.search(full_text)
        if m and m.group(1).strip():
            parts.append(f"{sec}: {m.group(1).strip()[:max_chars]}")
    return "\n\n".join(parts)[: max_chars * 2]


async def _fetch_wikipedia_summary(
    client: httpx.AsyncClient,
    destination: str,
) -> Tuple[Optional[str], Optional[str]]:
    url = f"{_WIKIPEDIA_SUMMARY_URL}/{quote(destination.replace(' ', '_'))}"
    resp = await client.get(url)
    if resp.status_code != 200:
        return None, None
    data = resp.json()
    if not isinstance(data, dict):
        return None, None
    extract = str(data.get("extract") or "").strip()
    page_url = normalize_verified_url(((data.get("content_urls") or {}).get("desktop") or {}).get("page"))
    return (extract or None), page_url


def _format_source_domain(url: str) -> str:
    try:
        host = (urlsplit(url).hostname or "").lower()
        return host.removeprefix("www.") or "web"
    except Exception:
        return "web"


def _pick_best_geo_result(
    results: List[Dict[str, Any]],
    target_name: str,
    want_cc: Optional[str] = None,
    want_admin1: Optional[str] = None,
    prefer_india: bool = False,
) -> Optional[Dict[str, Any]]:
    """Selects the best geocoding candidate instead of blindly taking Open-Meteo top-1."""
    if not results:
        return None
    t_low = target_name.strip().lower()
    # 1. Exact normalized match (strip diacritics via ASCII fold fallback)
    def _fold(s: str) -> str:
        import unicodedata
        return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii").strip().lower()

    t_fold = _fold(t_low)
    exact = [r for r in results if isinstance(r, dict) and _fold(str(r.get("name") or "")) == t_fold]
    pool = exact if exact else [r for r in results if isinstance(r, dict)]
    if not pool:
        return None

    if want_cc:
        cc_hits = [r for r in pool if str(r.get("country_code") or "").upper() == want_cc.upper()]
        if cc_hits:
            pool = cc_hits
        else:
            return None
    elif prefer_india:
        in_hits = [r for r in pool if str(r.get("country_code") or "").upper() == "IN"]
        if in_hits:
            pool = in_hits

    if want_admin1:
        adm_low = want_admin1.lower()
        adm_hits = [r for r in pool if adm_low in str(r.get("admin1") or "").lower()]
        if adm_hits:
            pool = adm_hits
        else:
            return None

    # Rank strictly by population descending (safe numeric check)
    def _pop(r: Dict[str, Any]) -> int:
        p = r.get("population")
        return int(p) if isinstance(p, (int, float)) and not isinstance(p, bool) else 0

    pool.sort(key=_pop, reverse=True)
    best = pool[0]
    if best.get("latitude") is None or best.get("longitude") is None:
        return None
    return best


async def _resolve_place_coords(
    client: httpx.AsyncClient,
    destination: str,
) -> Optional[Dict[str, Any]]:
    """Disambiguates destination via canonical map -> Open-Meteo (count=10) -> Nominatim."""
    dest_clean = (destination or "").strip()
    if not dest_clean:
        return None
    dest_low = dest_clean.lower()
    canonical = _CANONICAL_GEO.get(dest_low)
    prefer_in = bool(set(re.findall(r"[a-z]+", dest_low)) & _INDIA_PLACE_HINTS)

    search_plan: List[Tuple[str, Optional[str], Optional[str]]] = []
    if canonical:
        search_plan.append((canonical[0], canonical[1], canonical[2]))
    else:
        search_plan.append((dest_clean, None, None))
        for tok in dest_clean.split():
            if len(tok) > 2 and tok.lower() != dest_low:
                canon_tok = _CANONICAL_GEO.get(tok.lower())
                if canon_tok:
                    search_plan.append((canon_tok[0], canon_tok[1], canon_tok[2]))

    for cand, want_cc, want_admin1 in search_plan:
        try:
            geo = await client.get(
                _OPEN_METEO_GEO_URL,
                params={"name": cand, "count": 10, "language": "en", "format": "json"},
            )
            if geo.status_code == 200:
                results = (geo.json() or {}).get("results") or []
                best = _pick_best_geo_result(
                    results,
                    target_name=cand,
                    want_cc=want_cc,
                    want_admin1=want_admin1,
                    prefer_india=prefer_in,
                )
                if best:
                    return {
                        "name": best.get("name") or dest_clean,
                        "country": best.get("country") or "",
                        "latitude": best["latitude"],
                        "longitude": best["longitude"],
                    }
        except (httpx.HTTPError, ValueError):
            pass

    # Fallback: OpenStreetMap Nominatim (bounded limit=1, proper User-Agent)
    try:
        nom_query = f"{canonical[0]}, {canonical[2] or ''}, {canonical[1]}".replace(", ,", ",") if canonical else (
            f"{dest_clean}, India" if prefer_in and "india" not in dest_low else dest_clean
        )
        n_resp = await client.get(
            _NOMINATIM_URL,
            params={"q": nom_query, "format": "json", "limit": 1},
        )
        if n_resp.status_code == 200:
            rows = n_resp.json()
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                lat = float(rows[0]["lat"])
                lon = float(rows[0]["lon"])
                disp = str(rows[0].get("display_name") or dest_clean).split(",")
                short_name = disp[0].strip() or dest_clean
                country = disp[-1].strip() if len(disp) > 1 else ""
                return {"name": short_name, "country": country, "latitude": lat, "longitude": lon}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        pass
    return None


# ─────────────────────────────────────────────────────────────────────────────
# 1. Weather & Climate Specialist Adapter
# ─────────────────────────────────────────────────────────────────────────────
async def fetch_weather_evidence(
    destination: str,
    checkin: str,
    checkout: str,
    duration_days: int,
) -> Tuple[Dict[str, Any], List[str], str, AgentTrace]:
    t0 = time.monotonic()
    verified_urls: List[str] = []
    today = datetime.date.today()
    days_out = 1
    try:
        ci_date = datetime.date.fromisoformat(checkin)
        days_out = (ci_date - today).days
    except ValueError:
        ci_date = today + datetime.timedelta(days=1)

    api_key = settings.WEATHER_API_KEY.strip()
    primary_tool = "WeatherAPI" if api_key else "Open-Meteo"

    # Honest past-date guard (never misreport as "Weather providers unreachable")
    if (days_out + max(1, duration_days)) <= 0:
        msg = f"Start date ({checkin}) is in the past, so live weather forecast is not applicable."
        trace = AgentTrace(
            agent="weather",
            display_name="Weather & Climate",
            status="fallback",
            primary_tool=primary_tool,
            tool_used="Date Check (past)",
            fallback_reason="Start date is in the past",
            latency_ms=int((time.monotonic() - t0) * 1000),
            thinking_summary="Skipped live forecast because the requested trip dates have already passed.",
            confidence="low",
            item_count=0,
        )
        return {"weather_days": [], "summary": msg}, verified_urls, msg, trace

    beyond_horizon = (days_out + duration_days) > 14

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        # 1. WeatherAPI (when configured & inside forecast horizon)
        if api_key and not beyond_horizon:
            try:
                forecast_n = max(1, min(14, days_out + duration_days))
                resp = await client.get(
                    _WEATHERAPI_URL,
                    params={"key": api_key, "q": destination, "days": forecast_n, "aqi": "no", "alerts": "yes"},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    f_days = ((data.get("forecast") or {}).get("forecastday") or [])
                    weather_days: List[WeatherDay] = []
                    for fd in f_days:
                        d_str = fd.get("date", "")
                        if d_str < checkin or d_str >= checkout:
                            continue
                        det = fd.get("day") or {}
                        rain_prob = det.get("daily_chance_of_rain")
                        try:
                            rain_f = float(rain_prob) if rain_prob is not None and not isinstance(rain_prob, bool) else None
                        except (TypeError, ValueError):
                            rain_f = None
                        weather_days.append(
                            WeatherDay(
                                date=d_str,
                                condition=str((det.get("condition") or {}).get("text") or "Forecast"),
                                temp_max_c=det.get("maxtemp_c"),
                                temp_min_c=det.get("mintemp_c"),
                                humidity_pct=det.get("avghumidity"),
                                wind_kph=det.get("maxwind_kph"),
                                rain_prob_pct=rain_f,
                                rain_alert=bool(rain_f is not None and rain_f >= 55),
                                source="WeatherAPI",
                            )
                        )
                    if weather_days:
                        summary = f"Live WeatherAPI forecast retrieved for {destination} ({len(weather_days)} trip days)."
                        trace = AgentTrace(
                            agent="weather",
                            display_name="Weather & Climate",
                            status="ok",
                            primary_tool=primary_tool,
                            tool_used="WeatherAPI",
                            latency_ms=int((time.monotonic() - t0) * 1000),
                            thinking_summary=f"Checked WeatherAPI live forecast across {checkin} to {checkout}; {sum(1 for d in weather_days if d.rain_alert)} rain-alert day(s).",
                            confidence="high",
                            item_count=len(weather_days),
                        )
                        return {"weather_days": [d.model_dump() for d in weather_days], "summary": summary}, verified_urls, summary, trace
            except (httpx.HTTPError, ValueError) as exc:
                logger.info("WeatherAPI failed for %s: %s", destination, type(exc).__name__)

        # 2. Disambiguated Geocoding (canonical map -> Open-Meteo count=10 -> Nominatim) + Forecast
        try:
            place = await _resolve_place_coords(client, destination)

            if place and not beyond_horizon:
                lat, lon = place["latitude"], place["longitude"]
                resolved = f"{place.get('name', destination)}, {place.get('country', '')}".strip(", ")
                f_days_req = max(1, min(14, max(days_out, 0) + duration_days))
                w_resp = await client.get(
                    _OPEN_METEO_FORECAST_URL,
                    params={
                        "latitude": lat,
                        "longitude": lon,
                        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,wind_speed_10m_max",
                        "timezone": "auto",
                        "forecast_days": f_days_req,
                    },
                )
                if w_resp.status_code == 200:
                    daily = (w_resp.json() or {}).get("daily") or {}
                    times = daily.get("time") or []
                    t_max = daily.get("temperature_2m_max") or []
                    t_min = daily.get("temperature_2m_min") or []
                    rain_p = daily.get("precipitation_probability_max") or []
                    winds = daily.get("wind_speed_10m_max") or []
                    weather_days = []
                    for i, d_str in enumerate(times):
                        if d_str < checkin or d_str >= checkout:
                            continue
                        r_val = float(rain_p[i]) if i < len(rain_p) and rain_p[i] is not None else None
                        rain_alert = bool(r_val is not None and r_val >= 55)
                        cond = "Likely Rain" if rain_alert else ("Scattered Showers" if (r_val or 0) >= 30 else "Dry / Clear")
                        weather_days.append(
                            WeatherDay(
                                date=d_str,
                                condition=cond,
                                temp_max_c=t_max[i] if i < len(t_max) else None,
                                temp_min_c=t_min[i] if i < len(t_min) else None,
                                wind_kph=winds[i] if i < len(winds) else None,
                                rain_prob_pct=r_val,
                                rain_alert=rain_alert,
                                source="Open-Meteo",
                            )
                        )
                    if weather_days:
                        fb_reason = "WeatherAPI unavailable or unset; used Open-Meteo" if api_key else None
                        summary = f"Live Open-Meteo forecast for {resolved} ({len(weather_days)} trip days)."
                        trace = AgentTrace(
                            agent="weather",
                            display_name="Weather & Climate",
                            status="fallback" if api_key else "ok",
                            primary_tool=primary_tool,
                            tool_used="Open-Meteo",
                            fallback_reason=fb_reason,
                            latency_ms=int((time.monotonic() - t0) * 1000),
                            thinking_summary=f"Resolved {resolved} via Open-Meteo; {sum(1 for d in weather_days if d.rain_alert)} rain-alert day(s) (>=55% precip).",
                            confidence="high",
                            item_count=len(weather_days),
                        )
                        return {
                            "weather_days": [d.model_dump() for d in weather_days],
                            "summary": summary,
                            "coords": {"lat": lat, "lon": lon, "resolved": resolved},
                        }, verified_urls, summary, trace

            if place and beyond_horizon:
                resolved = f"{place.get('name', destination)}, {place.get('country', '')}".strip(", ")
                msg = (
                    f"Trip dates ({checkin} to {checkout}) are beyond the 14-day live forecast window for {resolved}. "
                    "No forecasted temperatures are shown to avoid inaccurate guesses — re-check within 14 days of departure."
                )
                trace = AgentTrace(
                    agent="weather",
                    display_name="Weather & Climate",
                    status="fallback",
                    primary_tool=primary_tool,
                    tool_used="Geocoding (horizon exceeded)",
                    fallback_reason="Trip dates exceed 14-day live forecast window",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary="Skipped forecast numbers because trip dates are >14 days out.",
                    confidence="low",
                    item_count=0,
                )
                return {"weather_days": [], "summary": msg, "coords": {"lat": place["latitude"], "lon": place["longitude"], "resolved": resolved}}, verified_urls, msg, trace
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("Open-Meteo failed for %s: %s", destination, type(exc).__name__)

    msg = f"Live weather forecast unavailable for {destination}. No estimated temperatures are shown."
    trace = AgentTrace(
        agent="weather",
        display_name="Weather & Climate",
        status="degraded",
        primary_tool=primary_tool,
        tool_used="none",
        fallback_reason="Weather providers unreachable",
        latency_ms=int((time.monotonic() - t0) * 1000),
        thinking_summary="Could not reach weather APIs; withheld weather numbers rather than guessing.",
        confidence="low",
        item_count=0,
    )
    return {"weather_days": [], "summary": msg}, verified_urls, msg, trace


_AIRBNB_DOMAINS = ["airbnb.co.in", "airbnb.com"]
_HOTEL_DOMAINS = ["booking.com", "tripadvisor.in", "tripadvisor.com", "agoda.com", "makemytrip.com", "goibibo.com"]


def _detect_stay_platform(url: str) -> str:
    host = _format_source_domain(url)
    if "airbnb." in host:
        return "airbnb"
    if any(h in host for h in ("booking.com", "tripadvisor.", "agoda.com", "makemytrip.com", "goibibo.com", "hotels.com")):
        return "hotel"
    return "web"


def _interleave_stay_results(airbnb_res: List[Dict[str, str]], hotel_res: List[Dict[str, str]]) -> List[Dict[str, str]]:
    merged: List[Dict[str, str]] = []
    seen = set()
    max_len = max(len(airbnb_res), len(hotel_res), 0)
    for i in range(max_len):
        for bucket in (airbnb_res, hotel_res):
            if i < len(bucket):
                r = bucket[i]
                if r["url"] not in seen:
                    seen.add(r["url"])
                    merged.append(r)
    return merged[:8]


_REGION_DEFAULT_BASES: Dict[str, List[str]] = {
    "switzerland": ["Zurich", "Interlaken", "Lucerne"],
    "kerala": ["Kochi", "Munnar", "Alleppey"],
    "rajasthan": ["Jaipur", "Udaipur", "Jodhpur"],
    "japan": ["Tokyo", "Kyoto", "Osaka"],
    "italy": ["Rome", "Florence", "Venice"],
    "france": ["Paris", "Nice"],
    "spain": ["Madrid", "Barcelona"],
    "himachal": ["Shimla", "Manali"],
    "himachal pradesh": ["Shimla", "Manali"],
    "kashmir": ["Srinagar", "Gulmarg", "Pahalgam"],
    "ladakh": ["Leh", "Nubra Valley", "Pangong"],
    "sikkim": ["Gangtok", "Lachung"],
    "meghalaya": ["Shillong", "Cherrapunji"],
    "uttarakhand": ["Rishikesh", "Nainital"],
    "thailand": ["Bangkok", "Phuket"],
    "vietnam": ["Hanoi", "Ha Long Bay", "Hoi An"],
    "golden triangle": ["Delhi", "Agra", "Jaipur"],
}


def resolve_trip_bases(
    destination: str,
    duration_days: int,
    query: str = "",
    triage_bases: Optional[List[str]] = None,
) -> List[str]:
    """Determines 1-3 realistic overnight base hubs for a trip (single-city stays stay 1 base)."""
    dest = (destination or "").strip()
    dur = max(1, int(duration_days or 1))
    max_hubs = 1 if dur <= 2 else (2 if dur <= 4 else 3)

    def _dedupe(items: List[str]) -> List[str]:
        out: List[str] = []
        seen = set()
        for raw in items:
            cleaned = re.sub(r"\s+", " ", str(raw or "").strip(" ,;-")).strip()
            if not cleaned or len(cleaned) < 2:
                continue
            key = cleaned.lower()
            if key not in seen and key not in _NON_LOCATION_WORDS:
                seen.add(key)
                out.append(cleaned[:60])
            if len(out) >= max_hubs:
                break
        return out

    # 1. Explicit multi-city route inside the user query (e.g. "Zurich to Interlaken to Lucerne", "A, B and C")
    q = query or ""
    if max_hubs >= 2:
        to_chain = re.findall(r"\b([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)\s+(?:to|->|→)\s+([A-Z][a-zA-Z]+(?:\s+[A-Z][a-zA-Z]+)?)", q)
        if to_chain:
            flat = [stop for pair in to_chain for stop in pair]
            cand = _dedupe(flat)
            if len(cand) >= 2:
                return cand
        ns_goa = "north goa" in q.lower() and "south goa" in q.lower()
        if ns_goa:
            return _dedupe(["North Goa", "South Goa"])

    # 2. Triage LLM route_bases (when LLM genuinely identified a multi-hub itinerary)
    if triage_bases:
        cand = _dedupe(triage_bases)
        if len(cand) >= 2:
            return cand
        if len(cand) == 1 and not dest:
            return cand

    # 3. Well-known regional/country multi-base routes (Goa/Bali split only at 4+ days)
    d_low = dest.lower()
    if d_low == "goa" and dur >= 4:
        return ["North Goa", "South Goa"][:max_hubs]
    if d_low == "bali" and dur >= 4:
        return ["Ubud", "Seminyak"][:max_hubs]
    for region, hubs in _REGION_DEFAULT_BASES.items():
        if region == d_low or re.search(rf"\b{re.escape(region)}\b", d_low):
            return hubs[:max_hubs]

    return [dest] if dest else []


# ─────────────────────────────────────────────────────────────────────────────
# 2. Stays & Neighborhoods Specialist Adapter
# ─────────────────────────────────────────────────────────────────────────────
async def fetch_stays_evidence(
    destination: str,
    checkin: str,
    checkout: str,
    adults: int,
    children: int,
    budget_tier: Optional[str],
    budget_max_per_night: Optional[float],
    currency: str,
    interests: List[str],
    route_bases: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], List[str], str, AgentTrace]:
    t0 = time.monotonic()
    verified_urls: List[str] = []
    corpus_parts: List[str] = []
    on_vercel = bool(os.getenv("VERCEL"))
    mcp_enabled = os.getenv("ENABLE_AIRBNB_MCP", "true").lower() in ("1", "true", "yes")
    primary_tool = "Airbnb MCP" if (not on_vercel and mcp_enabled and shutil.which("npx")) else "Tavily Stays"
    skip_reason: Optional[str] = None

    # 1. Airbnb MCP (strictly skipped on Vercel or when npx is missing)
    if not on_vercel and mcp_enabled and shutil.which("npx"):
        try:
            tools = await asyncio.wait_for(get_airbnb_tools(), timeout=6.0)
            search_tool = next((t for t in tools if "search" in t.name.lower()), None)
            if search_tool is not None:
                raw_mcp = await asyncio.wait_for(
                    search_tool.ainvoke(
                        {
                            "location": destination,
                            "checkin": checkin,
                            "checkout": checkout,
                            "adults": adults,
                            "children": children,
                        }
                    ),
                    timeout=10.0,
                )
                mcp_text = str(raw_mcp or "")
                if mcp_text.strip() and "error" not in mcp_text[:80].lower():
                    for u in re.findall(r"https://[^\s\"')>]+", mcp_text):
                        nu = normalize_verified_url(u.rstrip(".,;:]"))
                        if nu and nu not in verified_urls:
                            verified_urls.append(nu)
                    corpus_parts.append(mcp_text[:3000])
                    trace = AgentTrace(
                        agent="stays",
                        display_name="Stays & Neighborhoods",
                        status="ok",
                        primary_tool="Airbnb MCP",
                        tool_used="Airbnb MCP",
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        thinking_summary=f"Retrieved live Airbnb listings for {destination} ({checkin}→{checkout}).",
                        confidence="high",
                        item_count=max(1, len(verified_urls)),
                    )
                    return {
                        "items": [{"source": "Airbnb MCP", "raw": mcp_text[:3000], "mcp_links": verified_urls[:10]}],
                        "is_guide_only": False,
                        "note": "Live listings via Airbnb MCP.",
                    }, verified_urls, "\n".join(corpus_parts), trace
            skip_reason = "Airbnb MCP returned no usable search results"
        except Exception as exc:
            skip_reason = f"Airbnb MCP unavailable ({type(exc).__name__})"
            logger.info("Airbnb MCP fallback triggered: %s", skip_reason)
    elif on_vercel:
        skip_reason = "Serverless runtime: npx MCP skipped; used Tavily live search"

    # 2. Tavily dual domain-targeted Airbnb + Hotels search (per overnight base on multi-hub trips!)
    bases = [b.strip() for b in (route_bases or [destination]) if b and b.strip()][:3]
    if not bases:
        bases = [destination]
    is_multi_base = len(bases) > 1

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        try:
            budget_phrase = ""
            if budget_max_per_night:
                budget_phrase = f"under {int(budget_max_per_night)} {currency} per night"
            elif budget_tier:
                budget_phrase = f"{budget_tier} boutique stays"
            vibe_phrase = " ".join(interests[:2])
            per_call_max = 2 if len(bases) >= 3 else (3 if is_multi_base else 4)

            async def _search_base(base_name: str) -> Tuple[str, List[Dict[str, str]], List[Dict[str, str]], Optional[str]]:
                airbnb_q = f"{base_name} {budget_phrase} {vibe_phrase} Airbnb stays".strip()
                hotel_q = f"{base_name} hotels resorts {budget_phrase} {vibe_phrase}".strip()
                ab_r, ht_r = await asyncio.gather(
                    _tavily_search(client, airbnb_q, max_results=per_call_max, include_domains=_AIRBNB_DOMAINS),
                    _tavily_search(client, hotel_q, max_results=per_call_max, include_domains=_HOTEL_DOMAINS),
                    return_exceptions=True,
                )
                ab_l = ab_r if isinstance(ab_r, list) else []
                ht_l = ht_r if isinstance(ht_r, list) else []
                note = None
                if isinstance(ab_r, Exception) and not isinstance(ht_r, Exception):
                    note = f"Airbnb query failed for {base_name}"
                elif isinstance(ht_r, Exception) and not isinstance(ab_r, Exception):
                    note = f"Hotel query failed for {base_name}"
                elif isinstance(ab_r, Exception) and isinstance(ht_r, Exception):
                    note = f"Stay queries failed for {base_name}"
                if not ab_l and not ht_l and not (isinstance(ab_r, Exception) and isinstance(ht_r, Exception)):
                    broad_q = f"best Airbnb stays hotels {base_name} {budget_phrase} {vibe_phrase}".strip()
                    broad_r = await _tavily_search(client, broad_q, max_results=3)
                    return base_name, [], broad_r, f"Broad search used for {base_name}"
                return base_name, ab_l, ht_l, note

            base_results = await asyncio.gather(*(_search_base(b) for b in bases), return_exceptions=True)

            items: List[Dict[str, Any]] = []
            seen_base_url = set()
            total_ab = 0
            total_ht = 0
            partial_notes: List[str] = []
            for br in base_results:
                if isinstance(br, Exception):
                    partial_notes.append(f"One hub stay search failed ({type(br).__name__})")
                    continue
                b_name, ab_l, ht_l, b_note = br
                total_ab += len(ab_l)
                total_ht += len(ht_l)
                if b_note:
                    partial_notes.append(b_note)
                interleaved = _interleave_stay_results(ab_l, ht_l)
                for r in interleaved[: (4 if is_multi_base else 8)]:
                    dedupe_key = (b_name.lower(), r["url"])
                    if dedupe_key in seen_base_url:
                        continue
                    seen_base_url.add(dedupe_key)
                    if r["url"] not in verified_urls:
                        verified_urls.append(r["url"])
                    prices = extract_verified_prices(f"{r['title']} {r['content']}")
                    corpus_parts.append(f"[{b_name}] {r['title']} — {r['content']}")
                    items.append(
                        {
                            "title": r["title"],
                            "url": r["url"],
                            "snippet": r["content"],
                            "source": _format_source_domain(r["url"]),
                            "platform": _detect_stay_platform(r["url"]),
                            "base_location": b_name,
                            "prices_in_snippet": prices,
                        }
                    )

            partial_note = "; ".join(partial_notes) if partial_notes else None
            if items:
                used_fallback = (primary_tool == "Airbnb MCP") or bool(partial_note)
                status_val = "fallback" if used_fallback else "ok"
                fb_reason = skip_reason if primary_tool == "Airbnb MCP" else None
                if partial_note:
                    fb_reason = f"{fb_reason}; {partial_note}" if fb_reason else partial_note
                trace = AgentTrace(
                    agent="stays",
                    display_name="Stays & Neighborhoods",
                    status=status_val,
                    primary_tool=primary_tool,
                    tool_used="Tavily Multi-Base Stays" if is_multi_base else ("Tavily Airbnb + Hotels" if (total_ab or total_ht) else "Tavily Search"),
                    fallback_reason=fb_reason,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary=(
                        f"Found {total_ab} Airbnb and {total_ht} hotel sources across {len(bases)} base hub(s): {', '.join(bases)}."
                    ),
                    confidence="medium",
                    item_count=len(items),
                )
                return {
                    "items": items,
                    "bases_searched": bases,
                    "is_guide_only": False,
                    "note": (
                        f"Live Airbnb & hotel sources grouped across {', '.join(bases)} via Tavily "
                        "(verify exact nightly rates & availability on the linked booking page)."
                    ),
                }, verified_urls, "\n".join(corpus_parts), trace
            if partial_note:
                skip_reason = partial_note
        except Exception as exc:
            skip_reason = f"Tavily stays unavailable ({type(exc).__name__})"
            logger.info("Tavily stays fallback triggered: %s", skip_reason)

        # 3. Wikivoyage Sleep / Neighborhood guide fallback (free, no key)
        try:
            full_text, wv_url = await _fetch_wikivoyage_extract(client, destination)
            sleep_sec = _slice_wikivoyage_section(full_text or "", ("Sleep", "Districts"), max_chars=900)
            if sleep_sec and wv_url:
                verified_urls.append(wv_url)
                corpus_parts.append(sleep_sec)
                trace = AgentTrace(
                    agent="stays",
                    display_name="Stays & Neighborhoods",
                    status="fallback",
                    primary_tool=primary_tool,
                    tool_used="Wikivoyage Guide",
                    fallback_reason=skip_reason or "Live stay search unavailable",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary=f"Fell back to Wikivoyage Sleep/Districts guide for {destination}; marked as guide-only (no live rates).",
                    confidence="low",
                    item_count=1,
                )
                return {
                    "items": [{"title": f"{destination} Neighborhoods (Wikivoyage)", "url": wv_url, "snippet": sleep_sec, "source": "wikivoyage.org"}],
                    "is_guide_only": True,
                    "note": "Neighborhood guide only — live hotel/Airbnb rates are unavailable right now.",
                }, verified_urls, "\n".join(corpus_parts), trace
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("Wikivoyage stays failed for %s: %s", destination, type(exc).__name__)

    trace = AgentTrace(
        agent="stays",
        display_name="Stays & Neighborhoods",
        status="degraded",
        primary_tool=primary_tool,
        tool_used="none",
        fallback_reason=skip_reason or "All stay sources failed",
        latency_ms=int((time.monotonic() - t0) * 1000),
        thinking_summary="No verified stay sources responded; omitted lodging claims rather than inventing listings.",
        confidence="low",
        item_count=0,
    )
    return {"items": [], "is_guide_only": True, "note": "Live stay sources unavailable — no verified listings can be shown."}, verified_urls, "", trace


# ─────────────────────────────────────────────────────────────────────────────
# 3. Experiences & Dining Specialist Adapter
# ─────────────────────────────────────────────────────────────────────────────
async def fetch_experiences_evidence(
    destination: str,
    interests: List[str],
    dietary: Optional[str],
) -> Tuple[Dict[str, Any], List[str], str, AgentTrace]:
    t0 = time.monotonic()
    verified_urls: List[str] = []
    corpus_parts: List[str] = []
    fb_reason: Optional[str] = None

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        # 1. Tavily concurrent attractions + dining queries
        try:
            vibe = " ".join(interests[:3]) or "top attractions hidden gems"
            diet_str = f"{dietary} " if dietary else ""
            attr_q = f"{destination} {vibe} things to do itinerary attractions"
            food_q = f"best {diet_str}restaurants local food cafes in {destination}"
            attr_res, food_res = await asyncio.gather(
                _tavily_search(client, attr_q, max_results=5),
                _tavily_search(client, food_q, max_results=4),
                return_exceptions=True,
            )
            attractions = attr_res if isinstance(attr_res, list) else []
            dining = food_res if isinstance(food_res, list) else []
            if attractions or dining:
                for r in attractions + dining:
                    if r["url"] not in verified_urls:
                        verified_urls.append(r["url"])
                    corpus_parts.append(f"{r['title']} — {r['content']}")
                total_items = len(attractions) + len(dining)
                partial_note = None
                if isinstance(food_res, Exception) or isinstance(attr_res, Exception):
                    partial_note = "One Tavily sub-query failed; returned remaining verified results"
                trace = AgentTrace(
                    agent="experiences",
                    display_name="Experiences & Dining",
                    status="ok" if not partial_note else "fallback",
                    primary_tool="Tavily Search",
                    tool_used="Tavily Search",
                    fallback_reason=partial_note,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary=f"Retrieved {len(attractions)} attraction sources and {len(dining)} dining sources for {destination}.",
                    confidence="high" if (attractions and dining) else "medium",
                    item_count=total_items,
                )
                return {"attractions": attractions, "dining": dining}, verified_urls, "\n".join(corpus_parts), trace
            if isinstance(attr_res, Exception):
                fb_reason = f"Tavily unavailable ({type(attr_res).__name__})"
            elif isinstance(food_res, Exception):
                fb_reason = f"Tavily unavailable ({type(food_res).__name__})"
        except Exception as exc:
            fb_reason = f"Tavily experiences failed ({type(exc).__name__})"
            logger.info("%s", fb_reason)

        # 2. Free Wikivoyage + Wikipedia fallback
        try:
            wv_res, wp_res = await asyncio.gather(
                _fetch_wikivoyage_extract(client, destination),
                _fetch_wikipedia_summary(client, destination),
                return_exceptions=True,
            )
            wv_text, wv_url = wv_res if isinstance(wv_res, tuple) else (None, None)
            wp_text, wp_url = wp_res if isinstance(wp_res, tuple) else (None, None)

            attr_items: List[Dict[str, str]] = []
            dine_items: List[Dict[str, str]] = []
            if wv_text and wv_url:
                see_sec = _slice_wikivoyage_section(wv_text, ("See", "Do"), max_chars=900)
                eat_sec = _slice_wikivoyage_section(wv_text, ("Eat", "Drink"), max_chars=700)
                if see_sec:
                    attr_items.append({"title": f"{destination} See & Do (Wikivoyage)", "url": wv_url, "content": see_sec})
                    corpus_parts.append(see_sec)
                if eat_sec:
                    dine_items.append({"title": f"{destination} Eat & Drink (Wikivoyage)", "url": wv_url, "content": eat_sec})
                    corpus_parts.append(eat_sec)
                if wv_url not in verified_urls and (see_sec or eat_sec):
                    verified_urls.append(wv_url)
            if wp_text and wp_url and not attr_items:
                attr_items.append({"title": f"{destination} Overview (Wikipedia)", "url": wp_url, "content": wp_text[:800]})
                corpus_parts.append(wp_text[:800])
                if wp_url not in verified_urls:
                    verified_urls.append(wp_url)

            if attr_items or dine_items:
                trace = AgentTrace(
                    agent="experiences",
                    display_name="Experiences & Dining",
                    status="fallback",
                    primary_tool="Tavily Search",
                    tool_used="Wikivoyage / Wikipedia",
                    fallback_reason=fb_reason or "Tavily unavailable",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary=f"Used free Wikivoyage/Wikipedia sections for {destination} experiences and dining.",
                    confidence="medium",
                    item_count=len(attr_items) + len(dine_items),
                )
                return {"attractions": attr_items, "dining": dine_items}, verified_urls, "\n".join(corpus_parts), trace
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("Wikivoyage/Wikipedia experiences failed: %s", type(exc).__name__)

    trace = AgentTrace(
        agent="experiences",
        display_name="Experiences & Dining",
        status="degraded",
        primary_tool="Tavily Search",
        tool_used="none",
        fallback_reason=fb_reason or "All experience/dining sources failed",
        latency_ms=int((time.monotonic() - t0) * 1000),
        thinking_summary="No verified attractions or dining sources responded.",
        confidence="low",
        item_count=0,
    )
    return {"attractions": [], "dining": []}, verified_urls, "", trace


# ─────────────────────────────────────────────────────────────────────────────
# 4. Transit, Logistics & Sourced Budget Guide Specialist Adapter
# ─────────────────────────────────────────────────────────────────────────────
_PACKAGE_CONTEXT_RE = re.compile(
    r"\b(?:package|packages|tour\s+with|all[- ]inclusive|flights?|airfare|\d+[-\s]?days?\s+(?:tour|package|trip\s+with))\b",
    re.IGNORECASE,
)

_DAILY_OR_UNIT_COST_RE = re.compile(
    r"\b(?:per\s+day|daily|a\s+day|/\s*day|per\s+meal|per\s+person|ticket|entry|fare|fee|average|averages|expect)\b",
    re.IGNORECASE,
)

_BUDGET_CATEGORY_PATTERNS: Dict[str, re.Pattern] = {
    "food": re.compile(r"\b(?:food|meals?|dining|restaurants?|cafes?)\b", re.IGNORECASE),
    "transit": re.compile(r"\b(?:transport|transit|bus|buses|metro|taxi|cab|rail|trains?|scooter|getting\s+around)\b", re.IGNORECASE),
    "activities": re.compile(r"\b(?:activities|attractions?|tickets?|entry|museum|museums|pass|passes)\b", re.IGNORECASE),
}


def _extract_budget_lines_from_results(
    results: List[Dict[str, str]],
    target_currency: str,
) -> List[BudgetLineItem]:
    """Extracts verbatim source-backed daily/unit cost mentions only (nearest price, strict word boundaries)."""
    lines: List[BudgetLineItem] = []
    seen_cats = set()
    for r in results:
        text = f"{r['title']}. {r['content']}"
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", text):
            if _PACKAGE_CONTEXT_RE.search(sentence):
                continue
            if not _DAILY_OR_UNIT_COST_RE.search(sentence):
                continue
            # Collect price spans with positions so each keyword binds to its nearest price
            price_spans: List[Tuple[int, int, float, str]] = []
            for m in _PRICE_EXTRACT_RE.finditer(sentence):
                raw_cur = (m.group("sym") or m.group("suf") or "").strip().lower()
                cur = _SYM_TO_CUR.get(raw_cur)
                raw_amt = (m.group("amt1") or m.group("amt2") or "").replace(",", "")
                if not cur or not raw_amt:
                    continue
                try:
                    amt = float(raw_amt)
                except ValueError:
                    continue
                if amt > 0:
                    price_spans.append((m.start(), m.end(), amt, cur))
            if not price_spans:
                continue
            for cat, pat in _BUDGET_CATEGORY_PATTERNS.items():
                if cat in seen_cats:
                    continue
                kw_match = pat.search(sentence)
                if not kw_match:
                    continue
                kw_mid = (kw_match.start() + kw_match.end()) / 2.0
                nearest = min(
                    price_spans,
                    key=lambda sp: abs(((sp[0] + sp[1]) / 2.0) - kw_mid),
                )
                _, _, amt, cur = nearest
                lines.append(
                    BudgetLineItem(
                        category=cat,  # type: ignore[arg-type]
                        label=sentence.strip()[:100],
                        amount=amt,
                        currency=cur,
                        basis="source_estimate",
                        source_name=_format_source_domain(r["url"]),
                        source_url=r["url"],
                    )
                )
                seen_cats.add(cat)
    return lines


async def fetch_transit_and_budget_evidence(
    destination: str,
    origin: Optional[str],
    budget_tier: Optional[str],
    currency: str,
    route_bases: Optional[List[str]] = None,
) -> Tuple[Dict[str, Any], List[str], str, AgentTrace]:
    t0 = time.monotonic()
    verified_urls: List[str] = []
    corpus_parts: List[str] = []
    fb_reason: Optional[str] = None
    year = datetime.date.today().year
    bases = [b.strip() for b in (route_bases or []) if b and b.strip()][:3]

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _USER_AGENT}) as client:
        # 1. Tavily concurrent transit + inter-base legs + sourced daily budget guide
        try:
            route_prefix = f"from {origin} to {destination} " if origin else f"{destination} "
            tier = budget_tier or "mid-range"
            transit_q = f"{route_prefix}getting around local transport airport transfer train tips"
            budget_q = f"{destination} {tier} daily travel budget food local transport cost {currency} {year}"
            coros = [
                _tavily_search(client, transit_q, max_results=4),
                _tavily_search(client, budget_q, max_results=4),
            ]
            leg_labels: List[str] = []
            for idx in range(len(bases) - 1):
                leg = f"{bases[idx]} to {bases[idx + 1]}"
                leg_labels.append(leg)
                coros.append(_tavily_search(client, f"{leg} train bus travel time transfer cost", max_results=2))

            gathered = await asyncio.gather(*coros, return_exceptions=True)
            t_res, b_res = gathered[0], gathered[1]
            leg_results = gathered[2:]

            transit_items: List[Dict[str, str]] = list(t_res) if isinstance(t_res, list) else []
            for leg_label, l_res in zip(leg_labels, leg_results, strict=False):
                if isinstance(l_res, list):
                    for lr in l_res:
                        transit_items.append({**lr, "route_leg": leg_label})
            budget_items = b_res if isinstance(b_res, list) else []
            if transit_items or budget_items:
                for r in transit_items + budget_items:
                    if r["url"] not in verified_urls:
                        verified_urls.append(r["url"])
                    corpus_parts.append(f"{r['title']} — {r['content']}")
                sourced_budget_lines = _extract_budget_lines_from_results(budget_items, currency)
                partial_note = None
                if any(isinstance(x, Exception) for x in gathered):
                    partial_note = "One Tavily sub-query failed; returned remaining verified results"
                trace = AgentTrace(
                    agent="transit",
                    display_name="Transit & Cost Guide",
                    status="ok" if not partial_note else "fallback",
                    primary_tool="Tavily Search",
                    tool_used="Tavily Route + Cost" if leg_labels else "Tavily Search",
                    fallback_reason=partial_note,
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary=(
                        f"Collected {len(transit_items)} transit sources"
                        + (f" (incl. {', '.join(leg_labels)})" if leg_labels else "")
                        + f" and {len(sourced_budget_lines)} source-backed cost line(s) for {destination}."
                    ),
                    confidence="high" if (transit_items and sourced_budget_lines and not partial_note) else "medium",
                    item_count=len(transit_items) + len(budget_items),
                )
                return {
                    "transit": transit_items,
                    "route_legs": leg_labels,
                    "budget_sources": budget_items,
                    "sourced_budget_lines": [b.model_dump() for b in sourced_budget_lines],
                }, verified_urls, "\n".join(corpus_parts), trace
            if isinstance(t_res, Exception):
                fb_reason = f"Tavily unavailable ({type(t_res).__name__})"
            elif isinstance(b_res, Exception):
                fb_reason = f"Tavily unavailable ({type(b_res).__name__})"
        except Exception as exc:
            fb_reason = f"Tavily transit/budget failed ({type(exc).__name__})"
            logger.info("%s", fb_reason)

        # 2. Free Wikivoyage Get in / Get around / Stay safe fallback
        try:
            wv_text, wv_url = await _fetch_wikivoyage_extract(client, destination)
            sec = _slice_wikivoyage_section(wv_text or "", ("Get in", "Get around", "Stay safe"), max_chars=700)
            if sec and wv_url:
                verified_urls.append(wv_url)
                corpus_parts.append(sec)
                trace = AgentTrace(
                    agent="transit",
                    display_name="Transit & Cost Guide",
                    status="fallback",
                    primary_tool="Tavily Search",
                    tool_used="Wikivoyage Logistics",
                    fallback_reason=fb_reason or "Tavily unavailable",
                    latency_ms=int((time.monotonic() - t0) * 1000),
                    thinking_summary=f"Used Wikivoyage Get in/Get around/Stay safe guide for {destination} (no live cost figures).",
                    confidence="low",
                    item_count=1,
                )
                return {
                    "transit": [{"title": f"{destination} Logistics (Wikivoyage)", "url": wv_url, "content": sec}],
                    "budget_sources": [],
                    "sourced_budget_lines": [],
                }, verified_urls, "\n".join(corpus_parts), trace
        except (httpx.HTTPError, ValueError) as exc:
            logger.info("Wikivoyage transit failed: %s", type(exc).__name__)

    trace = AgentTrace(
        agent="transit",
        display_name="Transit & Cost Guide",
        status="degraded",
        primary_tool="Tavily Search",
        tool_used="none",
        fallback_reason=fb_reason or "All transit sources failed",
        latency_ms=int((time.monotonic() - t0) * 1000),
        thinking_summary="No verified transit or cost-guide sources responded.",
        confidence="low",
        item_count=0,
    )
    return {"transit": [], "budget_sources": [], "sourced_budget_lines": []}, verified_urls, "", trace
