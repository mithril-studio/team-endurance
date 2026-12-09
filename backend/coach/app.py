import asyncio
import logging
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

import httpx
from fastapi import Body, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from coach.agent import Agent, AgentUnavailable
from coach.analytics import insights
from coach.auth import COOKIE, Auth, Guard, LoginRateLimited, digest
from coach.config import Settings
from coach.db import Store
from coach.intervals import Intervals, UpstreamError
from coach.jobs import Jobs
from coach.mcp_server import create_mcp
from coach.models import (
    ActivityInput,
    AthleteScoresInput,
    ChatInput,
    ConversationId,
    CurvesInput,
    DateRange,
    JobInput,
    LoginInput,
    SignupInput,
)
from coach.sessions import SessionInput, combined_activities
from coach.tools import ToolError, ToolService
from coach.whoop import OAuthInput, Whoop


def create_app(settings=None, *, store=None, source=None):
    cfg = settings or Settings()
    owns_store = store is None
    db = store or Store(cfg.database_url.get_secret_value())
    client = httpx.AsyncClient(follow_redirects=False, limits=httpx.Limits(max_connections=20))
    source = source or Intervals(
        cfg.intervals_api_key.get_secret_value(), cfg.intervals_athlete_id, client
    )
    auth = Auth(cfg, db)
    tools = ToolService(db, source)
    agent = Agent(cfg, db, tools, client)
    jobs = Jobs(cfg, db, tools, agent)
    whoop = Whoop(cfg, db, client)
    jobs.whoop = whoop
    mcp = create_mcp(tools, cfg)
    # Network libraries can log request URLs containing API keys.
    for logger in ("httpx", "httpcore", "mcp", "psycopg.pool"):
        logging.getLogger(logger).setLevel(logging.CRITICAL)

    @asynccontextmanager
    async def lifespan(app):
        app.state.ready = False
        if owns_store:
            await db.open()
        await db.migrate()
        await auth.bootstrap_admin()
        task = None
        try:
            async with mcp.router.lifespan_context(mcp):
                app.state.ready = True
                if cfg.background_enabled:
                    task = asyncio.create_task(jobs.loop())
                yield
        finally:
            app.state.ready = False
            if task:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await client.aclose()
            if owns_store:
                await db.close()

    app = FastAPI(
        title="Team-Endurance", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
    )
    app.state.ready = False
    app.state.store, app.state.tools, app.state.jobs = db, tools, jobs
    app.state.agent, app.state.auth, app.state.settings = agent, auth, cfg
    app.state.whoop = whoop
    app.add_middleware(Guard, auth=auth)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    async def invalid(request, exc):
        # Pydantic's default payload reflects submitted passwords/tokens back to clients.
        return JSONResponse({"detail": "Invalid request arguments"}, status_code=422)

    @app.exception_handler(ToolError)
    async def tool_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)

    @app.exception_handler(UpstreamError)
    async def upstream_error(request, exc):
        return JSONResponse(
            {"detail": "Intervals is unavailable or rejected the request"}, status_code=502
        )

    @app.exception_handler(AgentUnavailable)
    async def agent_error(request, exc):
        return JSONResponse(
            {"detail": str(exc), "code": exc.code, "configured": agent.status()["configured"]},
            status_code=503,
        )

    @app.exception_handler(ValueError)
    async def value_error(request, exc):
        return JSONResponse({"detail": "Invalid or conflicting request"}, status_code=422)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        return JSONResponse({"detail": "Service temporarily unavailable"}, status_code=503)

    async def wake():
        # A first successful UI read may render empty cache while durable initial sync runs.
        # Subsequent reads are always cache-first and never wait for an external fetch.
        if cfg.background_enabled:
            slot = int(datetime.now().timestamp()) // cfg.sync_interval_seconds
            await db.enqueue(f"sync:{slot}", "sync", {})
            jobs.wakeup.set()

    @app.get("/api/health")
    async def health():
        ready = app.state.ready
        try:
            async with asyncio.timeout(2):
                await db.query("SELECT 1", one=True)
        except Exception:
            ready = False
        return JSONResponse({"ready": ready}, status_code=200 if ready else 503)

    @app.get("/api/session")
    async def session(request: Request):
        token = request.state.session_token
        user = await auth.session_user(token)
        # Status only: never log cookie values, credentials, or request headers.
        logging.getLogger("uvicorn.error").info(
            "Browser session check: %s",
            "valid" if user else "unknown-session" if token else "missing-cookie",
        )
        return {
            "authenticated": bool(user),
            "cookie_received": bool(token),
            "user": user
            and {"id": user["id"], "email": user["email"], "is_admin": user["is_admin"]},
        }

    def rate_limited(exc):
        return JSONResponse(
            {"detail": "Too many incorrect attempts. Please wait before trying again."},
            status_code=429,
            headers={"Retry-After": str(exc.retry_after)},
        )

    def session_cookie(token):
        response = JSONResponse({"authenticated": True})
        response.set_cookie(
            COOKIE,
            token,
            max_age=7 * 86400,
            secure=True,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/api/login")
    async def login(body: LoginInput, request: Request):
        try:
            token = await auth.login(
                body.email,
                body.password,
                request.state.session_token,
                rate_key=request.state.login_bucket,
            )
        except LoginRateLimited as exc:
            return rate_limited(exc)
        if token is None:
            raise ToolError("Invalid email or password", 401)
        return session_cookie(token)

    @app.post("/api/signup")
    async def signup(body: SignupInput, request: Request):
        if not cfg.signup_invite_code.get_secret_value():
            raise ToolError("Sign-up is closed", 403)
        try:
            token, reason = await auth.signup(
                body.email,
                body.password,
                body.invite_code,
                request.state.session_token,
                rate_key=request.state.login_bucket,
            )
        except LoginRateLimited as exc:
            return rate_limited(exc)
        if reason == "invite":
            raise ToolError("Invalid invite code", 403)
        if reason == "duplicate":
            raise ToolError("An account with this email already exists", 409)
        response = session_cookie(token)
        response.status_code = 201
        return response

    @app.post("/api/logout")
    async def logout(request: Request):
        await db.execute(
            "DELETE FROM sessions WHERE token_hash=%s", (digest(request.state.session_token),)
        )
        response = JSONResponse({"authenticated": False})
        response.delete_cookie(COOKIE, secure=True, httponly=True, samesite="strict", path="/")
        return response

    @app.get("/api/dashboard")
    async def dashboard(oldest: date | None = None, newest: date | None = None):
        today = datetime.now(ZoneInfo("Europe/Amsterdam")).date()
        dates = DateRange(
            oldest=oldest or today - timedelta(days=28), newest=newest or today + timedelta(days=14)
        )
        await wake()
        activities = await combined_activities(db, dates.oldest, dates.newest)
        events = await db.range("events", dates.oldest, dates.newest)
        wellness = await db.range("wellness", dates.oldest, dates.newest)
        fitness = await db.range("fitness_daily", dates.oldest, dates.newest)
        settings = await db.settings()
        data = insights(activities, wellness, settings)
        data["agent"] = agent.status()
        return {
            "activities": activities,
            "events": events,
            "wellness": wellness,
            "fitness": fitness,
            "settings": settings,
            "sync": await db.sync_status(),
            "insights": data,
        }

    def user_session(request):
        if request.state.principal != "session":
            raise ToolError("A browser session is required", 403)

    @app.post("/api/sessions", status_code=201)
    async def save_session(body: SessionInput, request: Request):
        user_session(request)
        activity = body.activity()
        async with db.lock("session:" + activity["id"], wait=True) as conn:
            row = await db.query(
                "SELECT data FROM local_sessions WHERE id=%s",
                (activity["id"],),
                conn=conn,
                one=True,
            )
            existing = row["data"] if row else None
            if existing and existing != activity:
                raise ToolError("Session ID already used", 409)
            if not existing:
                await db.put(
                    "local_sessions",
                    activity["id"],
                    activity,
                    activity["start_date_local"][:10],
                    conn=conn,
                )
        return activity

    @app.post("/api/sessions/{id}/delete")
    async def delete_session(id: str, request: Request):
        user_session(request)
        await db.execute("DELETE FROM local_sessions WHERE id=%s", (ActivityInput(id=id).id,))
        return {"deleted": True}

    @app.get("/api/whoop")
    async def whoop_status(request: Request):
        user_session(request)
        return await whoop.status()

    @app.post("/api/whoop/authorize")
    async def whoop_authorize(request: Request):
        user_session(request)
        return await whoop.authorize(request.state.session_token)

    @app.post("/api/whoop/connect")
    async def whoop_connect(body: OAuthInput, request: Request):
        user_session(request)
        result = await whoop.connect(body, request.state.session_token)
        await db.enqueue("whoop-connect:" + uuid.uuid4().hex, "whoop_sync", {})
        jobs.wakeup.set()
        return result

    @app.post("/api/whoop/sync")
    async def whoop_sync(request: Request):
        user_session(request)
        return await whoop.sync()

    @app.post("/api/whoop/disconnect")
    async def whoop_disconnect(request: Request):
        user_session(request)
        return await whoop.disconnect()

    @app.get("/api/whoop/workouts")
    async def whoop_workouts(request: Request, oldest: date, newest: date):
        user_session(request)
        dates = DateRange(oldest=oldest, newest=newest)
        return {"workouts": await combined_activities(db, dates.oldest, dates.newest, review=True)}

    @app.get("/api/activity/{id}")
    async def activity(id: str):
        return await tools.call("get_activity", ActivityInput(id=id).model_dump())

    @app.get("/api/athlete-scores")
    async def athlete_scores():
        return await db.athlete_scores()

    @app.post("/api/athlete-scores")
    async def save_athlete_scores(body: AthleteScoresInput):
        return await db.save_athlete_scores(body)

    @app.get("/api/activity/{id}/streams")
    async def streams(id: str):
        return await tools.activity(ActivityInput(id=id).id, streams=True)

    @app.get("/api/curves")
    async def curves(sport: str = "Run", period: int = 84):
        return await tools.call("get_curves", CurvesInput(sport=sport, period=period).model_dump())

    @app.post("/api/sync")
    async def sync():
        return await tools.sync.run()

    @app.get("/api/conversations")
    async def conversations():
        return {"conversations": await db.conversations()}

    @app.post("/api/conversations", status_code=201)
    async def new_conversation():
        return await db.create_conversation("web:" + uuid.uuid4().hex)

    async def require_conversation(identifier):
        if not await db.conversation_exists(identifier):
            raise ToolError("Conversation not found", 404)

    @app.get("/api/chat")
    async def chat_history(conversation_id: ConversationId = "web"):
        await require_conversation(conversation_id)
        return {"messages": await db.history(conversation_id), "agent": agent.status()}

    @app.post("/api/chat")
    async def chat(
        body: ChatInput, idempotency_key: Annotated[str | None, Header(max_length=200)] = None
    ):
        await require_conversation(body.conversation_id)
        await tools.sync.run()
        reply = await agent.respond(
            body.message,
            key="web:" + (idempotency_key or uuid.uuid4().hex),
            channel=body.conversation_id,
        )
        jobs.wakeup.set()
        return {"reply": reply}

    @app.post("/api/tools/{name}")
    async def tool(
        name: str,
        arguments: Annotated[dict, Body()],
        idempotency_key: Annotated[str | None, Header(max_length=200)] = None,
    ):
        result = await tools.call(
            name, arguments, operation_key="api:" + idempotency_key if idempotency_key else None
        )
        jobs.wakeup.set()
        return result

    @app.get("/api/confirmations")
    async def confirmations():
        return {"pending": await tools.pending_deletions()}

    @app.post("/api/confirmations/{token}/confirm")
    async def confirm(token: str):
        if len(token) > 100:
            raise ToolError("Invalid confirmation", 422)
        result = await tools.confirm_delete(token)
        jobs.wakeup.set()
        return result

    @app.get("/api/reports")
    async def reports(limit: Annotated[int, Query(ge=1, le=100)] = 50):
        # Read-only scheduled touchpoints. The session guard already rejects anonymous
        # callers; the scheduled channel never accepts user posts, so there is no composer.
        return {"reports": await db.reports(limit)}

    @app.post("/api/internal/job", status_code=202)
    async def job(body: JobInput):
        return await jobs.accept_job(body.model_dump(mode="json", exclude_none=True))

    @app.get("/api/jobs")
    async def job_status():
        rows = await db.query(
            "SELECT key,kind,status,attempts,error,available_at,updated_at FROM work_items WHERE status<>'succeeded' ORDER BY updated_at DESC LIMIT 100"
        )
        return {"pending": rows, "agent": agent.status()}

    # SDK owns Streamable HTTP framing and session management. Its lifespan is explicitly
    # entered above because ASGI mounts don't run their own lifespan automatically.
    app.mount("/", mcp)
    return app


app = create_app()
