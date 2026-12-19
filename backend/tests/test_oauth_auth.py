"""Comprehensive tests for Google & GitHub OAuth 2.0 login flow.

Covers config, host-header protection, PKCE/state tokens, provider clients
(mocked httpx), DB auto-linking & race recovery, cross-token rejection,
Vercel cold-start middleware bypass, and cookie-only session bootstrap.
"""

import base64
import hashlib
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend.app.config import settings
from backend.app.core.security import create_access_token


def _make_request(
    *,
    scheme: str = "https",
    host: str = "sushovan-ai-portfolio.vercel.app",
    headers: dict | None = None,
):
    raw_headers = {"host": host}
    if headers:
        raw_headers.update({k.lower(): v for k, v in headers.items()})
    return SimpleNamespace(
        url=SimpleNamespace(scheme=scheme, netloc=host),
        headers=raw_headers,
    )


# ── Task 1: Pure OAuth config, URL, PKCE, and state helpers ─────────────────
def test_sanitize_next_page_prevents_open_redirect():
    from backend.app.core.oauth import sanitize_next_page

    assert sanitize_next_page("harry") == "harry"
    assert sanitize_next_page("TOUR") == "tour"
    assert sanitize_next_page("  stock  ") == "stock"
    assert sanitize_next_page("https://evil.com") == "home"
    assert sanitize_next_page("//evil.com/path") == "home"
    assert sanitize_next_page("../admin") == "home"
    assert sanitize_next_page("javascript:alert(1)") == "home"
    assert sanitize_next_page("") == "home"
    assert sanitize_next_page(None) == "home"


def test_resolve_oauth_base_url_allows_vercel_and_rejects_spoofed_host(monkeypatch):
    from backend.app.core.oauth import resolve_oauth_base_url

    # 1. Explicit OAUTH_REDIRECT_BASE_URL always wins and strips trailing slashes
    monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE_URL", "https://custom.example.org/")
    req_any = _make_request(scheme="http", host="evil.example.com")
    assert resolve_oauth_base_url(req_any) == "https://custom.example.org"

    # 2. Unset override: allow CORS_ORIGINS match
    monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE_URL", "")
    req_prod = _make_request(
        scheme="http",
        host="internal.local",
        headers={
            "x-forwarded-proto": "https, http",
            "x-forwarded-host": "sushovan-ai-portfolio.vercel.app, internal.local",
        },
    )
    assert resolve_oauth_base_url(req_prod) == "https://sushovan-ai-portfolio.vercel.app"

    # 3. Allow Vercel preview/production env host
    monkeypatch.setenv("VERCEL_URL", "my-preview-abc123.vercel.app")
    req_preview = _make_request(
        scheme="https",
        host="my-preview-abc123.vercel.app",
        headers={"x-forwarded-proto": "https"},
    )
    assert resolve_oauth_base_url(req_preview) == "https://my-preview-abc123.vercel.app"

    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "portfolio-live.vercel.app")
    req_vprod = _make_request(
        scheme="https",
        host="portfolio-live.vercel.app",
        headers={"x-forwarded-proto": "https"},
    )
    assert resolve_oauth_base_url(req_vprod) == "https://portfolio-live.vercel.app"

    # 4. portfolio-agent-phish.vercel.app must be REJECTED (prevents wildcard Vercel phishing hijack)
    req_phish = _make_request(
        scheme="https",
        host="portfolio-agent-phish.vercel.app",
        headers={"x-forwarded-proto": "https"},
    )
    with pytest.raises(HTTPException) as exc_phish:
        resolve_oauth_base_url(req_phish)
    assert exc_phish.value.status_code == 400

    # 4b. VERCEL_URL over plain http:// must be REJECTED
    req_vhttp = _make_request(
        scheme="http",
        host="my-preview-abc123.vercel.app",
        headers={"x-forwarded-proto": "http"},
    )
    with pytest.raises(HTTPException) as exc_vhttp:
        resolve_oauth_base_url(req_vhttp)
    assert exc_vhttp.value.status_code == 400

    # 4c. Invalid OAUTH_REDIRECT_BASE_URL missing scheme raises 500
    monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE_URL", "example.com")
    with pytest.raises(HTTPException) as exc_bad_cfg:
        resolve_oauth_base_url(_make_request())
    assert exc_bad_cfg.value.status_code == 500
    monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE_URL", "")

    # 5. Allow local dev loopback hosts ONLY outside Vercel production
    monkeypatch.delenv("VERCEL", raising=False)
    req_local = _make_request(scheme="http", host="localhost:8000")
    assert resolve_oauth_base_url(req_local) == "http://localhost:8000"

    req_ip = _make_request(scheme="http", host="127.0.0.1:8050")
    assert resolve_oauth_base_url(req_ip) == "http://127.0.0.1:8050"

    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(HTTPException) as exc_vlocal:
        resolve_oauth_base_url(req_local)
    assert exc_vlocal.value.status_code == 400

    # 6. Reject spoofed arbitrary host headers
    req_spoof = _make_request(
        scheme="https",
        host="evil.example.com",
        headers={"x-forwarded-host": "evil.example.com", "x-forwarded-proto": "https"},
    )
    with pytest.raises(HTTPException) as exc:
        resolve_oauth_base_url(req_spoof)
    assert exc.value.status_code == 400


def test_pkce_pair_and_state_token_roundtrip():
    from backend.app.core.oauth import (
        OAuthError,
        create_oauth_state_token,
        generate_pkce_pair,
        verify_oauth_state_token,
    )

    verifier, challenge = generate_pkce_pair()
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert challenge == expected
    assert len(verifier) >= 43

    state_tok = create_oauth_state_token("google", "nonce-state-123", "harry", code_verifier=verifier)
    payload = verify_oauth_state_token(state_tok, "google", "nonce-state-123")
    assert payload["provider"] == "google"
    assert payload["next_page"] == "harry"
    assert payload["code_verifier"] == verifier

    # Wrong provider rejected
    with pytest.raises(OAuthError) as exc1:
        verify_oauth_state_token(state_tok, "github", "nonce-state-123")
    assert exc1.value.reason == "invalid_state"

    # Wrong query state rejected
    with pytest.raises(OAuthError) as exc2:
        verify_oauth_state_token(state_tok, "google", "different-state")
    assert exc2.value.reason == "invalid_state"

    # Tampered token rejected
    with pytest.raises(OAuthError) as exc3:
        verify_oauth_state_token(state_tok + "x", "google", "nonce-state-123")
    assert exc3.value.reason == "invalid_state"

    # Normal access JWT rejected as oauth_state cookie
    access_jwt = create_access_token({"sub": "a@example.com", "user_id": "u1"})
    with pytest.raises(OAuthError) as exc4:
        verify_oauth_state_token(access_jwt, "google", "nonce-state-123")
    assert exc4.value.reason == "invalid_state"


def test_build_authorize_url_params(monkeypatch):
    from urllib.parse import parse_qs, urlparse

    from backend.app.core.oauth import build_authorize_url

    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "g-client-id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-client-id")

    g_url = build_authorize_url(
        "google",
        "https://app.example.com/api/auth/oauth/google/callback",
        "state-g",
        code_challenge="challenge-123",
    )
    gp = urlparse(g_url)
    gq = parse_qs(gp.query)
    assert gp.netloc == "accounts.google.com"
    assert gq["client_id"] == ["g-client-id"]
    assert gq["response_type"] == ["code"]
    assert gq["scope"] == ["openid email profile"]
    assert gq["state"] == ["state-g"]
    assert gq["code_challenge"] == ["challenge-123"]
    assert gq["code_challenge_method"] == ["S256"]
    assert gq["access_type"] == ["online"]

    gh_url = build_authorize_url(
        "github",
        "https://app.example.com/api/auth/oauth/github/callback",
        "state-gh",
    )
    ghp = urlparse(gh_url)
    ghq = parse_qs(ghp.query)
    assert ghp.netloc == "github.com"
    assert ghq["client_id"] == ["gh-client-id"]
    assert ghq["scope"] == ["read:user user:email"]
    assert ghq["state"] == ["state-gh"]
    assert "code_challenge" not in ghq
    assert "code_challenge_method" not in ghq


def test_get_configured_providers_requires_both_id_and_secret(monkeypatch):
    from backend.app.core.oauth import get_configured_providers, is_provider_configured

    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "only-id")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "   ")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "gh-id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "gh-secret")

    assert get_configured_providers() == {"google": False, "github": True}
    assert is_provider_configured("google") is False
    assert is_provider_configured("github") is True
    assert is_provider_configured("unknown") is False


# ── Task 2: Database migration & upsert_oauth_user ──────────────────────────
def test_upsert_oauth_user_creates_and_reuses_user():
    import asyncio

    from backend.app.core.auth_database import auth_db_manager

    async def _run():
        user1 = await auth_db_manager.upsert_oauth_user(
            provider="google",
            provider_user_id="google-sub-1",
            email="NewOAuth@Example.com",
            full_name="OAuth Explorer",
            avatar_url="https://lh3.googleusercontent.com/a/photo.png",
        )
        assert user1["email"] == "newoauth@example.com"
        assert user1["hashed_password"] is None
        assert user1["role"] == "user"
        assert user1["is_active"] is True
        assert user1["avatar_url"] == "https://lh3.googleusercontent.com/a/photo.png"

        # Same provider_user_id with a changed email still resolves to the SAME user ID
        user2 = await auth_db_manager.upsert_oauth_user(
            provider="google",
            provider_user_id="google-sub-1",
            email="changed@example.com",
            full_name="OAuth Explorer Updated",
            avatar_url="https://lh3.googleusercontent.com/a/photo-v2.png",
        )
        assert user2["id"] == user1["id"]

    asyncio.run(_run())


def test_upsert_oauth_user_auto_links_existing_password_and_second_provider(client):
    import asyncio

    from backend.app.core.auth_database import auth_db_manager

    signup = client.post(
        "/api/auth/signup",
        json={"email": "Alice@Example.com", "full_name": "Alice", "password": "StrongPassword!1"},
    )
    assert signup.status_code == 201, signup.text
    original_id = signup.json()["user"]["id"]

    async def _run():
        g_user = await auth_db_manager.upsert_oauth_user(
            provider="google",
            provider_user_id="g-alice",
            email="alice@example.com",
            full_name="Alice Google",
            avatar_url="https://lh3.googleusercontent.com/alice.png",
        )
        assert g_user["id"] == original_id
        # Backfills avatar_url when previously empty
        assert g_user["avatar_url"] == "https://lh3.googleusercontent.com/alice.png"

        gh_user = await auth_db_manager.upsert_oauth_user(
            provider="github",
            provider_user_id="987654",
            email="ALICE@example.com",
            full_name="Alice GitHub",
            avatar_url="https://avatars.githubusercontent.com/u/987654",
        )
        assert gh_user["id"] == original_id
        # Existing avatar_url is preserved instead of overwritten by second provider
        assert gh_user["avatar_url"] == "https://lh3.googleusercontent.com/alice.png"

    asyncio.run(_run())

    # Original email/password login continues to work seamlessly
    pw_login = client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "StrongPassword!1"},
    )
    assert pw_login.status_code == 200
    assert pw_login.json()["user"]["id"] == original_id


def test_upsert_oauth_user_rejects_inactive_user():
    import asyncio

    from backend.app.core.auth_database import auth_db_manager

    async def _run():
        # Case 1: Inactive user matched via existing email
        created = await auth_db_manager.create_user(
            email="banned@example.com",
            full_name="Banned User",
            hashed_password="hashed-value",
        )
        auth_db_manager._in_memory_users["banned@example.com"]["is_active"] = False
        with pytest.raises(PermissionError):
            await auth_db_manager.upsert_oauth_user(
                provider="google",
                provider_user_id="g-banned",
                email="banned@example.com",
                full_name="Banned User",
            )

        # Case 2: Inactive user matched via existing OAuth link
        u2 = await auth_db_manager.upsert_oauth_user(
            provider="github",
            provider_user_id="gh-soon-banned",
            email="soonbanned@example.com",
            full_name="Soon Banned",
        )
        assert u2["id"] != created["id"]
        auth_db_manager._in_memory_users["soonbanned@example.com"]["is_active"] = False
        with pytest.raises(PermissionError):
            await auth_db_manager.upsert_oauth_user(
                provider="github",
                provider_user_id="gh-soon-banned",
                email="soonbanned@example.com",
                full_name="Soon Banned",
            )

    asyncio.run(_run())


def test_upsert_oauth_user_handles_duplicate_race(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from backend.app.core import auth_database as authdb_mod

    class FakeUniqueViolation(Exception):
        pass

    winner_user = {
        "id": "11111111-1111-1111-1111-111111111111",
        "email": "race@example.com",
        "full_name": "Winner",
        "hashed_password": None,
        "is_active": True,
        "is_superuser": False,
        "role": "user",
        "avatar_url": "https://avatars.githubusercontent.com/u/1",
        "created_at": None,
        "updated_at": None,
    }
    state = {"insert_user_calls": 0, "user_created": False}

    class FakeCursor:
        def __init__(self):
            self._one = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql, params=None):
            q = " ".join(sql.split()).upper()
            self._one = None
            if "FROM OAUTH_ACCOUNTS OA" in q:
                # Initially no link; on retry after UniqueViolation return winner
                self._one = dict(winner_user) if state["user_created"] else None
            elif "FROM USERS WHERE LOWER(EMAIL)" in q:
                self._one = dict(winner_user) if state["user_created"] else None
            elif q.startswith("INSERT INTO USERS"):
                state["insert_user_calls"] += 1
                state["user_created"] = True
                # Simulate another Vercel lambda winning the INSERT race
                raise FakeUniqueViolation("duplicate key value violates unique constraint users_email_key")
            elif q.startswith("INSERT INTO OAUTH_ACCOUNTS"):
                return None

        async def fetchone(self):
            return self._one

    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def transaction(self):
            return FakeTx()

    class FakePool:
        @asynccontextmanager
        async def connection(self):
            yield FakeConn()

    class FakeErrors:
        UniqueViolation = FakeUniqueViolation

    class FakePsycopg:
        errors = FakeErrors

    mgr = authdb_mod.AuthDatabaseManager()
    mgr.pool = FakePool()
    mgr._is_in_memory = False
    mgr._initialized = True

    monkeypatch.setattr(authdb_mod, "psycopg", FakePsycopg)
    monkeypatch.setattr(settings, "AUTH_DATABASE_URL", "postgresql://fake:fake@localhost:5432/test")

    result = asyncio.run(
        mgr.upsert_oauth_user(
            provider="github",
            provider_user_id="race-1",
            email="race@example.com",
            full_name="Race User",
            avatar_url="https://avatars.githubusercontent.com/u/1",
        )
    )
    assert state["insert_user_calls"] == 1
    assert result["id"] == winner_user["id"]
    assert result["email"] == "race@example.com"


def test_auth_schema_migration_sql_is_lock_safe():
    import asyncio
    from contextlib import asynccontextmanager

    from backend.app.core.auth_database import AuthDatabaseManager

    captured = []

    class FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql, params=None):
            captured.append(sql)

    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def transaction(self):
            return FakeTx()

    class FakePool:
        @asynccontextmanager
        async def connection(self):
            yield FakeConn()

    mgr = AuthDatabaseManager()
    mgr.pool = FakePool()
    asyncio.run(mgr._create_tables())

    sql = "\n".join(captured)
    assert "information_schema.columns" in sql
    assert "is_nullable = 'NO'" in sql
    assert "ALTER COLUMN hashed_password DROP NOT NULL" in sql
    assert "avatar_url" in sql
    assert "CREATE TABLE IF NOT EXISTS oauth_accounts" in sql
    assert "UNIQUE(provider, provider_user_id)" in sql


# ── Task 3: Endpoints, mocked httpx provider flows, & security hardening ────
def _configure_oauth(monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "test-google-client-id")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "test-google-client-secret")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "test-github-client-id")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "test-github-client-secret")
    monkeypatch.setattr(settings, "OAUTH_REDIRECT_BASE_URL", "https://sushovan-ai-portfolio.vercel.app")


def _install_mock_httpx(monkeypatch, handler):
    import httpx

    from backend.app.core import oauth as oauth_mod

    orig_client = httpx.AsyncClient
    transport = httpx.MockTransport(handler)

    def _factory(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client(*args, **kwargs)

    monkeypatch.setattr(oauth_mod.httpx, "AsyncClient", _factory)


def _extract_state_cookie_and_query(resp):
    from urllib.parse import parse_qs, urlparse

    assert resp.status_code == 302, resp.text
    loc = urlparse(resp.headers["location"])
    state = parse_qs(loc.query)["state"][0]
    set_cookie = resp.headers.get("set-cookie", "")
    assert "oauth_state=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()
    assert "path=/api/auth/oauth" in set_cookie.lower()
    cookie_val = resp.cookies.get("oauth_state")
    assert cookie_val
    return state, cookie_val, loc


def test_oauth_providers_endpoint(client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "")
    r = client.get("/api/auth/oauth/providers")
    assert r.status_code == 200
    assert r.json() == {"google": False, "github": False}

    _configure_oauth(monkeypatch)
    r2 = client.get("/api/auth/oauth/providers")
    assert r2.status_code == 200
    assert r2.json() == {"google": True, "github": True}


def test_oauth_login_unknown_provider_404_and_unconfigured_503(client, monkeypatch):
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GOOGLE_CLIENT_SECRET", "")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_ID", "")
    monkeypatch.setattr(settings, "GITHUB_CLIENT_SECRET", "")

    assert client.get("/api/auth/oauth/twitter/login", follow_redirects=False).status_code == 404
    assert client.get("/api/auth/oauth/google/login", follow_redirects=False).status_code == 503
    assert client.get("/api/auth/oauth/github/login", follow_redirects=False).status_code == 503


def test_oauth_login_redirects_and_sets_httponly_state_cookie(client, monkeypatch):
    from urllib.parse import parse_qs

    _configure_oauth(monkeypatch)

    r_google = client.get("/api/auth/oauth/google/login?next=harry", follow_redirects=False)
    state_g, _, loc_g = _extract_state_cookie_and_query(r_google)
    q_g = parse_qs(loc_g.query)
    assert loc_g.netloc == "accounts.google.com"
    assert state_g
    assert q_g["code_challenge_method"] == ["S256"]
    assert q_g["code_challenge"][0]
    assert q_g["redirect_uri"] == ["https://sushovan-ai-portfolio.vercel.app/api/auth/oauth/google/callback"]

    r_github = client.get("/api/auth/oauth/github/login?next=https://evil.example.com", follow_redirects=False)
    state_gh, _, loc_gh = _extract_state_cookie_and_query(r_github)
    q_gh = parse_qs(loc_gh.query)
    assert loc_gh.netloc == "github.com"
    assert state_gh
    assert q_gh["scope"] == ["read:user user:email"]
    assert "code_challenge" not in q_gh
    assert q_gh["redirect_uri"] == ["https://sushovan-ai-portfolio.vercel.app/api/auth/oauth/github/callback"]


def test_google_callback_success_sets_cookie_and_clean_redirect(client, monkeypatch):
    from urllib.parse import parse_qs, urlparse

    import httpx

    _configure_oauth(monkeypatch)
    seen_verifier = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            body = parse_qs(request.content.decode())
            seen_verifier["val"] = body.get("code_verifier", [None])[0]
            return httpx.Response(200, json={"access_token": "g-access-tok", "token_type": "Bearer"})
        if request.url.host == "openidconnect.googleapis.com":
            assert request.headers.get("authorization") == "Bearer g-access-tok"
            return httpx.Response(
                200,
                json={
                    "sub": "google-12345",
                    "email": "Explorer@Gmail.com",
                    "email_verified": True,
                    "name": "Google Explorer",
                    "picture": "https://lh3.googleusercontent.com/pic.png",
                },
            )
        return httpx.Response(404)

    _install_mock_httpx(monkeypatch, handler)

    r_login = client.get("/api/auth/oauth/google/login?next=harry", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)

    r_cb = client.get(
        f"/api/auth/oauth/google/callback?code=auth-code-1&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_cb.status_code == 302, r_cb.text
    assert seen_verifier["val"] and len(seen_verifier["val"]) >= 43

    loc = r_cb.headers["location"]
    assert loc == "https://sushovan-ai-portfolio.vercel.app/?oauth=success&page=harry"
    parsed = urlparse(loc)
    assert "token" not in parsed.query and "code" not in parsed.query

    set_cookie_all = "\n".join(r_cb.headers.get_list("set-cookie")).lower()
    assert "access_token=" in set_cookie_all
    assert "httponly" in set_cookie_all
    assert "oauth_state=" in set_cookie_all
    assert "max-age=0" in set_cookie_all

    # Cookie-only refresh bootstrap works cleanly and returns profile with avatar_url
    fresh = type(client)(client.app)
    fresh.cookies.set("access_token", r_cb.cookies.get("access_token"))
    r_ref = fresh.post("/api/auth/refresh")
    assert r_ref.status_code == 200, r_ref.text
    data = r_ref.json()
    assert data["access_token"]
    assert data["user"]["email"] == "explorer@gmail.com"
    assert data["user"]["full_name"] == "Google Explorer"
    assert data["user"]["avatar_url"] == "https://lh3.googleusercontent.com/pic.png"


def test_github_callback_success_and_auto_links_password_user(client, monkeypatch):
    import httpx

    _configure_oauth(monkeypatch)
    signup = client.post(
        "/api/auth/signup",
        json={"email": "dev@example.com", "full_name": "Dev User", "password": "MyPassword!99"},
    )
    assert signup.status_code == 201
    existing_id = signup.json()["user"]["id"]

    seen_endpoints = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_endpoints.append((request.url.host, request.url.path))
        if request.url.host == "github.com":
            assert request.headers.get("accept") == "application/json"
            return httpx.Response(200, json={"access_token": "gh-access-tok", "token_type": "bearer"})
        if request.url.path == "/user":
            return httpx.Response(
                200,
                json={
                    "id": 424242,
                    "login": "devuser",
                    "name": "Dev GitHub",
                    "email": None,  # private email
                    "avatar_url": "https://avatars.githubusercontent.com/u/424242",
                },
            )
        if request.url.path == "/user/emails":
            return httpx.Response(
                200,
                json=[
                    {"email": "secondary@example.com", "primary": False, "verified": True},
                    {"email": "DEV@example.com", "primary": True, "verified": True},
                ],
            )
        return httpx.Response(404)

    _install_mock_httpx(monkeypatch, handler)

    r_login = client.get("/api/auth/oauth/github/login?next=tour", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)

    r_cb = client.get(
        f"/api/auth/oauth/github/callback?code=gh-code&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    assert r_cb.headers["location"] == "https://sushovan-ai-portfolio.vercel.app/?oauth=success&page=tour"
    assert ("api.github.com", "/user") in seen_endpoints
    assert ("api.github.com", "/user/emails") in seen_endpoints

    fresh = type(client)(client.app)
    fresh.cookies.set("access_token", r_cb.cookies.get("access_token"))
    me = fresh.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["id"] == existing_id
    assert me.json()["avatar_url"] == "https://avatars.githubusercontent.com/u/424242"

    # Existing password login still works
    pw = client.post("/api/auth/login", json={"email": "dev@example.com", "password": "MyPassword!99"})
    assert pw.status_code == 200
    assert pw.json()["user"]["id"] == existing_id


def test_github_callback_rejects_unverified_primary_email(client, monkeypatch):
    import httpx

    from backend.app.core.auth_database import auth_db_manager

    _configure_oauth(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "github.com":
            return httpx.Response(200, json={"access_token": "gh-tok"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 999, "login": "ghost", "email": None})
        if request.url.path == "/user/emails":
            return httpx.Response(
                200,
                json=[
                    {"email": "other@example.com", "primary": False, "verified": True},
                    {"email": "victim@example.com", "primary": True, "verified": False},
                ],
            )
        return httpx.Response(404)

    _install_mock_httpx(monkeypatch, handler)

    r_login = client.get("/api/auth/oauth/github/login", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)
    r_cb = client.get(
        f"/api/auth/oauth/github/callback?code=gh-code&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    assert r_cb.headers["location"] == "https://sushovan-ai-portfolio.vercel.app/?oauth=error&reason=email_not_verified&page=login"
    assert "max-age=0" in "\n".join(r_cb.headers.get_list("set-cookie")).lower()
    assert auth_db_manager._in_memory_users == {}


def test_google_callback_rejects_unverified_email(client, monkeypatch):
    import httpx

    _configure_oauth(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "g-tok"})
        return httpx.Response(
            200,
            json={"sub": "g-unv", "email": "unv@example.com", "email_verified": False},
        )

    _install_mock_httpx(monkeypatch, handler)

    r_login = client.get("/api/auth/oauth/google/login", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)
    r_cb = client.get(
        f"/api/auth/oauth/google/callback?code=c&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    assert r_cb.headers["location"] == "https://sushovan-ai-portfolio.vercel.app/?oauth=error&reason=email_not_verified&page=login"


def test_oauth_callback_rejects_invalid_state_variants(client, monkeypatch):
    _configure_oauth(monkeypatch)

    # 1. Missing cookie
    r1 = client.get("/api/auth/oauth/google/callback?code=abc&state=xyz", follow_redirects=False)
    assert r1.status_code == 302
    assert "reason=invalid_state" in r1.headers["location"]

    # 2. Mismatched state
    r_login = client.get("/api/auth/oauth/google/login", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)
    r2 = client.get(
        "/api/auth/oauth/google/callback?code=abc&state=wrong-state",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r2.status_code == 302
    assert "reason=invalid_state" in r2.headers["location"]

    # 3. Cross-provider cookie replay (google cookie sent to github callback)
    r3 = client.get(
        f"/api/auth/oauth/github/callback?code=abc&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r3.status_code == 302
    assert "reason=invalid_state" in r3.headers["location"]

    # 4. Tampered cookie
    r4 = client.get(
        f"/api/auth/oauth/google/callback?code=abc&state={state}",
        cookies={"oauth_state": state_cookie + "tampered"},
        follow_redirects=False,
    )
    assert r4.status_code == 302
    assert "reason=invalid_state" in r4.headers["location"]


def test_oauth_callback_handles_access_denied_and_upstream_errors(client, monkeypatch):
    import httpx

    _configure_oauth(monkeypatch)

    r_login = client.get("/api/auth/oauth/google/login", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)

    r_denied = client.get(
        f"/api/auth/oauth/google/callback?error=access_denied&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_denied.status_code == 302
    assert "reason=access_denied" in r_denied.headers["location"]

    # Upstream timeout -> safe provider_error redirect (never 500)
    def timeout_handler(request: httpx.Request):
        raise httpx.ReadTimeout("provider timed out")

    _install_mock_httpx(monkeypatch, timeout_handler)
    r_timeout = client.get(
        f"/api/auth/oauth/google/callback?code=abc&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_timeout.status_code == 302
    assert "reason=provider_error" in r_timeout.headers["location"]

    # Malformed JSON from GitHub -> safe provider_error redirect
    def bad_json_handler(request: httpx.Request):
        return httpx.Response(200, text="<html>upstream outage</html>")

    _install_mock_httpx(monkeypatch, bad_json_handler)
    r_gh_login = client.get("/api/auth/oauth/github/login", follow_redirects=False)
    gh_state, gh_cookie, _ = _extract_state_cookie_and_query(r_gh_login)
    r_bad = client.get(
        f"/api/auth/oauth/github/callback?code=abc&state={gh_state}",
        cookies={"oauth_state": gh_cookie},
        follow_redirects=False,
    )
    assert r_bad.status_code == 302
    assert "reason=provider_error" in r_bad.headers["location"]


def test_oauth_callback_rejects_deactivated_user(client, monkeypatch):
    import httpx

    from backend.app.core.auth_database import auth_db_manager

    _configure_oauth(monkeypatch)
    client.post(
        "/api/auth/signup",
        json={"email": "disabled@example.com", "full_name": "Disabled", "password": "ValidPassword!1"},
    )
    auth_db_manager._in_memory_users["disabled@example.com"]["is_active"] = False

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "g-tok"})
        return httpx.Response(
            200,
            json={"sub": "g-dis", "email": "disabled@example.com", "email_verified": True, "name": "Disabled"},
        )

    _install_mock_httpx(monkeypatch, handler)
    r_login = client.get("/api/auth/oauth/google/login", follow_redirects=False)
    state, state_cookie, _ = _extract_state_cookie_and_query(r_login)
    r_cb = client.get(
        f"/api/auth/oauth/google/callback?code=abc&state={state}",
        cookies={"oauth_state": state_cookie},
        follow_redirects=False,
    )
    assert r_cb.status_code == 302
    assert "reason=account_disabled" in r_cb.headers["location"]


def test_oauth_only_user_uniform_401_and_can_add_password(client, monkeypatch):
    import asyncio

    from backend.app.core.auth_database import auth_db_manager

    asyncio.run(
        auth_db_manager.upsert_oauth_user(
            provider="google",
            provider_user_id="g-only",
            email="onlyoauth@example.com",
            full_name="OAuth Only",
        )
    )

    oauth_pw = client.post("/api/auth/login", json={"email": "onlyoauth@example.com", "password": "AnyPassword!1"})
    unknown_pw = client.post("/api/auth/login", json={"email": "nobody@example.com", "password": "AnyPassword!1"})
    assert oauth_pw.status_code == unknown_pw.status_code == 401
    assert oauth_pw.json()["detail"] == unknown_pw.json()["detail"]

    # OAuth-only user must NOT expose reset_token via /forgot-password JSON (prevents takeover)
    forgot = client.post("/api/auth/forgot-password", json={"email": "onlyoauth@example.com"})
    assert forgot.status_code == 400
    assert "reset_token" not in forgot.json()


def test_oauth_state_token_rejected_as_bearer(client):
    from backend.app.core.oauth import create_oauth_state_token
    from backend.app.core.security import create_reset_token

    client.post(
        "/api/auth/signup",
        json={"email": "tokcheck@example.com", "full_name": "Tok Check", "password": "StrongPassword!1"},
    )
    reset_tok = create_reset_token("tokcheck@example.com", "u-1")
    state_tok = create_oauth_state_token("google", "s-1", "home")

    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {reset_tok}"}).status_code == 401
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {state_tok}"}).status_code == 401


def test_oauth_providers_and_login_skip_db_init(client, monkeypatch):
    from backend.app.core.auth_database import auth_db_manager

    _configure_oauth(monkeypatch)
    calls = []

    async def spy_init(*args, **kwargs):
        calls.append("init")

    monkeypatch.setattr(auth_db_manager, "_initialized", False)
    monkeypatch.setattr(auth_db_manager, "initialize", spy_init)

    assert client.get("/api/auth/oauth/providers").status_code == 200
    assert client.get("/api/auth/oauth/google/login", follow_redirects=False).status_code == 302
    assert client.get("/api/auth/oauth/github/login", follow_redirects=False).status_code == 302
    assert client.get("/api/auth/oauth/google/callback?code=x&state=bad", follow_redirects=False).status_code == 302
    assert calls == []


# ── Review Fix Regression Tests ─────────────────────────────────────────────
def test_sanitize_avatar_url_strict():
    from backend.app.core.oauth import sanitize_avatar_url

    assert sanitize_avatar_url("https://lh3.googleusercontent.com/a/photo.png") == "https://lh3.googleusercontent.com/a/photo.png"
    assert sanitize_avatar_url("http://avatars.githubusercontent.com/u/1") is None
    assert sanitize_avatar_url("javascript:alert(1)") is None
    assert sanitize_avatar_url("data:image/png;base64,abc") is None
    assert sanitize_avatar_url("https://") is None
    assert sanitize_avatar_url("https://user:pass@evil.com/a.png") is None
    assert sanitize_avatar_url("https://evil.com/a\nb.png") is None
    assert sanitize_avatar_url("https://evil.com/" + "a" * 1025) is None
    assert sanitize_avatar_url(None) is None


def test_upsert_oauth_user_step3_race_deletes_orphan_and_returns_canonical(monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from backend.app.core import auth_database as authdb_mod

    canonical_user = {
        "id": "22222222-2222-2222-2222-222222222222",
        "email": "canonical@example.com",
        "full_name": "Canonical",
        "hashed_password": None,
        "avatar_url": "https://avatars.githubusercontent.com/u/2",
        "is_active": True,
        "is_superuser": False,
        "role": "user",
        "created_at": None,
        "updated_at": None,
    }
    events = {"deleted_ids": [], "tx_entered": 0, "oa_select_count": 0}

    class FakeCursor:
        def __init__(self):
            self._one = None
            self.rowcount = 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql, params=None):
            q = " ".join(sql.split()).upper()
            self._one = None
            self.rowcount = 1
            if "FROM OAUTH_ACCOUNTS OA" in q:
                events["oa_select_count"] += 1
                if events["oa_select_count"] >= 2:
                    self._one = dict(canonical_user)
            elif "FROM USERS WHERE LOWER(EMAIL)" in q:
                self._one = None
            elif q.startswith("INSERT INTO USERS"):
                self._one = {
                    **canonical_user,
                    "id": params[0],
                    "email": params[1],
                }
            elif q.startswith("INSERT INTO OAUTH_ACCOUNTS"):
                # Simulate another worker linking (provider, provider_user_id) first
                self.rowcount = 0
            elif q.startswith("DELETE FROM USERS"):
                events["deleted_ids"].append(params[0])

        async def fetchone(self):
            return self._one

    class FakeTx:
        async def __aenter__(self):
            events["tx_entered"] += 1
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def transaction(self):
            return FakeTx()

    class FakePool:
        @asynccontextmanager
        async def connection(self):
            yield FakeConn()

    mgr = authdb_mod.AuthDatabaseManager()
    mgr.pool = FakePool()
    mgr._is_in_memory = False
    mgr._initialized = True
    monkeypatch.setattr(settings, "AUTH_DATABASE_URL", "postgresql://fake:fake@localhost:5432/test")

    res = asyncio.run(
        mgr.upsert_oauth_user("github", "gh-race-2", "other@example.com", "Other", None)
    )
    assert events["tx_entered"] >= 1
    assert len(events["deleted_ids"]) == 1
    assert events["deleted_ids"][0] != canonical_user["id"]
    assert res["id"] == canonical_user["id"]


def test_avatar_migration_sql_uses_if_not_exists():
    import asyncio
    from contextlib import asynccontextmanager

    from backend.app.core.auth_database import AuthDatabaseManager

    captured = []

    class FakeCursor:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def execute(self, sql, params=None):
            captured.append(sql)

    class FakeTx:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeConn:
        def cursor(self):
            return FakeCursor()

        def transaction(self):
            return FakeTx()

    class FakePool:
        @asynccontextmanager
        async def connection(self):
            yield FakeConn()

    mgr = AuthDatabaseManager()
    mgr.pool = FakePool()
    asyncio.run(mgr._create_tables())
    assert "ADD COLUMN IF NOT EXISTS avatar_url TEXT" in "\n".join(captured)


def test_oauth_edge_cases_expired_reset_state_empty_code_and_provider_failures(client, monkeypatch):
    from datetime import datetime, timedelta, timezone

    import httpx
    import jwt

    from backend.app.core.security import create_reset_token

    _configure_oauth(monkeypatch)

    # 1. Expired oauth_state cookie rejected
    exp_tok = jwt.encode(
        {
            "token_type": "oauth_state",
            "provider": "google",
            "state": "s1",
            "next_page": "home",
            "exp": datetime.now(timezone.utc) - timedelta(seconds=5),
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    r_exp = client.get(
        "/api/auth/oauth/google/callback?code=c&state=s1",
        cookies={"oauth_state": exp_tok},
        follow_redirects=False,
    )
    assert "reason=invalid_state" in r_exp.headers["location"]

    # 2. reset_password JWT rejected as oauth_state cookie
    reset_tok = create_reset_token("a@example.com", "u1")
    r_rst = client.get(
        "/api/auth/oauth/google/callback?code=c&state=s1",
        cookies={"oauth_state": reset_tok},
        follow_redirects=False,
    )
    assert "reason=invalid_state" in r_rst.headers["location"]

    # 3. error=access_denied without valid state must return invalid_state (not access_denied)
    r_csrf_err = client.get(
        "/api/auth/oauth/google/callback?error=access_denied&state=forged",
        follow_redirects=False,
    )
    assert "reason=invalid_state" in r_csrf_err.headers["location"]

    # 4. Empty code with valid state returns provider_error
    r_login = client.get("/api/auth/oauth/Google/login", follow_redirects=False)
    state, cookie, _ = _extract_state_cookie_and_query(r_login)
    r_nocode = client.get(
        f"/api/auth/oauth/google/callback?code=&state={state}",
        cookies={"oauth_state": cookie},
        follow_redirects=False,
    )
    assert "reason=provider_error" in r_nocode.headers["location"]

    # 5. Google string "true" email_verified rejected (strict bool required)
    def g_str_verified(request: httpx.Request):
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "tok"})
        return httpx.Response(200, json={"sub": "1", "email": "x@example.com", "email_verified": "true"})

    _install_mock_httpx(monkeypatch, g_str_verified)
    r_gs = client.get(
        f"/api/auth/oauth/google/callback?code=c&state={state}",
        cookies={"oauth_state": cookie},
        follow_redirects=False,
    )
    assert "reason=email_not_verified" in r_gs.headers["location"]

    # 6. GitHub partial gather failure (user=200, emails=500) -> provider_error
    def gh_partial_fail(request: httpx.Request):
        if request.url.host == "github.com":
            return httpx.Response(200, json={"access_token": "tok"})
        if request.url.path == "/user":
            return httpx.Response(200, json={"id": 12, "login": "u"})
        return httpx.Response(500, json={"message": "boom"})

    _install_mock_httpx(monkeypatch, gh_partial_fail)
    r_ghl = client.get("/api/auth/oauth/github/login", follow_redirects=False)
    gh_s, gh_c, _ = _extract_state_cookie_and_query(r_ghl)
    r_ghp = client.get(
        f"/api/auth/oauth/github/callback?code=c&state={gh_s}",
        cookies={"oauth_state": gh_c},
        follow_redirects=False,
    )
    assert "reason=provider_error" in r_ghp.headers["location"]

    # 7. GitHub 200 error payload -> provider_error
    def gh_err_payload(request: httpx.Request):
        return httpx.Response(200, json={"error": "bad_verification_code"})

    _install_mock_httpx(monkeypatch, gh_err_payload)
    r_ghe = client.get(
        f"/api/auth/oauth/github/callback?code=c&state={gh_s}",
        cookies={"oauth_state": gh_c},
        follow_redirects=False,
    )
    assert "reason=provider_error" in r_ghe.headers["location"]
