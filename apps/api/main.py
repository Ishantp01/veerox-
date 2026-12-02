from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from apps.api.channels.voice.realtime_bridge import router as voice_stream_router
from apps.api.channels.voice.webhook import router as voice_router
from apps.api.channels.whatsapp.webhook import router as whatsapp_router
from apps.api import pilot
from apps.api.config import settings
from apps.api.db.startup_seed import ensure_env_seed_data_on_startup, ensure_owner_voice_agent
from apps.api.logging import setup_logging
from apps.api.rate_limit import limiter
from apps.api.routers import (
    admin,
    appointments,
    auth,
    billing,
    chat,
    payments,
    conversation_engine,
    conversation_engine_config,
    conversation_internal,
    conversations,
    crm,
    diag,
    elevenlabs_webhooks,
    follow_ups,
    health,
    lead_follow_ups,
    leads,
    media,
    sales,
    team,
    templates,
    tickets,
    usage,
)
from apps.api.sentry import init_sentry
from apps.api.workers.runner import start_background_workers


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    setup_logging()
    init_sentry()
    # Run any pending Alembic migrations at startup — safe to run on every
    # deploy (alembic upgrade head is idempotent: a no-op when already current).
    # This means the Render start command never needs changing — migrations
    # always run before the app accepts traffic.
    try:
        import structlog as _structlog
        from alembic.config import Config as _AlembicConfig
        from alembic import command as _alembic_command
        import os as _os

        _log = _structlog.get_logger("migrations")
        _ini = _os.path.join(_os.path.dirname(_os.path.dirname(_os.path.dirname(__file__))), "alembic.ini")
        _cfg = _AlembicConfig(_ini)
        # In a worker thread: migrations/env.py calls asyncio.run(), which
        # refuses to run inside this already-running event loop ("asyncio.run()
        # cannot be called from a running event loop") — that silently skipped
        # every startup migration until this was moved off the loop.
        import asyncio as _asyncio

        await _asyncio.to_thread(_alembic_command.upgrade, _cfg, "head")
        _log.info("migrations_ok")
    except Exception as _exc:  # noqa: BLE001 — a migration failure must surface but not crash startup
        import structlog as _structlog
        _structlog.get_logger("migrations").error("migrations_failed", error=str(_exc))

    await ensure_env_seed_data_on_startup()
    try:
        import structlog

        from apps.api.channels.voice.config_check import check_voice_config

        for issue in check_voice_config():
            if issue.level != "info":
                structlog.get_logger("voice_config").warning("voice_config_issue", level=issue.level, code=issue.code, detail=issue.message)
    except Exception:  # noqa: BLE001 - a diagnostic must never block startup
        pass

    background_tasks: tuple[asyncio.Task[None], ...] = ()
    if settings.run_background_workers:
        background_tasks = start_background_workers()
    else:
        import structlog

        structlog.get_logger("workers").info("background_workers_not_started_in_api_process")
    async def _startup_voice_check() -> None:
        from apps.api.channels.voice import elevenlabs_client
        from apps.api.channels.voice.voice_profile import platform_voice_id

        import structlog

        result = await elevenlabs_client.validate_voice(platform_voice_id())
        log = structlog.get_logger("voice_config")
        if result.ok is False:
            log.error(
                "voice_preflight_failed",
                reason=result.reason,
                hint="fix ELEVENLABS_VOICE_ID: calls would be silent",
            )
        elif result.ok is None:
            log.warning("voice_preflight_unavailable", reason=result.reason)
        else:
            log.info("voice_preflight_ok")

    async def _warm_voice_greetings() -> None:
        try:
            from apps.api.channels.voice.realtime_bridge import warm_all_org_greetings

            await warm_all_org_greetings()
        except Exception:  # noqa: BLE001 - best-effort, never block startup
            pass

    greeting_warm_task = asyncio.create_task(_warm_voice_greetings())
    owner_agent_task = asyncio.create_task(ensure_owner_voice_agent())

    voice_check_task = (
        asyncio.create_task(_startup_voice_check())
        if settings.voice_preflight_voice_check and settings.voice_tts_provider == "elevenlabs"
        else None
    )
    try:
        yield
    finally:
        greeting_warm_task.cancel()
        owner_agent_task.cancel()
        if voice_check_task is not None:
            voice_check_task.cancel()
        for task in background_tasks:
            task.cancel()
        for task in background_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass


def create_app() -> FastAPI:
    # Pilot mode (ENVIRONMENT=pilot) publishes no API documentation: the schema lists every admin route.
    docs_off = {"docs_url": None, "redoc_url": None, "openapi_url": None} if pilot.pilot_mode() else {}
    app = FastAPI(
        title="Veerox AI",
        description="Voice + WhatsApp AI agent backend.",
        version="0.1.0",
        lifespan=lifespan,
        **docs_off,
    )

    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

    # Read allowed CORS origins from settings (env-driven). Set
    # CORS_ALLOWED_ORIGINS in Render to include the deployed frontend URL,
    # e.g. "https://veerox-web.vercel.app,http://localhost:3001".
    allowed_origins = [o.strip() for o in settings.cors_allowed_origins.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Session-Token", "X-Admin-Token"],
    )

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(billing.router)
    app.include_router(payments.router)
    app.include_router(conversations.router)
    app.include_router(conversation_engine.router)
    app.include_router(conversation_engine_config.router)
    app.include_router(conversation_internal.router)
    app.include_router(leads.router)
    app.include_router(crm.router)
    app.include_router(appointments.router)
    app.include_router(follow_ups.router)
    app.include_router(lead_follow_ups.router)
    app.include_router(templates.router)
    app.include_router(sales.router)
    app.include_router(team.router)
    app.include_router(tickets.router)
    app.include_router(tickets.admin_router)
    app.include_router(usage.router)
    app.include_router(usage.admin_router)
    app.include_router(usage.internal_router)
    app.include_router(admin.router)
    app.include_router(chat.router)
    app.include_router(media.router)
    app.include_router(diag.router)
    app.include_router(whatsapp_router)
    app.include_router(voice_router)
    app.include_router(voice_stream_router)
    app.include_router(elevenlabs_webhooks.router)  # ElevenLabs Agents tool + post-call webhooks
    from apps.api.channels.voice.providers.elevenlabs import stream_bridge as _el_stream_bridge

    app.include_router(_el_stream_bridge.router)  # Plivo Voice API ⇄ ElevenLabs agent audio bridge

    return app


app = create_app()
