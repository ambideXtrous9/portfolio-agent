"""Authentication Database Management Module (PostgreSQL auth_db with In-Memory Fallback)."""

import hashlib
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Try importing PostgreSQL async connection pool
try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool
    PSYCOPG_AVAILABLE = True
except ImportError as err:
    logger.warning(f"psycopg not available for auth database: {err}")
    PSYCOPG_AVAILABLE = False
    psycopg = None
    dict_row = None
    AsyncConnectionPool = None

from backend.app.config import settings


class AuthDatabaseManager:
    """Manages PostgreSQL connection pool and user/auth tables with in-memory fallback."""

    def __init__(self):
        self.pool: Optional[Any] = None
        self._in_memory_users: Dict[str, Dict[str, Any]] = {}
        self._in_memory_oauth_accounts: Dict[tuple, Dict[str, Any]] = {}
        self._in_memory_blacklist: set = set()
        self._in_memory_reset_tokens: Dict[str, Dict[str, Any]] = {}
        self._is_in_memory: bool = True
        self._initialized: bool = False
        self._tables_created: bool = False
        self._last_connect_attempt: float = 0.0
        self._connect_cooldown: float = 30.0
        self.last_error: Optional[str] = None
        self.psycopg_available: bool = PSYCOPG_AVAILABLE

    async def initialize(self, force_retry: bool = False) -> None:
        """Initializes PostgreSQL connection pool and creates auth tables."""
        if self._initialized and not force_retry and not self._is_in_memory:
            return

        import time
        now = time.time()
        if not force_retry and (now - self._last_connect_attempt < self._connect_cooldown):
            # Enforce cooldown on retries if connection recently failed to avoid freezing requests
            return
        self._last_connect_attempt = now

        auth_uri = settings.effective_auth_db_uri

        if not auth_uri:
            self.last_error = "No PostgreSQL environment variable configured in environment."
            logger.info("No PostgreSQL AUTH_DATABASE_URL configured. Using resilient in-memory authentication.")
            self._is_in_memory = True
            self._initialized = True
            return

        if not PSYCOPG_AVAILABLE:
            self.last_error = "psycopg driver is not available or failed to import."
            logger.warning("psycopg not available for auth database. Using resilient in-memory authentication.")
            self._is_in_memory = True
            self._initialized = True
            return

        logger.info(f"Connecting to Auth PostgreSQL Database at: {auth_uri.split('@')[-1] if '@' in auth_uri else 'local'}")
        connection_kwargs = {
            "autocommit": True,
            "row_factory": dict_row,
            "prepare_threshold": None,
        }

        try:
            if self.pool:
                try:
                    await self.pool.close()
                except Exception:
                    pass
                self.pool = None

            self.pool = AsyncConnectionPool(
                conninfo=auth_uri,
                min_size=settings.DB_POOL_MIN_SIZE,
                max_size=settings.DB_POOL_MAX_SIZE,
                timeout=settings.DB_POOL_TIMEOUT,
                max_lifetime=300.0,
                max_idle=60.0,
                check=AsyncConnectionPool.check_connection,
                kwargs=connection_kwargs,
                open=False,
            )
            await self.pool.open(wait=True, timeout=settings.DB_POOL_TIMEOUT)

            # Create Schema Tables in a single batch
            await self._create_tables()

            self._is_in_memory = False
            self.last_error = None
            self._initialized = True
            logger.info("Auth Database (users, token_blacklist, password_reset_tokens) initialized successfully in PostgreSQL.")

        except Exception as e:
            self.last_error = f"{type(e).__name__}: {str(e)}"
            logger.warning(
                f"Failed to connect to PostgreSQL auth database: {self.last_error}. "
                "Enabling In-Memory Auth Fallback mode."
            )
            if self.pool:
                try:
                    await self.pool.close()
                except Exception:
                    pass
                self.pool = None
            self._is_in_memory = True
            # Keep _initialized False when DB is configured so future requests can retry connecting after cooldown
            self._initialized = False

    async def _create_tables(self) -> None:
        """Creates auth tables: users, token_blacklist, password_reset_tokens in a single round-trip."""
        if not self.pool or self._tables_created:
            return

        async with self.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("""
                    CREATE EXTENSION IF NOT EXISTS pgcrypto;

                    CREATE TABLE IF NOT EXISTS users (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        email VARCHAR(255) UNIQUE NOT NULL,
                        full_name VARCHAR(150),
                        hashed_password VARCHAR(255),
                        avatar_url TEXT,
                        is_active BOOLEAN DEFAULT TRUE,
                        is_superuser BOOLEAN DEFAULT FALSE,
                        role VARCHAR(50) DEFAULT 'user',
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_schema = current_schema()
                              AND table_name = 'users'
                              AND column_name = 'hashed_password'
                              AND is_nullable = 'NO'
                        ) THEN
                            ALTER TABLE users ALTER COLUMN hashed_password DROP NOT NULL;
                        END IF;

                        IF NOT EXISTS (
                            SELECT 1 FROM information_schema.columns
                            WHERE table_schema = current_schema()
                              AND table_name = 'users'
                              AND column_name = 'avatar_url'
                        ) THEN
                            ALTER TABLE users ADD COLUMN IF NOT EXISTS avatar_url TEXT;
                        END IF;
                    END $$;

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

                    CREATE TABLE IF NOT EXISTS token_blacklist (
                        id SERIAL PRIMARY KEY,
                        token_jti VARCHAR(255) UNIQUE NOT NULL,
                        user_id UUID REFERENCES users(id) ON DELETE CASCADE,
                        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        revoked_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_token_blacklist_jti ON token_blacklist(token_jti);

                    CREATE TABLE IF NOT EXISTS password_reset_tokens (
                        id SERIAL PRIMARY KEY,
                        user_id UUID REFERENCES users(id) ON DELETE CASCADE,
                        token_hash VARCHAR(255) UNIQUE NOT NULL,
                        expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
                        is_used BOOLEAN DEFAULT FALSE,
                        created_at TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP
                    );
                    CREATE INDEX IF NOT EXISTS idx_reset_token_hash ON password_reset_tokens(token_hash);
                """)
                self._tables_created = True

    async def close(self) -> None:
        """Closes the connection pool on application shutdown."""
        if self.pool:
            logger.info("Closing Auth Database connection pool...")
            await self.pool.close()
            self.pool = None

    async def _ensure_connected(self) -> None:
        """Attempts connection if a PostgreSQL URI is configured and pool is inactive."""
        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            try:
                await self.initialize(force_retry=True)
            except Exception as e:
                logger.warning(f"On-demand auth database reconnection failed: {e}")

    # --------------------------------------------------------------------------
    # User Operations
    # --------------------------------------------------------------------------
    async def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        """Finds user by email address."""
        normalized = email.strip().lower()

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                "SELECT id, email, full_name, hashed_password, avatar_url, is_active, is_superuser, role, created_at, updated_at "
                                "FROM users WHERE LOWER(email) = %s",
                                (normalized,),
                            )
                            row = await cur.fetchone()
                            if row:
                                row_dict = dict(row)
                                row_dict["id"] = str(row_dict["id"])
                                return row_dict
                            return None
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error querying user by email in PostgreSQL (attempt {attempt + 1}): {e}.")
                    if attempt == 0:
                        continue
                    if not settings.effective_auth_db_uri:
                        return self._in_memory_users.get(normalized)
                    return None

        return self._in_memory_users.get(normalized)

    async def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        """Finds user by UUID identifier."""
        str_id = str(user_id)

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                "SELECT id, email, full_name, hashed_password, avatar_url, is_active, is_superuser, role, created_at, updated_at "
                                "FROM users WHERE id::text = %s",
                                (str_id,),
                            )
                            row = await cur.fetchone()
                            if row:
                                row_dict = dict(row)
                                row_dict["id"] = str(row_dict["id"])
                                return row_dict
                            return None
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error querying user by id in PostgreSQL (attempt {attempt + 1}): {e}.")
                    if attempt == 0:
                        continue
                    if not settings.effective_auth_db_uri:
                        for u in self._in_memory_users.values():
                            if str(u.get("id")) == str_id:
                                return u
                    return None

        for u in self._in_memory_users.values():
            if str(u.get("id")) == str_id:
                return u
        return None

    async def create_user(
        self,
        email: str,
        full_name: str,
        hashed_password: str,
        role: str = "user",
        is_superuser: bool = False,
    ) -> Dict[str, Any]:
        """Creates a new user record in auth database. Persists directly to PostgreSQL when configured."""
        email_normalized = email.strip().lower()
        user_id = str(uuid.uuid4())
        now = datetime.now(timezone.utc)

        user_record = {
            "id": user_id,
            "email": email_normalized,
            "full_name": full_name,
            "hashed_password": hashed_password,
            "is_active": True,
            "is_superuser": is_superuser,
            "role": role,
            "created_at": now,
            "updated_at": now,
        }

        # When a database URI is configured, we MUST persist to PostgreSQL (never silently fake in-memory)
        if settings.effective_auth_db_uri:
            if self._is_in_memory or not self.pool:
                await self._ensure_connected()

            if not self._is_in_memory and self.pool:
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                """
                                INSERT INTO users (id, email, full_name, hashed_password, is_active, is_superuser, role, created_at, updated_at)
                                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                                RETURNING id, email, full_name, is_active, is_superuser, role, created_at, updated_at
                                """,
                                (user_id, email_normalized, full_name, hashed_password, True, is_superuser, role, now, now),
                            )
                            row = await cur.fetchone()
                            if row:
                                row_dict = dict(row)
                                row_dict["id"] = str(row_dict["id"])
                                return row_dict
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.error(f"Failed to persist user in PostgreSQL: {self.last_error}")
                    raise RuntimeError(f"Database error: Failed to save user credentials to PostgreSQL ({self.last_error})") from e
            else:
                err_detail = self.last_error or "Unable to establish connection to PostgreSQL"
                logger.error(f"PostgreSQL configured but connection pool unavailable: {err_detail}")
                raise RuntimeError(f"Database error: PostgreSQL database is configured but unavailable: {err_detail}")

        # In-memory storage for local offline development only
        self._in_memory_users[email_normalized] = user_record
        return user_record

    async def upsert_oauth_user(
        self,
        provider: str,
        provider_user_id: str,
        email: str,
        full_name: str,
        avatar_url: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resolves, auto-links (on verified email), or creates a user for an OAuth login."""
        provider_norm = provider.strip().lower()
        provider_uid = str(provider_user_id).strip()
        email_normalized = email.strip().lower()
        clean_name = (full_name or email_normalized.split("@", 1)[0]).strip()[:150] or "Explorer"
        now = datetime.now(timezone.utc)
        link_key = (provider_norm, provider_uid)

        if settings.effective_auth_db_uri:
            if self._is_in_memory or not self.pool:
                await self._ensure_connected()

            if self._is_in_memory or not self.pool:
                err_detail = self.last_error or "Unable to establish connection to PostgreSQL"
                logger.error(f"PostgreSQL configured but connection pool unavailable: {err_detail}")
                raise RuntimeError(f"Database error: PostgreSQL database is configured but unavailable: {err_detail}")

            unique_violation = getattr(getattr(psycopg, "errors", None), "UniqueViolation", ())
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.transaction():
                            async with conn.cursor() as cur:
                                # 1. Existing provider link takes priority (survives email changes)
                                await cur.execute(
                                    """
                                    SELECT u.id, u.email, u.full_name, u.hashed_password, u.avatar_url,
                                           u.is_active, u.is_superuser, u.role, u.created_at, u.updated_at,
                                           oa.provider_email AS oa_provider_email, oa.avatar_url AS oa_avatar_url
                                    FROM oauth_accounts oa
                                    JOIN users u ON u.id = oa.user_id
                                    WHERE oa.provider = %s AND oa.provider_user_id = %s
                                    """,
                                    (provider_norm, provider_uid),
                                )
                                linked = await cur.fetchone()
                                if linked:
                                    user_dict = dict(linked)
                                    oa_email = user_dict.pop("oa_provider_email", None)
                                    oa_avatar = user_dict.pop("oa_avatar_url", None)
                                    user_dict["id"] = str(user_dict["id"])
                                    if not user_dict.get("is_active", True):
                                        raise PermissionError("User account is deactivated.")
                                    if oa_email != email_normalized or (avatar_url and oa_avatar != avatar_url):
                                        await cur.execute(
                                            "UPDATE oauth_accounts "
                                            "SET provider_email = %s, avatar_url = COALESCE(%s, avatar_url) "
                                            "WHERE provider = %s AND provider_user_id = %s",
                                            (email_normalized, avatar_url, provider_norm, provider_uid),
                                        )
                                    if not user_dict.get("avatar_url") and avatar_url:
                                        await cur.execute(
                                            "UPDATE users SET avatar_url = %s, updated_at = %s WHERE id = %s",
                                            (avatar_url, now, user_dict["id"]),
                                        )
                                        user_dict["avatar_url"] = avatar_url
                                    return user_dict

                                # 2. Auto-link to existing user with the same verified email
                                await cur.execute(
                                    "SELECT id, email, full_name, hashed_password, avatar_url, "
                                    "is_active, is_superuser, role, created_at, updated_at "
                                    "FROM users WHERE LOWER(email) = %s",
                                    (email_normalized,),
                                )
                                existing = await cur.fetchone()
                                if existing:
                                    user_dict = dict(existing)
                                    user_dict["id"] = str(user_dict["id"])
                                    if not user_dict.get("is_active", True):
                                        raise PermissionError("User account is deactivated.")
                                    await cur.execute(
                                        """
                                        INSERT INTO oauth_accounts (user_id, provider, provider_user_id, provider_email, avatar_url)
                                        VALUES (%s, %s, %s, %s, %s)
                                        ON CONFLICT (provider, provider_user_id) DO NOTHING
                                        """,
                                        (user_dict["id"], provider_norm, provider_uid, email_normalized, avatar_url),
                                    )
                                    # If another request concurrently linked this provider_user_id, resolve canonical owner
                                    if getattr(cur, "rowcount", 1) == 0:
                                        await cur.execute(
                                            """
                                            SELECT u.id, u.email, u.full_name, u.hashed_password, u.avatar_url,
                                                   u.is_active, u.is_superuser, u.role, u.created_at, u.updated_at
                                            FROM oauth_accounts oa
                                            JOIN users u ON u.id = oa.user_id
                                            WHERE oa.provider = %s AND oa.provider_user_id = %s
                                            """,
                                            (provider_norm, provider_uid),
                                        )
                                        canonical = await cur.fetchone()
                                        if canonical:
                                            canon_dict = dict(canonical)
                                            canon_dict["id"] = str(canon_dict["id"])
                                            if not canon_dict.get("is_active", True):
                                                raise PermissionError("User account is deactivated.")
                                            return canon_dict
                                    if not user_dict.get("avatar_url") and avatar_url:
                                        await cur.execute(
                                            "UPDATE users SET avatar_url = %s, updated_at = %s WHERE id = %s",
                                            (avatar_url, now, user_dict["id"]),
                                        )
                                        user_dict["avatar_url"] = avatar_url
                                    return user_dict

                                # 3. Create new passwordless OAuth user and link identity atomically
                                new_user_id = str(uuid.uuid4())
                                await cur.execute(
                                    """
                                    INSERT INTO users (id, email, full_name, hashed_password, avatar_url, is_active, is_superuser, role, created_at, updated_at)
                                    VALUES (%s, %s, %s, NULL, %s, TRUE, FALSE, 'user', %s, %s)
                                    RETURNING id, email, full_name, hashed_password, avatar_url, is_active, is_superuser, role, created_at, updated_at
                                    """,
                                    (new_user_id, email_normalized, clean_name, avatar_url, now, now),
                                )
                                created_row = await cur.fetchone()
                                user_dict = dict(created_row)
                                user_dict["id"] = str(user_dict["id"])
                                await cur.execute(
                                    """
                                    INSERT INTO oauth_accounts (user_id, provider, provider_user_id, provider_email, avatar_url)
                                    VALUES (%s, %s, %s, %s, %s)
                                    ON CONFLICT (provider, provider_user_id) DO NOTHING
                                    """,
                                    (user_dict["id"], provider_norm, provider_uid, email_normalized, avatar_url),
                                )
                                if getattr(cur, "rowcount", 1) == 0:
                                    # Another worker linked (provider, provider_user_id) first: drop orphan and return canonical
                                    await cur.execute("DELETE FROM users WHERE id = %s", (user_dict["id"],))
                                    await cur.execute(
                                        """
                                        SELECT u.id, u.email, u.full_name, u.hashed_password, u.avatar_url,
                                               u.is_active, u.is_superuser, u.role, u.created_at, u.updated_at
                                        FROM oauth_accounts oa
                                        JOIN users u ON u.id = oa.user_id
                                        WHERE oa.provider = %s AND oa.provider_user_id = %s
                                        """,
                                        (provider_norm, provider_uid),
                                    )
                                    canonical = await cur.fetchone()
                                    if canonical:
                                        canon_dict = dict(canonical)
                                        canon_dict["id"] = str(canon_dict["id"])
                                        if not canon_dict.get("is_active", True):
                                            raise PermissionError("User account is deactivated.")
                                        return canon_dict
                                return user_dict
                except PermissionError:
                    raise
                except Exception as e:
                    if unique_violation and isinstance(e, unique_violation) and attempt == 0:
                        logger.info("Concurrent OAuth signup race resolved by retrying lookup for %s", provider_norm)
                        continue
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.error(f"Failed to upsert OAuth user in PostgreSQL: {self.last_error}")
                    raise RuntimeError(f"Database error: Failed to save OAuth user ({self.last_error})") from e

            raise RuntimeError("Database error: Unable to resolve OAuth user after retry.")

        # In-memory storage for local offline development & unit tests
        link = self._in_memory_oauth_accounts.get(link_key)
        if link:
            for u in self._in_memory_users.values():
                if str(u.get("id")) == str(link["user_id"]):
                    if not u.get("is_active", True):
                        raise PermissionError("User account is deactivated.")
                    link["provider_email"] = email_normalized
                    link["avatar_url"] = avatar_url
                    if not u.get("avatar_url") and avatar_url:
                        u["avatar_url"] = avatar_url
                        u["updated_at"] = now
                    return u

        existing = self._in_memory_users.get(email_normalized)
        if existing:
            if not existing.get("is_active", True):
                raise PermissionError("User account is deactivated.")
            self._in_memory_oauth_accounts[link_key] = {
                "user_id": str(existing["id"]),
                "provider": provider_norm,
                "provider_user_id": provider_uid,
                "provider_email": email_normalized,
                "avatar_url": avatar_url,
                "created_at": now,
            }
            if not existing.get("avatar_url") and avatar_url:
                existing["avatar_url"] = avatar_url
                existing["updated_at"] = now
            return existing

        user_id = str(uuid.uuid4())
        user_record = {
            "id": user_id,
            "email": email_normalized,
            "full_name": clean_name,
            "hashed_password": None,
            "avatar_url": avatar_url,
            "is_active": True,
            "is_superuser": False,
            "role": "user",
            "created_at": now,
            "updated_at": now,
        }
        self._in_memory_users[email_normalized] = user_record
        self._in_memory_oauth_accounts[link_key] = {
            "user_id": user_id,
            "provider": provider_norm,
            "provider_user_id": provider_uid,
            "provider_email": email_normalized,
            "avatar_url": avatar_url,
            "created_at": now,
        }
        return user_record

    async def update_user_password(
        self,
        user_id: str,
        new_hashed_password: str,
        email: Optional[str] = None,
    ) -> bool:
        """Updates user password and timestamp."""
        now = datetime.now(timezone.utc)
        norm_email = email.strip().lower() if email else None

        # Keep in-memory cache synchronized if present
        updated_mem = False
        for u in self._in_memory_users.values():
            if str(u.get("id")) == str(user_id) or (norm_email and u.get("email", "").lower() == norm_email):
                u["hashed_password"] = new_hashed_password
                u["updated_at"] = now
                updated_mem = True

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                "UPDATE users SET hashed_password = %s, updated_at = %s WHERE id::text = %s",
                                (new_hashed_password, now, str(user_id)),
                            )
                            if cur.rowcount > 0:
                                return True
                            if norm_email:
                                await cur.execute(
                                    "UPDATE users SET hashed_password = %s, updated_at = %s WHERE LOWER(email) = %s",
                                    (new_hashed_password, now, norm_email),
                                )
                                if cur.rowcount > 0:
                                    return True
                            return updated_mem
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error updating password in PostgreSQL (attempt {attempt + 1}): {e}")
                    if attempt == 0:
                        continue
                    return updated_mem

        return updated_mem

    # --------------------------------------------------------------------------
    # Token Blacklist Operations (Logout / Revocation)
    # --------------------------------------------------------------------------
    async def blacklist_token(
        self,
        token_jti: str,
        user_id: Optional[str],
        expires_at: datetime,
    ) -> None:
        """Adds token jti to blacklist."""
        self._in_memory_blacklist.add(token_jti)

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                """
                                INSERT INTO token_blacklist (token_jti, user_id, expires_at)
                                VALUES (%s, %s, %s)
                                ON CONFLICT (token_jti) DO NOTHING
                                """,
                                (token_jti, user_id, expires_at),
                            )
                    break
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error blacklisting token in PostgreSQL (attempt {attempt + 1}): {e}")

    async def is_token_blacklisted(self, token_jti: str) -> bool:
        """Checks if token jti is revoked."""
        if token_jti in self._in_memory_blacklist:
            return True

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                "SELECT 1 FROM token_blacklist WHERE token_jti = %s",
                                (token_jti,),
                            )
                            return (await cur.fetchone()) is not None
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error checking token blacklist in PostgreSQL (attempt {attempt + 1}): {e}")

        return False

    # --------------------------------------------------------------------------
    # Password Reset Operations
    # --------------------------------------------------------------------------
    async def store_reset_token(
        self,
        user_id: str,
        token_str: str,
        expires_at: datetime,
    ) -> None:
        """Stores a password reset token hash."""
        token_hash = hashlib.sha256(token_str.encode()).hexdigest()
        self._in_memory_reset_tokens[token_hash] = {
            "user_id": user_id,
            "expires_at": expires_at,
            "is_used": False,
        }

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                """
                                INSERT INTO password_reset_tokens (user_id, token_hash, expires_at, is_used)
                                VALUES (%s, %s, %s, FALSE)
                                ON CONFLICT (token_hash) DO NOTHING
                                """,
                                (user_id, token_hash, expires_at),
                            )
                    break
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error storing reset token in PostgreSQL (attempt {attempt + 1}): {e}")

    async def verify_and_consume_reset_token(self, token_str: str) -> Optional[str]:
        """Validates and marks password reset token as used, returning user_id."""
        token_hash = hashlib.sha256(token_str.encode()).hexdigest()
        now = datetime.now(timezone.utc)

        if settings.effective_auth_db_uri and (self._is_in_memory or not self.pool):
            await self._ensure_connected()

        if not self._is_in_memory and self.pool:
            for attempt in range(2):
                try:
                    async with self.pool.connection() as conn:
                        async with conn.cursor() as cur:
                            await cur.execute(
                                """
                                SELECT user_id, expires_at, is_used
                                FROM password_reset_tokens
                                WHERE token_hash = %s
                                """,
                                (token_hash,),
                            )
                            row = await cur.fetchone()
                            if row:
                                if row["is_used"] or row["expires_at"] <= now:
                                    return None

                                await cur.execute(
                                    "UPDATE password_reset_tokens SET is_used = TRUE WHERE token_hash = %s",
                                    (token_hash,),
                                )
                                rec = self._in_memory_reset_tokens.get(token_hash)
                                if rec:
                                    rec["is_used"] = True
                                return str(row["user_id"])
                            break
                except Exception as e:
                    self.last_error = f"{type(e).__name__}: {str(e)}"
                    logger.warning(f"Error consuming reset token in PostgreSQL (attempt {attempt + 1}): {e}")
                    if attempt == 0:
                        continue

        rec = self._in_memory_reset_tokens.get(token_hash)
        if rec and not rec["is_used"] and rec["expires_at"] > now:
            rec["is_used"] = True
            return rec["user_id"]
        return None

    @property
    def is_in_memory(self) -> bool:
        """Returns True if running in in-memory fallback mode."""
        return self._is_in_memory

    @property
    def configured(self) -> bool:
        """Returns True if PostgreSQL is configured via environment variables."""
        return bool(settings.effective_auth_db_uri)

    @property
    def host_masked(self) -> str:
        """Returns masked host/connection info safe for display."""
        return settings.mask_uri(settings.effective_auth_db_uri)


auth_db_manager = AuthDatabaseManager()

