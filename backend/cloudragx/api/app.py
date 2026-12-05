from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from cloudragx.api.routers import assistant, auth, envs, incidents, otlp, platform
from cloudragx.core.bootstrap import ensure_admin, ensure_org, seed_knowledge
from cloudragx.core.config import Settings, get_settings
from cloudragx.core.logging import setup_logging
from cloudragx.db.base import Database
from cloudragx.runtime.env_runtime import RuntimeManager

log = logging.getLogger("cloudragx.api")


def create_app(settings: Settings | None = None, db: Database | None = None, store=None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.db.create_all()  # idempotent; Alembic migrations are the source of truth for Postgres
        with app.state.db.session() as s:
            org = ensure_org(s)
            ensure_admin(s, org, settings.admin_email, settings.admin_password)
            n = seed_knowledge(s, org)
            log.info("bootstrap complete: org=%s runbooks=%d", org.name, n)
            from sqlalchemy import update

            from cloudragx.db.models import Environment

            # runtimes live in memory: environments from a previous process are not running
            resume = [e.id for e in s.query(Environment).filter(Environment.status == "running",
                                                                 Environment.mode == "observed")]
            s.execute(update(Environment).where(Environment.status == "running").values(status="stopped"))
        if settings.resume_observed and resume:
            threading.Thread(target=_resume_observed, args=(app, resume), name="resume-observed", daemon=True).start()
        if settings.env == "production" and settings.jwt_secret.startswith("dev-only-change-me"):
            raise RuntimeError("CLOUDRAGX_JWT_SECRET must be set in production")
        yield
        app.state.runtimes.stop_all()

    app = FastAPI(title="CloudRAG X API", version="0.1.0", lifespan=lifespan,
                  description="Autonomous cloud reliability intelligence platform. All simulated data is labelled origin=simulated.")
    app.state.settings = settings
    app.state.db = db or Database(settings.database_url)
    if store is None:
        from cloudragx.telemetry.clickhouse import make_store

        store = make_store(settings)
    app.state.store = store
    app.state.runtimes = RuntimeManager()

    app.add_middleware(CORSMiddleware, allow_origins=[o.strip() for o in settings.cors_origins.split(",") if o.strip()],
                       allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

    hits: dict[str, deque] = defaultdict(deque)

    @app.middleware("http")
    async def rate_limit(request: Request, call_next):
        if request.url.path.startswith("/api/") and not request.url.path.endswith("/stream"):
            key = request.client.host if request.client else "?"
            now = time.monotonic()
            q = hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= settings.rate_limit_per_minute:
                return JSONResponse({"detail": "rate limit exceeded"}, status_code=429)
            q.append(now)
        resp = await call_next(request)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    for r in (auth.router, envs.router, incidents.router, platform.router, assistant.router):
        app.include_router(r, prefix="/api/v1")
    app.include_router(otlp.router)  # OTLP/HTTP lives at the standard path, outside the UI API and its rate limit

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    return app


def _resume_observed(app: FastAPI, env_ids: list[str]) -> None:
    """Restart observed environments that were collecting when the API stopped. Their telemetry was kept by the
    durable store, so detectors resume with their baselines. Runs in the background: discovery can take seconds."""
    import time

    from cloudragx.api.routers.envs import make_observed
    from cloudragx.db.models import Environment

    pending = list(env_ids)
    for attempt in range(6):  # a laptop waking up or a network blip often fails the first discovery: retry
        if attempt:
            time.sleep(min(60, 10 * attempt))
        failed = []
        for env_id in pending:
            with app.state.db.session() as s:
                env = s.get(Environment, env_id)
                if env is None:
                    continue
                s.expunge(env)
            try:
                make_observed(app, env).start()
                log.info("resumed observed environment %s (%s)", env.name, env_id)
            except Exception as e:  # cluster/account unreachable: try again shortly, then leave it stopped
                failed.append(env_id)
                log.warning("could not resume observed environment %s (attempt %d): %s", env_id, attempt + 1,
                            getattr(e, "detail", type(e).__name__))
        pending = failed
        if not pending:
            return


app = None  # created by `cloudragx serve` / uvicorn factory


def factory() -> FastAPI:
    return create_app()
