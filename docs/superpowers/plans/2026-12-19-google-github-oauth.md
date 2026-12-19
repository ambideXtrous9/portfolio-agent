# Google & GitHub OAuth Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add server-side Google and GitHub OAuth 2.0 login (with auto-linking on verified email, Vercel-safe stateless cookies, low-latency cold starts, and comprehensive edge-case tests) to `Streamlit-AI-Portfolio`.

**Architecture:** Zero-dependency OAuth 2.0 Authorization Code flow inside FastAPI using existing `httpx`, `pyjwt`, and `psycopg`. Stateless signed `httpOnly` `oauth_state` cookies (+ PKCE `S256` for Google) avoid server session state across Vercel serverless workers; `oauth_accounts` in PostgreSQL (with in-memory fallback) links providers to `users` on verified email. On callback success, the backend sets the existing `httpOnly` `access_token` cookie and redirects to `/?oauth=success&page=<safe_tab>`, where the frontend bootstraps `localStorage` via `POST /api/auth/refresh` before opening the requested tab.

**Tech Stack:** FastAPI, Pydantic Settings, PyJWT (HS256), `httpx`, `psycopg` / `psycopg_pool`, vanilla HTML/CSS/JS SPA, Vercel Serverless (`api/index.py`, `vercel.json`), pytest, ruff.

**Spec:** [docs/superpowers/specs/2026-12-19-google-github-oauth-design.md](../specs/2026-12-19-google-github-oauth-design.md)

## Global Constraints
- Zero new Python dependencies in `pyproject.toml` or `requirements.txt` (reuse `httpx>=0.27.0`, `pyjwt>=2.8.0`, `psycopg>=3.2.0`).
- Do not modify `.vercelignore` or `vercel.json` CSP/excludeFiles (keeps PR #8 prebuilt symlink compatibility and strict CSP intact).
- Never put JWTs, OAuth codes, or provider tokens into redirect URLs, logs, or browser history.
- Only link/create accounts when provider confirms verified email (`email_verified is True` for Google; `primary is True and verified is True` from `/user/emails` for GitHub).
- Pass `backend/tests/test_static_hardening.py` (no third-party CDN scripts without pinned version + SRI, no raw `marked.parse`), `test_sprint1_security.py`, `test_session_stability.py`, and `ruff check`.
- Keep all OAuth-only users returning uniform `401 Incorrect email or password.` on password login.
- Inline SVG brand icons only; avatar URLs rendered only when starting with `https://`.

## Review Focus
1. **Concurrent callback race:** Two simultaneous callbacks for the same `(provider, provider_user_id)` or same verified email must not raise 500 `UniqueViolation`; `upsert_oauth_user` must re-read the winning row and return the single canonical user (Task 2 test: `test_upsert_oauth_user_handles_duplicate_race`).
2. **GitHub private / mixed verification emails:** When `/user` has `email: null` and `/user/emails` has an unverified primary email plus a verified non-primary email (or empty list), callback must redirect with `reason=email_not_verified` rather than trusting an unverified email (Task 3 test: `test_github_callback_rejects_unverified_primary_email`).
3. **Host header injection & Vercel dynamic origins:** Comma-separated `x-forwarded-host`/`x-forwarded-proto` on Vercel (`VERCEL_URL`, `VERCEL_PROJECT_PRODUCTION_URL`) must resolve cleanly, while an arbitrary spoofed `Host` / `X-Forwarded-Host` must return `400` when `OAUTH_REDIRECT_BASE_URL` is unset (Task 1 tests: `test_resolve_oauth_base_url_allows_vercel_and_rejects_spoofed_host`).
4. **Cross-token confusion & Vercel cold-start latency:** An `oauth_state` or `reset_password` JWT must never be accepted as a Bearer/cookie session token in `deps.py`, and `/api/auth/oauth/providers` + `/api/auth/oauth/{provider}/login` must bypass `auth_db_manager.initialize()` in `ensure_db_initialized` middleware (Task 3 tests: `test_oauth_state_token_rejected_as_bearer`, `test_oauth_providers_and_login_skip_db_init`).
5. **Frontend OAuth return ordering & unsafe avatar URL:** Returning to `/?oauth=success&page=harry` with empty `localStorage` must run cookie bootstrap BEFORE `pageParam` tab gating (so user lands on `tab-harry` without a login-modal flash), and non-`https://` `avatar_url` values (e.g., `javascript:alert(1)`) must fall back to initials (Task 4 tests / JS verification).

---

### Task 1: OAuth Configuration, Security Helpers, & Pure OAuth Client (`config.py`, `core/oauth.py`, `.env.example`)

**Files:**
- Modify: `backend/app/config.py`
- Create: `backend/app/core/oauth.py`
- Modify: `.env.example`
- Test: `backend/tests/test_oauth_auth.py` (config & pure helper tests)

**Interfaces:**
- Produces in `backend/app/config.py` (`Settings`):
  - `GOOGLE_CLIENT_ID: str`, `GOOGLE_CLIENT_SECRET: str`
  - `GITHUB_CLIENT_ID: str`, `GITHUB_CLIENT_SECRET: str`
  - `OAUTH_REDIRECT_BASE_URL: str`
  - `OAUTH_STATE_EXPIRE_MINUTES: int` (default `10`)
- Produces in `backend/app/core/oauth.py`:
  - `SUPPORTED_PROVIDERS: tuple[str, ...] = ("google", "github")`
  - `ALLOWED_NEXT_PAGES: frozenset[str]` (`home`, `stock`, `harry`, `tour`, `voice`, `yolo`, `classifier`, `cluster`, `social`, `login`)
  - `OAuthError(Exception)` with `.reason: str` (one of `access_denied`, `invalid_state`, `email_not_verified`, `not_configured`, `account_disabled`, `provider_error`)
  - `OAuthProfile` dataclass: `provider: str`, `provider_user_id: str`, `email: str`, `full_name: str`, `avatar_url: Optional[str]`
  - `get_configured_providers() -> dict[str, bool]`
  - `is_provider_configured(provider: str) -> bool`
  - `sanitize_next_page(next_page: Optional[str]) -> str`
  - `resolve_oauth_base_url(request: Request) -> str` (raises `HTTPException(400)` for untrusted host)
  - `build_redirect_uri(base_url: str, provider: str) -> str` (always `<base_url>/api/auth/oauth/{provider}/callback`)
  - `generate_pkce_pair() -> tuple[str, str]` (`(code_verifier, s256_code_challenge)`)
  - `create_oauth_state_token(provider: str, state: str, next_page: str, code_verifier: Optional[str] = None) -> str`
  - `verify_oauth_state_token(token: str, expected_provider: str, query_state: str) -> dict` (raises `OAuthError("invalid_state")`)
  - `build_authorize_url(provider: str, redirect_uri: str, state: str, code_challenge: Optional[str] = None) -> str`
  - `async def fetch_oauth_profile(provider: str, code: str, redirect_uri: str, code_verifier: Optional[str] = None) -> OAuthProfile` (uses per-call `httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0))`; runs GitHub `/user` and `/user/emails` concurrently via `asyncio.gather`; maps timeouts/HTTP errors/malformed JSON to `OAuthError("provider_error")` and unverified emails to `OAuthError("email_not_verified")`; validates avatar URL starts with `https://`)

- [ ] **Step 1: Write failing unit tests in `backend/tests/test_oauth_auth.py`**
  - `test_sanitize_next_page_prevents_open_redirect`: checks valid tabs pass through, `https://evil.com`, `//evil.com`, `../admin`, empty/None return `"home"`.
  - `test_resolve_oauth_base_url_allows_vercel_and_rejects_spoofed_host`: checks explicit `OAUTH_REDIRECT_BASE_URL` wins (stripping trailing `/`), comma-separated `x-forwarded-proto`/`x-forwarded-host` matching `CORS_ORIGINS`, `CORS_ORIGIN_REGEX`, `VERCEL_URL`, `VERCEL_PROJECT_PRODUCTION_URL`, and `localhost`/`127.0.0.1` succeed, while `evil.example.com` raises `HTTPException(400)`.
  - `test_pkce_pair_and_state_token_roundtrip`: verifies S256 challenge format (`urlsafe_b64encode(sha256(verifier))` without `=`), state token verifies matching provider + state, rejects mismatched provider, mismatched state, tampered token, or `access` token.
  - `test_build_authorize_url_params`: Google includes `code_challenge`, `code_challenge_method=S256`, `scope=openid email profile`, `access_type=online`; GitHub includes `scope=read:user user:email` and omits PKCE params.
  - `test_get_configured_providers_requires_both_id_and_secret`: partial config (`client_id` without `client_secret`) reports `False`.

- [ ] **Step 2: Run pytest on the new tests to confirm they fail**
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py -v`
  - Expected: FAIL (`ImportError` / missing module `backend.app.core.oauth`).

- [ ] **Step 3: Add OAuth settings to `backend/app/config.py`, document them in `.env.example`, and implement `backend/app/core/oauth.py`**
  - Update `Settings` in `backend/app/config.py` with `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `OAUTH_REDIRECT_BASE_URL`, `OAUTH_STATE_EXPIRE_MINUTES`.
  - Document the new vars and exact callback URLs in `.env.example`.
  - Implement `backend/app/core/oauth.py` with the exact interfaces above. Note:
    - Strip whitespace from env vars before checking/using them.
    - For Google userinfo, require `sub`, non-empty `email`, and `email_verified is True`.
    - For GitHub, run `GET https://api.github.com/user` and `GET https://api.github.com/user/emails` concurrently with `asyncio.gather()`, pick the email entry where `entry.get("primary") is True and entry.get("verified") is True`, normalize email with `.strip().lower()`, and require non-empty `id`.
    - Sanitize `avatar_url` to accept only `https://` URLs (otherwise `None`).

- [ ] **Step 4: Re-run pytest on Task 1 tests**
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py -v`
  - Expected: PASS.

---

### Task 2: Database Migration & `upsert_oauth_user` (`auth_database.py`, `schemas/auth.py`, `conftest.py`)

**Files:**
- Modify: `backend/app/core/auth_database.py`
- Modify: `backend/app/schemas/auth.py`
- Modify: `backend/tests/conftest.py`
- Test: `backend/tests/test_oauth_auth.py`

**Interfaces:**
- Consumes: `OAuthProfile` fields (passed as primitives to keep `auth_database.py` decoupled from `oauth.py`).
- Produces:
  - `UserResponse.avatar_url: Optional[str] = None` in `backend/app/schemas/auth.py`
  - `AuthDatabaseManager._in_memory_oauth_accounts: Dict[tuple[str, str], Dict[str, Any]]` (cleared in `conftest.py`)
  - `async def upsert_oauth_user(self, provider: str, provider_user_id: str, email: str, full_name: str, avatar_url: Optional[str] = None) -> Dict[str, Any]`
    - Raises `PermissionError("Account is deactivated.")` if linked or email-matched user has `is_active=False`.
    - Raises `RuntimeError` if Postgres is configured (`settings.effective_auth_db_uri`) but unavailable (matching `create_user` contract).
  - `async def get_oauth_accounts_for_user(self, user_id: str) -> list[Dict[str, Any]]` (minimal helper useful for assertions / future linking UI; wait — keep YAGNI and only add if needed in tests or endpoints! Let's skip unless tests need it — tests can inspect `_in_memory_oauth_accounts` or returned user id).

- [ ] **Step 1: Write failing tests in `backend/tests/test_oauth_auth.py`**
  - `test_upsert_oauth_user_creates_and_reuses_user`: first call creates user with `hashed_password is None`, `avatar_url`, `role == "user"`, `is_active is True`; second call with same `(provider, provider_user_id)` returns the same `id` (even if provider email changed!).
  - `test_upsert_oauth_user_auto_links_existing_password_and_second_provider`: signs up user with password via `/api/auth/signup` (`Alice@Example.com`), calls `upsert_oauth_user("google", "g-1", "alice@example.com", ...)` -> same `user_id` AND password login still works; calls `upsert_oauth_user("github", "12345", "ALICE@example.com", ...)` -> same `user_id` AND backfills `avatar_url` only when empty.
  - `test_upsert_oauth_user_rejects_inactive_user`: inactive user matched by provider link OR by email raises `PermissionError`.
  - `test_upsert_oauth_user_handles_duplicate_race`: simulates Postgres `UniqueViolation` on concurrent `INSERT INTO users` / `INSERT INTO oauth_accounts` with a lightweight fake pool/cursor verifying recovery returns the winning row instead of raising `RuntimeError`.
  - `test_auth_schema_migration_sql_is_lock_safe`: verifies `_create_tables()` SQL uses conditional `DO $$ ... END $$;` guard checking `information_schema.columns` for `hashed_password` nullability and `avatar_url` column creation, plus `CREATE TABLE IF NOT EXISTS oauth_accounts` with `UNIQUE(provider, provider_user_id)`.

- [ ] **Step 2: Run pytest to confirm failure**
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py -k upsert_oauth_user -v`
  - Expected: FAIL (`AttributeError: upsert_oauth_user`).

- [ ] **Step 3: Implement schema migration, `avatar_url` selection/response, and `upsert_oauth_user`**
  - In `backend/app/schemas/auth.py`: add `avatar_url: Optional[str] = Field(default=None, description="Optional HTTPS avatar URL")`.
  - In `backend/app/core/auth_database.py`:
    - Add `self._in_memory_oauth_accounts: Dict[tuple, Dict[str, Any]] = {}` in `__init__`.
    - Update `_create_tables()` SQL with conditional `DO $$` block to drop `NOT NULL` on `users.hashed_password` only when `is_nullable = 'NO'`, add `avatar_url TEXT` only if missing (or `ADD COLUMN IF NOT EXISTS`), and create `oauth_accounts` + `idx_oauth_accounts_user_id`.
    - Include `avatar_url` in `SELECT` queries in `get_user_by_email` and `get_user_by_id`.
    - Implement `upsert_oauth_user(...)` for both PostgreSQL (handling `UniqueViolation` by re-reading winner row, using `ON CONFLICT (provider, provider_user_id) DO UPDATE`) and in-memory fallback.
  - In `backend/tests/conftest.py`: clear `authdb.auth_db_manager._in_memory_oauth_accounts.clear()` in `_reset_memory_state()`.

- [ ] **Step 4: Run pytest to verify Task 2 passes**
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py -v`
  - Expected: PASS.

---

### Task 3: Backend Endpoints, Cross-Token Hardening, & Middleware Cold-Start Bypass (`endpoints/auth.py`, `api/deps.py`, `main.py`)

**Files:**
- Modify: `backend/app/api/endpoints/auth.py`
- Modify: `backend/app/api/deps.py`
- Modify: `backend/app/main.py`
- Test: `backend/tests/test_oauth_auth.py`

**Interfaces:**
- Consumes: Task 1 helpers (`backend/app/core/oauth.py`) and Task 2 (`auth_db_manager.upsert_oauth_user`, `UserResponse.avatar_url`).
- Produces:
  - `GET /api/auth/oauth/providers` -> `{"google": bool, "github": bool}`
  - `GET /api/auth/oauth/{provider}/login?next=<tab>` -> `302` to provider with `httpOnly` `oauth_state` cookie (`path="/api/auth/oauth"`, `max_age=600`, `samesite="lax"`, `secure=is_https`)
  - `GET /api/auth/oauth/{provider}/callback` -> `302` to `<base_url>/?oauth=success&page=<next_page>` with `httpOnly` `access_token` cookie (and cleared `oauth_state` cookie), OR `302` to `<base_url>/?oauth=error&reason=<safe_code>&page=login` (with cleared `oauth_state` cookie).
  - Updated `_build_user_response` and `validate_token_and_get_user` to include `avatar_url` and reject non-access `token_type` values (`reset_password`, `oauth_state`).

- [ ] **Step 1: Write failing endpoint & security tests in `backend/tests/test_oauth_auth.py`**
  - `test_oauth_providers_endpoint`
  - `test_oauth_login_unknown_provider_404_and_unconfigured_503`
  - `test_oauth_login_redirects_and_sets_httponly_state_cookie` (both Google w/ PKCE and GitHub)
  - `test_google_callback_success_sets_cookie_and_clean_redirect` (asserts NO token/code in `Location`, `access_token` cookie has `httponly`, cookie-only `POST /api/auth/refresh` returns JWT + user w/ `avatar_url`)
  - `test_github_callback_success_parallel_calls_and_auto_links_password_user` (asserts existing password user ID reused, password login still works, `avatar_url` populated)
  - `test_github_callback_rejects_unverified_primary_email` (verifies `reason=email_not_verified`, `oauth_state` cookie cleared, no user created)
  - `test_google_callback_rejects_unverified_email`
  - `test_oauth_callback_rejects_missing_tampered_mismatched_and_cross_provider_state`
  - `test_oauth_callback_handles_access_denied_and_upstream_errors` (timeouts / 500 from provider -> `reason=provider_error`, no 500!)
  - `test_oauth_callback_rejects_deactivated_user` (`reason=account_disabled`)
  - `test_oauth_only_user_password_login_returns_uniform_401`
  - `test_oauth_only_user_can_set_password_via_forgot_reset_flow`
  - `test_oauth_state_token_rejected_as_bearer` (both `oauth_state` and `reset_password` tokens rejected with `401` on `/api/auth/me`)
  - `test_oauth_providers_and_login_skip_db_init` (ensures `ensure_db_initialized` does not invoke `auth_db_manager.initialize()` for `/api/auth/oauth/providers` or `/api/auth/oauth/google/login`, and `follow_redirects=False`).

- [ ] **Step 2: Run pytest to verify failure**
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py -v`
  - Expected: FAIL (`404` on `/api/auth/oauth/providers`, etc.).

- [ ] **Step 3: Implement endpoints in `auth.py`, `token_type` check + `avatar_url` in `deps.py`, and middleware bypass in `main.py`**
  - In `backend/app/api/deps.py`:
    - In `validate_token_and_get_user`: check `token_type = payload.get("token_type"); if token_type not in (None, "access"): raise credentials_exception`.
    - Pass `avatar_url=user_dict.get("avatar_url")` to `UserResponse(...)`.
  - In `backend/app/main.py`:
    - In `ensure_db_initialized`: fast-path skip DB init when `path.endswith("/auth/oauth/providers")` or `("/auth/oauth/" in path and path.endswith("/login"))`.
  - In `backend/app/api/endpoints/auth.py`:
    - Update `_build_user_response` to include `avatar_url=user_dict.get("avatar_url")`.
    - Reuse `_is_https_request(request)` helper between `_set_auth_cookie` and `_set_oauth_state_cookie`.
    - Handle `user_dict.get("hashed_password") or ""` in `login_endpoint` cleanly (uniform 401 for OAuth-only users).
    - Implement `GET /auth/oauth/providers`, `GET /auth/oauth/{provider}/login`, and `GET /auth/oauth/{provider}/callback`.
    - Always clear `oauth_state` cookie (`path="/api/auth/oauth"`) on callback responses (success and every error redirect).
    - Rate-limit `/auth/oauth/{provider}/callback` (`max_attempts=20, window_seconds=300.0`).
    - Validate `oauth_state` cookie + `query.state` using `verify_oauth_state_token`. Note: also check `host` safely via `resolve_oauth_base_url(request)` inside both `/login` and `/callback`.
    - Catch `OAuthError`, `PermissionError` (`account_disabled`), `RuntimeError` (`provider_error` logged server-side), and unexpected `Exception` (`provider_error` logged server-side) in callback so users always get a clean redirect with a safe error code and no 500 traceback.

- [ ] **Step 4: Run pytest on `test_oauth_auth.py` and existing auth/security tests**
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py backend/tests/test_sprint1_security.py backend/tests/test_session_stability.py backend/tests/test_static_hardening.py -v`
  - Expected: ALL PASS.

---

### Task 4: Frontend Social Auth Buttons, Callback Bootstrap, & Safe Avatar Rendering (`frontend/`)

**Files:**
- Modify: `frontend/js/api.js`
- Modify: `frontend/index.html`
- Modify: `frontend/js/app.js`
- Modify: `frontend/css/style.css`

**Interfaces:**
- Consumes:
  - `GET /api/auth/oauth/providers`
  - `GET /api/auth/oauth/{provider}/login?next=<tab>`
  - `POST /api/auth/refresh` (with `credentials: "include"`)
  - `UserResponse.avatar_url`
- Produces in `frontend/js/api.js`:
  - `apiGetOAuthProviders()` (public, returns `{ google: boolean, github: boolean }` with safe `{ google: false, github: false }` fallback)
  - `apiBootstrapOAuthSession()` (calls `POST ${base}/auth/refresh` with `credentials: "include"` without tripping `fetchAPI`'s missing-`localStorage`-token check; stores `access_token` + `user` + `portfolio_last_activity` on 200; returns data or throws)
  - `getOAuthLoginURL(provider, nextPage)`
- Produces in `frontend/index.html` + `frontend/css/style.css`:
  - Reusable `.st-oauth-section`, `.st-oauth-btn-row`, `.st-oauth-btn`, `.st-oauth-divider` styles matching the app's warm minimal theme.
  - Google and GitHub buttons with inline `<svg>` brand marks in:
    - `#auth-modal` (Sign In form AND Register form — or single block toggled visible for `login`/`signup` and hidden for `forgot`)
    - `#tab-login` (`#auth-login-container` AND `#auth-signup-container`)
- Produces in `frontend/js/app.js`:
  - Fetches `/auth/oauth/providers` asynchronously on `DOMContentLoaded` (non-blocking — never delays initial page render!). Updates `.st-oauth-btn` `data-configured` / `.is-unconfigured` state and tooltip.
  - Click handler on `.st-oauth-btn`: if unconfigured, shows informative toast (`"${label} login is not configured on this server yet."`); otherwise navigates to `getOAuthLoginURL(provider, nextPage)`.
  - Startup OAuth redirect handler: if URL contains `?oauth=success` or `?oauth=error`, strips `oauth` and `reason` via `window.history.replaceState` immediately. On `success`, runs `await apiBootstrapOAuthSession()` (BEFORE `pageParam` navigation checks `isLoggedIn`!), updates `token`, `currentUser`, `isLoggedIn`, `updateAuthUI()`, shows welcome toast, and navigates to `pageParam` (or stays on home). On `error`, maps `reason` via fixed dictionary (no raw query text echoed!), opens `#auth-modal`, and shows error toast.
  - `renderAvatarInner(avatarUrl, initials)` helper that renders `<img src="..." alt="" referrerpolicy="no-referrer" class="st-user-avatar-img">` only if `avatarUrl` starts with `https://` (escaped via `escapeHtml`), falling back to initials (and swapping to initials on `error` if remote avatar fails to load).

- [ ] **Step 1: Update `frontend/js/api.js`**
  - Add `/auth/oauth/providers` to `isPublicEndpoint` in `fetchAPI`.
  - Add `getOAuthLoginURL`, `apiGetOAuthProviders`, and `apiBootstrapOAuthSession`.

- [ ] **Step 2: Add OAuth UI styles to `frontend/css/style.css` and buttons with inline SVG icons to `frontend/index.html`**
  - Ensure buttons have accessible `type="button"`, `data-oauth-provider="google"` / `"github"`, and crisp inline `<svg>` marks (no external image/CDN requests).
  - Add `.st-user-avatar-img` style (`width: 100%; height: 100%; object-fit: cover; border-radius: inherit; display: block;`) and `.st-oauth-btn.is-unconfigured`.

- [ ] **Step 3: Wire OAuth startup bootstrap, button handlers, provider discovery, and safe avatar rendering in `frontend/js/app.js`**
  - Use `async` callback or cleanly sequenced `finalizeInitialPageNavigation()` helper so `?oauth=success&page=harry` waits for `apiBootstrapOAuthSession()` before calling `navigateToTab`, avoiding any premature login-modal flash.
  - Ensure normal non-OAuth page loads stay completely synchronous and instant (zero extra blocking before UI renders!).

- [ ] **Step 4: Run JS syntax check, static checks, full pytest suite, and ruff**
  - Run: `node --check frontend/js/api.js && node --check frontend/js/app.js`
  - Run: `.venv/bin/ruff check backend/`
  - Run: `.venv/bin/pytest backend/tests/test_oauth_auth.py backend/tests/test_sprint1_security.py backend/tests/test_session_stability.py backend/tests/test_static_hardening.py -v`
  - Run quick Python check against `frontend/index.html` verifying inline SVGs, button wiring, no unpinned CDN scripts, and `oauth_auth` tests pass.
  - Run `git status` and `git diff --stat` to verify clean minimal changes.
