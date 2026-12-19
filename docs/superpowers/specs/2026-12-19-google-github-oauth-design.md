# Google & GitHub OAuth Login Design

## Intent & Why
Add "Continue with Google" and "Continue with GitHub" authentication alongside the existing email/password flow in `Streamlit-AI-Portfolio`, so visitors can sign in with one click while reusing the app's existing JWT, `httpOnly` cookie, PostgreSQL, and RBAC session system.

## Goals
- Support Google and GitHub OAuth 2.0 Authorization Code login via the FastAPI backend.
- Auto-link OAuth logins to existing accounts (and across Google/GitHub) when the provider confirms the email is verified.
- Keep zero new Python dependencies (use existing `httpx`, `pyjwt`, and `psycopg`).
- Expose graceful unconfigured behavior (`503` / disabled toast) when OAuth client IDs/secrets are absent.
- Keep the SPA compatible with both `httpOnly` cookies and `localStorage` bearer tokens used by `api.js`, SSE, and WebSockets.
- Verify all flows hermetically with mocked-provider pytest tests plus static/JS checks.

## Non-Goals
- Replacing the existing email/password auth system or migrating to Neon Auth.
- Linking/unlinking UI in a separate settings page (future work).
- Adding OAuth providers beyond Google and GitHub.
- Storing provider OAuth access/refresh tokens long-term (only used during callback to fetch profile and verified email).

## Anti-Goals
- Never leak JWTs, OAuth codes, or provider tokens into redirect URLs, browser history, or logs.
- Never link an account on an unverified email.
- Never break CSP or SRI rules in `vercel.json` or `backend/tests/test_static_hardening.py`.
- Never allow open redirects through `next` or spoofed host headers.

## Constraints
- Backend: FastAPI (`backend/app/api/endpoints/auth.py`), PostgreSQL via `psycopg_pool` with in-memory fallback for tests (`backend/app/core/auth_database.py`), HS256 JWTs (`backend/app/core/security.py`).
- Deployment: Vercel serverless (`api/index.py` + `vercel.json` `/api/*` rewrites) and local uvicorn/Docker. No in-memory server session state may be required between `/login` and `/callback`.
- Dependencies: `pyproject.toml` pins manylinux2014-compatible wheels for Vercel; reuse `httpx>=0.27.0` and `pyjwt>=2.8.0`.
- Frontend: Vanilla HTML/CSS/JS SPA (`frontend/index.html`, `frontend/js/api.js`, `frontend/js/app.js`, `frontend/css/style.css`). Strict CSP in `vercel.json` permits inline SVG and `https:` images, not third-party GSI scripts.
- Environment: `.env` and `.env.example` currently have no Google/GitHub OAuth credentials.

## Approaches Considered
1. **Direct server-side OAuth 2.0 Authorization Code flow in FastAPI (Picked)**
   - Zero new dependencies, works identically on Vercel serverless and local dev, fits existing `httpOnly` cookie + strict CSP + PostgreSQL/in-memory fallback.
   - Tradeoff: OAuth secrets live on the backend; cross-domain frontends would need a separate token exchange endpoint (same-origin Vercel/uvicorn and same-site `localhost:3000 -> localhost:8050` work out of the box).
2. **Client-side SDKs (Google Identity Services + GitHub relay)** — Rejected: breaks strict CSP and SRI checks in `test_static_hardening.py`, and GitHub still requires a backend secret exchange.
3. **Neon Auth** — Rejected: duplicates or replaces the existing custom `users`/`token_blacklist`/JWT system and breaks hermetic in-memory tests.

## Design Details

### 1. Configuration (`backend/app/config.py`, `.env.example`)
Add optional settings:
- `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`
- `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`
- `OAUTH_REDIRECT_BASE_URL` (optional explicit public base URL, e.g. `https://sushovan-ai-portfolio.vercel.app` or `http://localhost:8000`)

Callback URLs to register with providers:
- Google: `<BASE_URL>/api/auth/oauth/google/callback`
- GitHub: `<BASE_URL>/api/auth/oauth/github/callback`

When `OAUTH_REDIRECT_BASE_URL` is unset, derive from the incoming request scheme/host (`x-forwarded-proto` when present) only if the origin matches `settings.CORS_ORIGINS`, `settings.CORS_ORIGIN_REGEX`, or `localhost`/`127.0.0.1`; otherwise reject with `400` to prevent host-header injection.

### 2. Database Schema (`backend/app/core/auth_database.py`)
Idempotent schema migration inside `_create_tables()`:
- `ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL;`
- `ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT;`
- New table:
  ```sql
  CREATE TABLE IF NOT EXISTS oauth_accounts (
      id SERIAL PRIMARY KEY,
      user_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      provider VARCHAR(32) NOT NULL,
      provider_user_id VARCHAR(255) NOT NULL,
      provider_email VARCHAR(255),
      avatar_url TEXT,
      created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
      UNIQUE(provider, provider_user_id)
  );
  CREATE INDEX IF NOT EXISTS idx_oauth_accounts_user_id ON oauth_accounts(user_id);
  ```
- Matching in-memory store (`_in_memory_oauth_accounts`) keyed by `(provider, provider_user_id)` and cleared by `backend/tests/conftest.py`.
- `UserResponse` gains optional `avatar_url: Optional[str] = None` (backwards-compatible).

### 3. Account Resolution & Auto-Linking (`upsert_oauth_user`)
1. Look up `(provider, provider_user_id)` in `oauth_accounts`. If found, load the linked user, reject if inactive, refresh `provider_email`/`avatar_url` if changed, and return it.
2. Otherwise, look up `users` by `LOWER(email)` using the provider's **verified** email.
   - If a user exists, reject if inactive, insert the `(provider, provider_user_id)` link, backfill `avatar_url` if empty, and return that existing user.
   - If none exists, create a new user with `hashed_password=NULL`, `role="user"`, `is_active=True`, `is_superuser=False`, insert the `oauth_accounts` link, and return it.
3. Password login for OAuth-only users continues to return the uniform `401 Incorrect email or password.` (no user enumeration). `forgot-password`/`reset-password` still works if an OAuth-only user later wants to add a password.

### 4. Backend Endpoints (`backend/app/api/endpoints/auth.py`)
- `GET /api/auth/oauth/providers`: returns `{"google": bool, "github": bool}` (public).
- `GET /api/auth/oauth/{provider}/login?next=<tab>`:
  - Validates `provider` (`google` | `github`; `404` otherwise) and returns `503` if unconfigured.
  - Validates `next` against an allowlist of SPA tabs (`home`, `stock`, `harry`, `tour`, `voice`, `yolo`, `classifier`, `cluster`, `social`, `login`), defaulting to `home`.
  - Creates a signed JWT `oauth_state` cookie (`httponly=True`, `samesite="lax"`, `secure=is_https`, `max_age=600`, `path="/api/auth/oauth"`) containing `token_type="oauth_state"`, `provider`, random `state`, `next_page`, and (for Google) PKCE `code_verifier`.
  - Redirects (`302`) to the provider authorize URL (`openid email profile` + PKCE `S256` for Google; `read:user user:email` for GitHub).
- `GET /api/auth/oauth/{provider}/callback`:
  - Always clears the `oauth_state` cookie on exit.
  - Rate-limited with the existing `rate_limit()` helper.
  - Validates provider error param, `oauth_state` cookie signature/type/provider, and constant-time `state` match.
  - Exchanges `code` via `httpx.AsyncClient` with timeout.
  - Google: fetches `https://openidconnect.googleapis.com/v1/userinfo`, requires `sub`, `email`, and `email_verified is True`.
  - GitHub: fetches `https://api.github.com/user` and `https://api.github.com/user/emails`, requires a `primary is True and verified is True` email and uses immutable `str(user["id"])`.
  - Calls `upsert_oauth_user(...)`, mints the standard HS256 JWT, sets the `httpOnly` `access_token` cookie, and redirects (`302`) to `/?oauth=success&page=<next_page>`.
  - On any failure, redirects (`302`) to `/?oauth=error&reason=<safe_code>&page=login` (no raw upstream text in query params). Safe codes: `access_denied`, `invalid_state`, `email_not_verified`, `not_configured`, `account_disabled`, `provider_error`.

### 5. Frontend UI & Session Bootstrap (`frontend/`)
- Add "Continue with Google" and "Continue with GitHub" buttons with inline SVG icons and an "or continue with email" divider in `#auth-modal` (Sign In and Register views) and `#tab-login` (Sign In and Register views).
- On load, fetch `/api/auth/oauth/providers` (added to `isPublicEndpoint` in `api.js`). Unconfigured buttons stay styled muted and show an informational toast on click rather than navigating to a `503` page.
- On click for an enabled provider, navigate to `${getAPIBase()}/auth/oauth/${provider}/login?next=${encodeURIComponent(nextPage)}`, using `redirectAfterLogin` (when triggered from a protected tab) or the current tab.
- On load, check `?oauth=success` / `?oauth=error`, immediately strip `oauth` and `reason` from the URL via `history.replaceState`:
  - `success`: call a cookie-only bootstrap helper (`POST /api/auth/refresh` with `credentials: "include"`, without tripping `fetchAPI`'s missing-`localStorage`-token guard), store the returned JWT and user, update UI, show welcome toast, and navigate to the `page` param if valid.
  - `error`: map `reason` against a fixed client-side message dictionary, open `#auth-modal`, and show an error toast.
- Render `currentUser.avatar_url` (validated to start with `https://`) in header/sidebar/profile with initials fallback.

### 6. Testing Strategy
- New `backend/tests/test_oauth_auth.py` with mocked `httpx` responses covering: provider status flags, `503` when unconfigured, authorize redirect params (PKCE S256 for Google, `state`, scopes, `httpOnly` cookie), `next` open-redirect guard, invalid/missing/mismatched/cross-provider `state`, `access_denied`, unverified email rejection for both providers, new OAuth user creation (nullable password), repeat login idempotency, auto-link to existing password account and cross-provider linking (Google + GitHub -> same user ID), deactivated user rejection, uniform `401` on password login for OAuth-only user, and cookie-only `POST /api/auth/refresh` bootstrap.
- Re-run existing pytest suites (`test_sprint1_security.py`, `test_session_stability.py`, `test_static_hardening.py`), `ruff check`, and `node --check` on modified JS files.

## Left to the Builder
- Exact CSS styling details matching the existing portfolio theme (`frontend/css/style.css`).
- Helper module layout (keeping OAuth logic in a small helper module `backend/app/core/oauth.py` vs. directly inside `auth.py`).
- Exact `ruff` formatting and minor toast copy.
