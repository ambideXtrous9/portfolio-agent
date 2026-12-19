"""Server-side OAuth 2.0 Authorization Code helpers for Google and GitHub.

Uses only stdlib, PyJWT, and httpx so no extra Vercel wheel dependencies are added.
"""

import asyncio
import base64
import hashlib
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from fastapi import HTTPException, Request, status
from jwt.exceptions import PyJWTError

from backend.app.config import settings

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS: tuple[str, ...] = ("google", "github")

ALLOWED_NEXT_PAGES: frozenset[str] = frozenset(
    {
        "home",
        "stock",
        "harry",
        "tour",
        "voice",
        "yolo",
        "classifier",
        "cluster",
        "social",
        "login",
    }
)

GOOGLE_AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_EXCHANGE_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_EXCHANGE_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"
GITHUB_EMAILS_URL = "https://api.github.com/user/emails"

_INVALID_HOST_CHARS_RE = re.compile(r"[\s/@\\?#]")
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]", "::1"})
_OAUTH_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=5.0)


class OAuthError(Exception):
    """Domain error carrying a fixed, URL-safe error reason code."""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


@dataclass(frozen=True)
class OAuthProfile:
    """Normalized identity returned by an OAuth provider after email verification."""

    provider: str
    provider_user_id: str
    email: str
    full_name: str
    avatar_url: Optional[str] = None


def _get_provider_creds(provider: str) -> tuple[str, str]:
    if provider == "google":
        return settings.GOOGLE_CLIENT_ID.strip(), settings.GOOGLE_CLIENT_SECRET.strip()
    if provider == "github":
        return settings.GITHUB_CLIENT_ID.strip(), settings.GITHUB_CLIENT_SECRET.strip()
    return "", ""


def is_provider_configured(provider: str) -> bool:
    """Returns True only when both client ID and secret are configured for a supported provider."""
    if provider not in SUPPORTED_PROVIDERS:
        return False
    client_id, client_secret = _get_provider_creds(provider)
    return bool(client_id and client_secret)


def get_configured_providers() -> Dict[str, bool]:
    """Returns provider availability flags for the frontend."""
    return {p: is_provider_configured(p) for p in SUPPORTED_PROVIDERS}


def sanitize_next_page(next_page: Optional[str]) -> str:
    """Allowlists SPA tab names so post-login redirects can never be abused as open redirects."""
    if not next_page:
        return "home"
    cleaned = next_page.strip().lower()
    return cleaned if cleaned in ALLOWED_NEXT_PAGES else "home"


def sanitize_avatar_url(avatar_url: Any) -> Optional[str]:
    """Accepts only well-formed, bounded https:// avatar URLs with no userinfo or control chars."""
    if not isinstance(avatar_url, str):
        return None
    cleaned = avatar_url.strip()
    if not cleaned or len(cleaned) > 1024 or any(ord(c) <= 32 or ord(c) == 127 for c in cleaned):
        return None
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None
    if parsed.scheme.lower() != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    return cleaned


def _is_valid_email(raw_email: Any) -> bool:
    if not isinstance(raw_email, str):
        return False
    email = raw_email.strip()
    if not email or len(email) > 254 or any(c.isspace() for c in email):
        return False
    parts = email.split("@")
    return len(parts) == 2 and bool(parts[0]) and "." in parts[1] and not parts[1].startswith(".") and not parts[1].endswith(".")


def _normalize_env_host(raw: Optional[str]) -> str:
    val = (raw or "").strip().lower().rstrip("/")
    if val.startswith("https://"):
        val = val[len("https://"):]
    elif val.startswith("http://"):
        val = val[len("http://"):]
    return val.split("/", 1)[0]


def _extract_hostname(host_header: str) -> str:
    if host_header.startswith("["):
        end = host_header.find("]")
        return host_header[: end + 1].lower() if end != -1 else host_header.lower()
    return host_header.split(":", 1)[0].lower()


def _is_trusted_origin(scheme: str, host: str) -> bool:
    if not host or _INVALID_HOST_CHARS_RE.search(host):
        return False

    origin = f"{scheme}://{host}".lower().rstrip("/")
    is_loopback = _extract_hostname(host) in _LOOPBACK_HOSTS
    on_vercel = bool(os.getenv("VERCEL"))

    # Never trust loopback or plain HTTP origins on Vercel production runtime
    if on_vercel and (is_loopback or scheme != "https"):
        return False

    # Explicit CORS allowlist
    allowed_origins = {o.strip().lower().rstrip("/") for o in settings.CORS_ORIGINS if o.strip()}
    if origin in allowed_origins:
        return True

    # Vercel-injected deployment hosts (only over HTTPS; never trust wildcard preview regexes)
    if scheme == "https":
        host_lower = host.lower()
        for env_key in ("VERCEL_URL", "VERCEL_PROJECT_PRODUCTION_URL"):
            env_host = _normalize_env_host(os.getenv(env_key))
            if env_host and host_lower == env_host:
                return True

    # Local loopback development (outside Vercel production)
    if not on_vercel and is_loopback:
        return True

    return False


def resolve_oauth_base_url(request: Request) -> str:
    """Resolves the trusted public base URL for OAuth callbacks and post-auth redirects."""
    explicit = settings.OAUTH_REDIRECT_BASE_URL.strip().rstrip("/")
    if explicit:
        if explicit.startswith(("https://", "http://")):
            return explicit
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="OAUTH_REDIRECT_BASE_URL must start with https:// or http://.",
        )

    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = forwarded_proto if forwarded_proto in ("http", "https") else (request.url.scheme or "http").lower()
    if scheme not in ("http", "https"):
        scheme = "https"

    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    raw_host = forwarded_host or (request.headers.get("host") or "").split(",")[0].strip() or request.url.netloc

    if not _is_trusted_origin(scheme, raw_host):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Untrusted OAuth redirect host. Configure OAUTH_REDIRECT_BASE_URL.",
        )

    return f"{scheme}://{raw_host}"


def build_redirect_uri(base_url: str, provider: str) -> str:
    """Builds the canonical callback URL registered with the OAuth provider."""
    clean_base = base_url.rstrip("/")
    return f"{clean_base}/api/auth/oauth/{provider}/callback"


def generate_pkce_pair() -> tuple[str, str]:
    """Generates an RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def create_oauth_state_token(
    provider: str,
    state: str,
    next_page: str,
    code_verifier: Optional[str] = None,
) -> str:
    """Signs a short-lived stateless CSRF/PKCE state token stored in an httpOnly cookie."""
    now = datetime.now(timezone.utc)
    expire = now + timedelta(minutes=settings.OAUTH_STATE_EXPIRE_MINUTES)
    payload: Dict[str, Any] = {
        "token_type": "oauth_state",
        "provider": provider,
        "state": state,
        "next_page": sanitize_next_page(next_page),
        "iat": now,
        "exp": expire,
    }
    if code_verifier:
        payload["code_verifier"] = code_verifier
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def verify_oauth_state_token(
    token: str,
    expected_provider: str,
    query_state: str,
) -> Dict[str, Any]:
    """Verifies cookie signature, expiration, token_type, provider, and constant-time state match."""
    if not token or not query_state:
        raise OAuthError("invalid_state", "Missing OAuth state.")
    try:
        payload = jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except PyJWTError as exc:
        raise OAuthError("invalid_state", "Invalid or expired OAuth state cookie.") from exc

    if payload.get("token_type") != "oauth_state":
        raise OAuthError("invalid_state", "Unexpected state token type.")
    if payload.get("provider") != expected_provider:
        raise OAuthError("invalid_state", "OAuth provider mismatch.")

    cookie_state = payload.get("state")
    if not isinstance(cookie_state, str) or not secrets.compare_digest(cookie_state, query_state):
        raise OAuthError("invalid_state", "OAuth state mismatch.")

    return payload


def build_authorize_url(
    provider: str,
    redirect_uri: str,
    state: str,
    code_challenge: Optional[str] = None,
) -> str:
    """Builds the provider authorization redirect URL."""
    client_id, _ = _get_provider_creds(provider)
    if provider == "google":
        params: Dict[str, str] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "access_type": "online",
            "prompt": "select_account",
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        return f"{GOOGLE_AUTHORIZE_URL}?{urlencode(params)}"

    if provider == "github":
        params = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": "read:user user:email",
            "state": state,
        }
        return f"{GITHUB_AUTHORIZE_URL}?{urlencode(params)}"

    raise OAuthError("not_configured", f"Unsupported OAuth provider: {provider}")


async def _fetch_google_profile(
    client: httpx.AsyncClient,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    code_verifier: Optional[str],
) -> OAuthProfile:
    token_data: Dict[str, str] = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        token_data["code_verifier"] = code_verifier

    token_resp = await client.post(
        GOOGLE_EXCHANGE_URL,
        data=token_data,
        headers={"Accept": "application/json"},
    )
    if token_resp.status_code != 200:
        logger.warning("Google token exchange failed with status %s", token_resp.status_code)
        raise OAuthError("provider_error")

    token_json = token_resp.json()
    access_token = token_json.get("access_token") if isinstance(token_json, dict) else None
    if not isinstance(access_token, str) or not access_token:
        raise OAuthError("provider_error")

    userinfo_resp = await client.get(
        GOOGLE_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
    )
    if userinfo_resp.status_code != 200:
        logger.warning("Google userinfo failed with status %s", userinfo_resp.status_code)
        raise OAuthError("provider_error")

    info = userinfo_resp.json()
    if not isinstance(info, dict):
        raise OAuthError("provider_error")

    sub = info.get("sub")
    raw_email = info.get("email")
    if not sub or not _is_valid_email(raw_email):
        raise OAuthError("provider_error")
    if info.get("email_verified") is not True:
        raise OAuthError("email_not_verified")

    email = raw_email.strip().lower()
    raw_name = info.get("name") or info.get("given_name") or email.split("@", 1)[0]
    full_name = str(raw_name).strip()[:150] or "Explorer"

    return OAuthProfile(
        provider="google",
        provider_user_id=str(sub),
        email=email,
        full_name=full_name,
        avatar_url=sanitize_avatar_url(info.get("picture")),
    )


async def _fetch_github_profile(
    client: httpx.AsyncClient,
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
) -> OAuthProfile:
    token_resp = await client.post(
        GITHUB_EXCHANGE_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": code,
            "redirect_uri": redirect_uri,
        },
        headers={"Accept": "application/json"},
    )
    if token_resp.status_code != 200:
        logger.warning("GitHub token exchange failed with status %s", token_resp.status_code)
        raise OAuthError("provider_error")

    token_json = token_resp.json()
    if not isinstance(token_json, dict) or token_json.get("error"):
        logger.warning("GitHub token exchange returned an error payload")
        raise OAuthError("provider_error")

    access_token = token_json.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise OAuthError("provider_error")

    gh_headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }

    # Fetch profile and verified emails concurrently to cut callback latency in half.
    user_resp, emails_resp = await asyncio.gather(
        client.get(GITHUB_USER_URL, headers=gh_headers),
        client.get(GITHUB_EMAILS_URL, headers=gh_headers),
    )

    if user_resp.status_code != 200 or emails_resp.status_code != 200:
        logger.warning(
            "GitHub profile/emails fetch failed (user=%s, emails=%s)",
            user_resp.status_code,
            emails_resp.status_code,
        )
        raise OAuthError("provider_error")

    user_data = user_resp.json()
    emails_data = emails_resp.json()
    if not isinstance(user_data, dict) or not isinstance(emails_data, list):
        raise OAuthError("provider_error")

    gh_id = user_data.get("id")
    if gh_id is None or isinstance(gh_id, bool):
        raise OAuthError("provider_error")

    primary_verified_email: Optional[str] = None
    for entry in emails_data:
        if (
            isinstance(entry, dict)
            and entry.get("primary") is True
            and entry.get("verified") is True
            and _is_valid_email(entry.get("email"))
        ):
            primary_verified_email = entry["email"].strip().lower()
            break

    if not primary_verified_email:
        raise OAuthError("email_not_verified")

    raw_name = user_data.get("name") or user_data.get("login") or primary_verified_email.split("@", 1)[0]
    full_name = str(raw_name).strip()[:150] or "Developer"

    return OAuthProfile(
        provider="github",
        provider_user_id=str(gh_id),
        email=primary_verified_email,
        full_name=full_name,
        avatar_url=sanitize_avatar_url(user_data.get("avatar_url")),
    )


async def fetch_oauth_profile(
    provider: str,
    code: str,
    redirect_uri: str,
    code_verifier: Optional[str] = None,
) -> OAuthProfile:
    """Exchanges an authorization code and fetches the verified user profile from the provider."""
    if not is_provider_configured(provider):
        raise OAuthError("not_configured")
    if not code or not code.strip():
        raise OAuthError("provider_error", "Missing authorization code.")

    client_id, client_secret = _get_provider_creds(provider)

    try:
        # Per-call AsyncClient stays safe across serverless/test event loops.
        async with httpx.AsyncClient(timeout=_OAUTH_HTTP_TIMEOUT) as client:
            if provider == "google":
                return await _fetch_google_profile(
                    client, client_id, client_secret, code.strip(), redirect_uri, code_verifier
                )
            return await _fetch_github_profile(
                client, client_id, client_secret, code.strip(), redirect_uri
            )
    except OAuthError:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("OAuth %s upstream failure: %s", provider, type(exc).__name__)
        raise OAuthError("provider_error") from exc
