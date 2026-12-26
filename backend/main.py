import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from agents.commander import Commander, install
from agents.leases import WATCHER, Away
from backend import slo, tracing
from backend.approval import router as approval_router
from backend.background import spawn
from backend.dashboard_api import router as dashboard_router
from backend.database import DATABASE_URL
from backend.dev_api import router as dev_router
from backend.faults_api import router as faults_router
from backend.limiter import limiter
from backend.ml_api import router as ml_router
from backend.slack import router as slack_router

# Configure logging (uvicorn will override handler; this sets levels)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
)

log = logging.getLogger(__name__)

APPROVAL_SWEEP_SECONDS = 30
ANSWER_SECONDS = 2  # how long an answer given to the other instance may lie
TAKE_OVER_AFTER = 3  # checks in a row without a leader
LEASE_CHECK_SECONDS = 5  # how soon a standby notices that nobody leads


async def _run_watcher_forever(commander: Commander, standby: bool = False) -> None:
    """Keep the watcher loop alive: restart it 10 s after any crash."""
    from agents.watcher_loop import watcher_loop

    while True:
        try:
            await watcher_loop(commander, standby)
        except Exception as e:
            log.exception("WatcherLoop crashed: %s — restarting in 10s", e)
            await asyncio.sleep(10)


async def _sweep_forever(commander: Commander) -> None:
    """Continue incidents nobody works on (their process died), answer overdue approvals as timed out (situation 10)."""
    while True:
        try:
            if resumed := await commander.recover():
                log.info("Resumed %d incident(s) another process left behind", len(resumed))
        except Exception:
            log.exception("Recovering incidents failed")
        await asyncio.sleep(APPROVAL_SWEEP_SECONDS)
        try:
            await commander.expire_approvals()
        except Exception:
            log.exception("Approval sweep failed")


async def _answers_forever(commander: Commander) -> None:
    """Take the answers people gave to an instance that does not act, or that died before it used them."""
    while True:
        try:
            await commander.take_answers()
        except Exception:
            log.exception("Taking answers failed")
        await asyncio.sleep(ANSWER_SECONDS)


async def _lead_forever(commander: Commander, watch: bool, shadow: bool) -> None:
    """Do what only one instance may do while this one holds the Watcher's lease; otherwise look on silently."""
    from backend import detection

    leases = commander.leases
    if leases is None:
        raise RuntimeError("leading needs leases: open the Commander with Commander.open")
    leading: bool | None = None
    free = 0  # checks in a row that found nobody leading
    tasks: list[asyncio.Task[None]] = []
    try:
        while True:
            try:
                now = await leases.take(WATCHER)
            except Away as exc:
                log.warning("No database, so nobody leads from here: %s", exc)
                now = False
            if now and leading is False and (free := free + 1) < TAKE_OVER_AFTER:
                # The leader may only have lost its connection: let it come back before a standby steps in
                await leases.drop(WATCHER)
                now = False
            elif not now:
                free = 0
            if now is not leading:
                for t in tasks:
                    await _stop(t)
                log.info("This instance %s", "leads" if now else "is on standby")
                tasks = [spawn(_sweep_forever(commander)), spawn(_answers_forever(commander))] if now else []
                if watch:
                    tasks.append(spawn(_run_watcher_forever(commander, standby=not now)))
                if now and watch and shadow:
                    tasks.append(spawn(detection.shadow_forever()))
                leading = now
            await asyncio.sleep(LEASE_CHECK_SECONDS)
    finally:
        for t in tasks:
            await _stop(t)
        await leases.drop(WATCHER)  # the next instance need not wait for this one to end


async def _seed_memory() -> None:
    """Add the synthetic past incidents to an empty memory (agents/memory.py)."""
    from agents.memory import seed

    try:
        added = await seed()
        if added:
            log.info("Seeded incident memory with %d past incidents", added)
    except Exception:
        log.warning("Seeding incident memory failed", exc_info=True)


async def _stop(task: asyncio.Task[None] | None) -> None:
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Run migrations, open the Incident Commander, resume what a restart interrupted, start the watcher."""
    from backend.startup import run_migrations

    if run_migrations():
        log.info("Database migrations applied")
    else:
        log.warning("Migrations skipped or failed — tables may be missing")

    if tracing.start() and slo.start():
        log.info("Traces and metrics go to %s", tracing.ENDPOINT)
    async with contextlib.AsyncExitStack() as stack:
        commander: Commander | None = None
        try:
            commander = await stack.enter_async_context(Commander.open(os.environ.get("DATABASE_URL", DATABASE_URL)))
        except Exception:
            log.exception("Incident Commander unavailable (database?); approvals and the watcher are off")
        install(commander)
        lead: asyncio.Task[None] | None = None
        from backend import detection

        models = await detection.load_registry()
        log.info("Models: %s", models)
        if commander is not None:
            spawn(_seed_memory())
            watch = os.getenv("WATCHER_ENABLED", "1") == "1"
            if not watch:
                log.info("WatcherLoop disabled via WATCHER_ENABLED=0")
            lead = spawn(_lead_forever(commander, watch, bool(models.get("challenger_version"))))
        yield
        await _stop(lead)
        install(None)
    slo.stop()
    tracing.stop()


app = FastAPI(title="SentinelAI", version="0.1.0", lifespan=lifespan)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)  # type: ignore[arg-type]  # slowapi's handler is narrower than Starlette's signature
app.add_middleware(SlowAPIMiddleware)

app.middleware("http")(slo.middleware)

DEFAULT_CORS_ORIGINS = "http://localhost:3000"


def parse_cors_origins(raw: str | None) -> list[str]:
    """Origins allowed to call the API from a browser: the console's, listed explicitly.

    A wildcard is ignored: any website an operator has open could otherwise call the approval and chaos
    endpoints (see docs/security/THREAT_MODEL.md, T2).
    """
    origins = [o.strip().rstrip("/") for o in (raw or DEFAULT_CORS_ORIGINS).split(",") if o.strip()]
    if "*" in origins:
        log.warning("CORS_ORIGINS contains '*'; ignoring it. List the console's origin explicitly.")
        origins = [o for o in origins if o != "*"]
    return origins or [DEFAULT_CORS_ORIGINS]


app.add_middleware(
    CORSMiddleware,
    allow_origins=parse_cors_origins(os.getenv("CORS_ORIGINS")),
    allow_credentials=False,  # the console sends no cookies or auth headers; IAP handles identity in P2-T8
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# Register routers
app.include_router(approval_router)
app.include_router(slack_router)
app.include_router(dashboard_router)
app.include_router(ml_router)

# Dev router only when SENTINEL_DEV_MODE=1 (default: disabled for production)
if os.getenv("SENTINEL_DEV_MODE", "0") == "1":
    app.include_router(dev_router)
    app.include_router(faults_router)  # console fault injection: the operator's kube context, never the agents


@app.get("/health")
def health():
    """Basic liveness — always returns 200 if the process is up."""
    return {"status": "healthy", "service": "sentinelai"}


@app.get("/health/ready")
def health_ready():
    """
    Readiness check: Postgres must be reachable; telemetry configuration is reported only.
    Returns 200 when Postgres is healthy, 503 otherwise.
    """
    from fastapi.responses import JSONResponse
    from sqlalchemy import text

    results = {}
    all_ok = True

    # Postgres
    try:
        from backend.database import engine

        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        results["postgres"] = "ok"
    except Exception as e:
        results["postgres"] = f"error: {str(e)[:80]}"
        all_ok = False

    # Telemetry comes from Google Cloud (ADR-0005). Report whether it is configured; don't call the API on
    # every probe (reads are metered) and don't fail readiness: only the watcher needs it.
    from backend import telemetry

    results["telemetry"] = "ok" if telemetry.PROJECT else "error: SENTINEL_GCP_PROJECT not set"

    if all_ok:
        return {"status": "ready", "checks": results}
    return JSONResponse(
        status_code=503,
        content={"status": "not_ready", "checks": results},
    )
