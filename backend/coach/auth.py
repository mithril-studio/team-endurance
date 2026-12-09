import base64
import hashlib
import hmac
import logging
import os
import secrets
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

from cryptography.exceptions import InvalidKey
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
from starlette.requests import cookie_parser
from starlette.responses import JSONResponse


class LoginRateLimited(Exception):
    def __init__(self, retry_after):
        self.retry_after = retry_after


COOKIE = "__Host-coach_session"
mcp_capability = ContextVar("mcp_capability", default=None)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def matches(actual, expected):
    return bool(expected) and hmac.compare_digest(actual.encode(), expected.encode())


_ARGON2 = {"iterations": 3, "lanes": 4, "memory_cost": 65536}


def hash_password(password):
    """Argon2id hash with a per-user salt, stored as one self-describing string."""
    salt = os.urandom(16)
    key = Argon2id(salt=salt, length=32, **_ARGON2).derive(password.encode())
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return "$".join(
        [
            "argon2id",
            str(_ARGON2["memory_cost"]),
            str(_ARGON2["iterations"]),
            str(_ARGON2["lanes"]),
            b64(salt),
            b64(key),
        ]
    )


def verify_password(password, stored):
    try:
        algorithm, memory, iterations, lanes, salt, key = stored.split("$")
        if algorithm != "argon2id":
            return False
        Argon2id(
            salt=base64.b64decode(salt),
            length=32,
            iterations=int(iterations),
            lanes=int(lanes),
            memory_cost=int(memory),
        ).verify(password.encode(), base64.b64decode(key))
    except (ValueError, InvalidKey):
        return False
    return True


# Verified against when an email is unknown, so a missing account costs the same time.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class Auth:
    def __init__(self, settings, store):
        self.cfg, self.store = settings, store

    async def rate(self, key, limit, seconds):
        row = await self.store.query(
            """INSERT INTO rate_limits(bucket,count,expires_at)
            VALUES (%s,1,now()+%s) ON CONFLICT(bucket) DO UPDATE SET
            count=CASE WHEN rate_limits.expires_at<=now() THEN 1 ELSE rate_limits.count+1 END,
            expires_at=CASE WHEN rate_limits.expires_at<=now() THEN excluded.expires_at ELSE rate_limits.expires_at END
            RETURNING count""",
            (key, timedelta(seconds=seconds)),
            one=True,
        )
        return row["count"] <= limit

    async def session_valid(self, token):
        if not token:
            return False
        return bool(await self.session_user(token))

    async def session_user(self, token):
        if not token:
            return None
        return await self.store.query(
            "SELECT u.id, u.email, u.is_admin FROM sessions s JOIN users u ON u.id=s.user_id "
            "WHERE s.token_hash=%s AND s.expires_at>now()",
            (digest(token),),
            one=True,
        )

    async def bootstrap_admin(self):
        """Create the first admin from ADMIN_EMAIL and APP_PASSWORD when no user exists."""
        log = logging.getLogger("uvicorn.error")
        if await self.store.query("SELECT 1 FROM users LIMIT 1", one=True):
            return
        email = self.cfg.admin_email.strip().lower()
        password = self.cfg.app_password.get_secret_value()
        if not email or not password:
            log.warning(
                "No users exist and ADMIN_EMAIL or APP_PASSWORD is not set: nobody can log in. "
                "Set ADMIN_EMAIL (and APP_PASSWORD) and restart to create the admin account."
            )
            return
        await self.store.execute(
            "INSERT INTO users(email,password_hash,is_admin) VALUES (%s,%s,true) "
            "ON CONFLICT DO NOTHING",
            (email, hash_password(password)),
        )
        log.info("Created the admin account from ADMIN_EMAIL")

    async def _attempt(self, verify, previous, rate_key):
        """Run one credential check under the per-client failure budget.

        verify(conn) returns a user id, or None for a failed attempt.
        """
        async with self.store.pool.connection() as conn, conn.transaction():
            # Serialize attempts on one connection. Successful attempts must
            # not consume the failure budget, even behind a shared reverse proxy.
            await conn.execute(
                "INSERT INTO rate_limits(bucket,count,expires_at) VALUES (%s,0,now()+interval '15 minutes') ON CONFLICT DO NOTHING",
                (rate_key,),
            )
            row = await (
                await conn.execute(
                    "SELECT count,expires_at,expires_at>now() AS active, "
                    "GREATEST(1,ceil(extract(epoch FROM expires_at-now())))::int AS retry_after "
                    "FROM rate_limits WHERE bucket=%s FOR UPDATE",
                    (rate_key,),
                )
            ).fetchone()
            if row["active"] and row["count"] >= 5:
                raise LoginRateLimited(row["retry_after"])
            user_id = await verify(conn)
            if user_id is None:
                await conn.execute(
                    "UPDATE rate_limits SET count=%s,expires_at=%s WHERE bucket=%s",
                    (
                        row["count"] + 1 if row["active"] else 1,
                        row["expires_at"]
                        if row["active"]
                        else datetime.now(UTC) + timedelta(minutes=15),
                        rate_key,
                    ),
                )
                return None
            # Keep the locked row to serialize concurrent attempts, resetting only its counter.
            await conn.execute(
                "UPDATE rate_limits SET count=0,expires_at=now()+interval '15 minutes' WHERE bucket=%s",
                (rate_key,),
            )
            token = secrets.token_urlsafe(32)
            if previous:
                await conn.execute("DELETE FROM sessions WHERE token_hash=%s", (digest(previous),))
            await conn.execute(
                "INSERT INTO sessions(token_hash,expires_at,user_id) VALUES (%s,%s,%s)",
                (digest(token), datetime.now(UTC) + timedelta(days=7), user_id),
            )
        return token

    async def login(self, email, password, previous=None, *, rate_key):
        async def verify(conn):
            row = await (
                await conn.execute(
                    "SELECT id,password_hash FROM users WHERE email=%s", (email.strip().lower(),)
                )
            ).fetchone()
            ok = verify_password(password, row["password_hash"] if row else _DUMMY_HASH)
            return row["id"] if row and ok else None

        return await self._attempt(verify, previous, rate_key)

    async def signup(self, email, password, invite_code, previous=None, *, rate_key):
        """Returns (token, None), or (None, reason) with reason "invite" or "duplicate"."""
        outcome = {}
        expected = self.cfg.signup_invite_code.get_secret_value()

        async def verify(conn):
            if not matches(invite_code, expected):
                outcome["reason"] = "invite"
                return None
            row = await (
                await conn.execute(
                    "INSERT INTO users(email,password_hash) VALUES (%s,%s) "
                    "ON CONFLICT DO NOTHING RETURNING id",
                    (email.strip().lower(), hash_password(password)),
                )
            ).fetchone()
            if not row:
                outcome["reason"] = "duplicate"
                return None
            return row["id"]

        token = await self._attempt(verify, previous, rate_key)
        return token, outcome.get("reason")

    async def issue_capability(self, prefix, read_only, budget):
        token = secrets.token_urlsafe(32)
        await self.store.execute(
            "INSERT INTO agent_capabilities(token_hash,operation_prefix,read_only,budget,expires_at) VALUES (%s,%s,%s,%s,now()+interval '5 minutes')",
            (digest(token), prefix, read_only, budget),
        )
        return token

    async def capability(self, token):
        return await self.store.query(
            "SELECT * FROM agent_capabilities WHERE token_hash=%s AND expires_at>now()",
            (digest(token),),
            one=True,
        )


class Guard:
    """ASGI guard also protects MCP mount, before parsing user bodies."""

    def __init__(self, app, auth):
        self.app, self.auth = app, auth

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        origin = headers.get("origin")
        mutation = scope["method"] not in ("GET", "HEAD", "OPTIONS")
        bearer = headers.get("authorization", "")
        bearer = bearer[7:] if bearer.startswith("Bearer ") else ""
        cfg = self.auth.cfg

        async def reject(status, detail):
            await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)

        # Require the explicitly configured origin, never untrusted forwarded headers.
        if origin and origin != cfg.app_origin:
            return await reject(403, "Origin not allowed")
        # Browsers can send permissive parent-domain cookies and multiple Cookie
        # fields. SimpleCookie rejects an entire header for one unrelated value;
        # a dict of ASGI headers also loses all but the last Cookie field.
        raw_cookies = "; ".join(
            value.decode("latin-1") for key, value in scope["headers"] if key.lower() == b"cookie"
        )
        token = cookie_parser(raw_cookies).get(COOKIE, "")
        capability = None
        if path == "/mcp" or path.startswith("/mcp/"):
            if not matches(bearer, cfg.mcp_auth_token.get_secret_value()):
                capability = await self.auth.capability(bearer) if bearer else None
                if not capability:
                    return await reject(401, "Unauthorized")
            principal = "mcp"
        elif path.startswith("/api/internal/"):
            if not matches(bearer, cfg.box_shared_secret.get_secret_value()):
                return await reject(401, "Unauthorized")
            principal = "worker"
        elif path in ("/api/login", "/api/signup", "/api/session", "/api/health"):
            principal = "public"
            if path in ("/api/login", "/api/signup") and origin != cfg.app_origin:
                return await reject(403, "Origin required")
        elif path.startswith("/api/"):
            if matches(bearer, cfg.api_auth_token.get_secret_value()):
                principal = "api"
            elif await self.auth.session_valid(token):
                principal = "session"
            else:
                return await reject(401, "Unauthorized")
            if path.startswith("/api/confirmations") and principal != "session":
                return await reject(403, "Confirmation requires a user session")
            if mutation and principal == "session" and origin != cfg.app_origin:
                return await reject(403, "Origin required")
        else:
            return await reject(404, "Not found")
        if path != "/api/health":
            # Proxy headers are not trusted here. Deploy uvicorn with trusted nginx proxy
            # addresses only; request.client is then the verified client address.
            ip = str((scope.get("client") or ("unknown",))[0])
            identity = hmac.new(
                cfg.app_password.get_secret_value().encode(), ip.encode(), hashlib.sha256
            ).hexdigest()
            # A separate coarse request limit bounds malformed submissions too.
            # The stricter password-failure budget is checked atomically in login().
            scope.setdefault("state", {})["login_bucket"] = "login:" + identity
            credential = path in ("/api/login", "/api/signup")
            limit, window = (60, 60) if credential else (180, 60)
            bucket = ("login-requests:" if credential else principal + ":") + identity
            if not await self.auth.rate(bucket, limit, window):
                return await reject(429, "Rate limit exceeded")
        scope.setdefault("state", {})["principal"] = principal
        scope["state"]["session_token"] = token
        # Bound JSON and MCP request memory, including chunked transfer encoding.
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > 65536:
                return await reject(413, "Request too large")
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        used = False

        async def replay():
            nonlocal used
            if not used:
                used = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def secured_send(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).extend(
                    [
                        (b"cache-control", b"no-store"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-frame-options", b"DENY"),
                    ]
                )
            await send(message)

        context = mcp_capability.set(capability)
        try:
            await self.app(scope, replay, secured_send)
        finally:
            mcp_capability.reset(context)
