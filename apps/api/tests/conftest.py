from __future__ import annotations

import os
import time
from collections.abc import AsyncGenerator

import httpx
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from apps.api.config import settings
from apps.api.db.base import Base
from apps.api.deps import get_db
from apps.api.routers import auth as auth_router


@pytest.fixture(autouse=True)
def _no_platform_channel_credentials_leak(monkeypatch: pytest.MonkeyPatch) -> None:
    """Blank the platform-wide Plivo/Twilio/Meta credentials for every test.

    core/org_credentials.py falls back to these settings.* values for ONE
    org: settings.default_org_id — which is also the conventional test org
    id (UUID "00000000-...0001") every test module in this suite seeds as
    its default org. Without this, whatever real values happen to be in
    this repo's .env (loaded into the `settings` singleton even under
    pytest — there's no separate test-settings source) would leak into any
    test asserting "not configured" behavior for that org, making test
    outcomes depend on the developer's local .env. Tests that specifically
    want to exercise the owner-org env fallback (see
    test_org_credentials.py) re-set these themselves via monkeypatch after
    this fixture runs, which layers on top cleanly."""
    for attr in (
        "plivo_auth_id",
        "plivo_auth_token",
        "twilio_account_sid",
        "twilio_auth_token",
        "meta_app_id",
        "meta_app_secret",
        "meta_access_token",
        "meta_whatsapp_business_account_id",
        "meta_verify_token",
    ):
        monkeypatch.setattr(settings, attr, None)
    # Same reason: a developer testing Sarvam locally must not change how the suite's ElevenLabs tests run.
    monkeypatch.setattr(settings, "voice_tts_engine", "elevenlabs")


@pytest.fixture(autouse=True)
def _voice_reply_shaping_is_opt_in_for_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The short-reply instruction is on by default in production, but many voice tests assert the exact
    response.create body. Keep them on the plain body; tests/test_voice_reply_shaping.py turns it on."""
    monkeypatch.setattr(settings, "voice_reply_brevity", False)
    monkeypatch.setattr(settings, "voice_reply_wait_transcript_ms", 0)


@pytest.fixture(autouse=True)
def _local_dev_safety_knobs_do_not_leak_into_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reset the developer's local safety settings to their code defaults for every test.

    Covers the dial allowlist, voice preflight, call limits and diagnostics, for the same reason
    as above: a developer who restricts their local stack to one test phone must not change what
    the suite asserts. Tests that exercise a knob set it themselves afterwards."""
    for attr, default in (
        ("voice_dial_allowlist", ""),
        ("voice_preflight_voice_check", False),
        ("voice_pipeline_diag", False),
        ("voice_max_active_streams", 0),
        ("voice_max_call_seconds", 0),
        ("voice_outbound_time_limit_seconds", 0),
        ("voice_outbound_ring_timeout_seconds", 0),
        ("voice_hangup_on_stream_end", False),
    ):
        monkeypatch.setattr(settings, attr, default)


# Building an SSL context loads the CA bundle (~0.7 s on Windows). This autouse fixture used to do
# that four times before EVERY test, which dominated the suite's run time; one shared context, built
# once, has the same verification behaviour (tests never make real HTTPS calls).
_SHARED_SSL_CONTEXT = httpx.create_ssl_context()


class FakeRedis:
    """In-process Redis stand-in covering the subset of commands exercised
    by session storage (apps/api/core/sessions.py) and admin's error/queue
    reads — shared across test modules so auth/billing tests don't each
    reimplement it.
    """

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.expiry: dict[str, float] = {}
        self.lists: dict[str, list[str]] = {}
        self.sets: dict[str, set[str]] = {}

    def _expired(self, key: str) -> bool:
        exp = self.expiry.get(key)
        return exp is not None and exp < time.monotonic()

    async def get(self, key: str) -> str | None:
        if self._expired(key):
            self.kv.pop(key, None)
            return None
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.kv[key] = value
        if ex is not None:
            self.expiry[key] = time.monotonic() + ex

    async def delete(self, *keys: str) -> None:
        for key in keys:
            self.kv.pop(key, None)
            self.expiry.pop(key, None)
            self.lists.pop(key, None)
            self.sets.pop(key, None)

    async def sadd(self, key: str, *values: str) -> None:
        self.sets.setdefault(key, set()).update(values)

    async def srem(self, key: str, *values: str) -> None:
        self.sets.get(key, set()).difference_update(values)

    async def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, set()))

    async def lrange(self, key: str, start: int, end: int) -> list[str]:
        return self.lists.get(key, [])

    def pipeline(self, transaction: bool = True) -> "FakePipeline":
        return FakePipeline(self)


class FakePipeline:
    """Queues (method_name, args, kwargs) calls against the owning FakeRedis
    and runs them in order on `execute()` — enough to stand in for
    redis-py's pipeline as an async context manager (see
    core/sessions.py's create_session)."""

    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._queue: list[tuple[str, tuple, dict]] = []

    def __getattr__(self, name: str):
        def _queue_call(*args, **kwargs):
            self._queue.append((name, args, kwargs))
            return self

        return _queue_call

    async def execute(self) -> list:
        results = []
        for name, args, kwargs in self._queue:
            results.append(await getattr(self._redis, name)(*args, **kwargs))
        self._queue.clear()
        return results

    async def __aenter__(self) -> "FakePipeline":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "sqlite+aiosqlite:///:memory:")


@pytest_asyncio.fixture
async def test_engine():
    """Function-scoped engine + fresh schema per test.

    With ``sqlite+aiosqlite:///:memory:`` each new engine gets its own
    isolated in-memory database — perfect test isolation, no fixture
    cross-talk on shared seed data (e.g. the demo Org with a fixed UUID).
    """
    engine = create_async_engine(TEST_DATABASE_URL, echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(test_engine) -> AsyncGenerator[AsyncSession, None]:
    session_factory = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def fake_redis() -> FakeRedis:
    return FakeRedis()


@pytest_asyncio.fixture(autouse=True)
async def _reset_shared_http_clients() -> AsyncGenerator[None, None]:
    """Several channel clients (WhatsApp/Plivo/Twilio/Brevo) each keep one
    module-level ``httpx.AsyncClient`` built at import time, reused across
    every call for connection pooling in production. Pytest-asyncio hands
    every async test its own fresh event loop (function-scoped, the
    default), so a client's connection pool opened under one test's loop
    can outlive that loop — its finalizer then runs during a LATER,
    unrelated test's loop and raises "RuntimeError: Event loop is closed"
    from whatever happens to be running at the time (e.g. flaky failures
    surfacing in test_tools.py with no relation to HTTP at all).

    Rebinding each module's client to a fresh instance before every test,
    and explicitly closing it afterward while its own loop is still open,
    keeps every client's lifetime inside a single test's event loop and
    removes the cross-test GC race entirely.
    """
    from apps.api.channels.email import brevo_client
    from apps.api.channels.voice import plivo_client, twilio_client
    from apps.api.channels.voice.providers.elevenlabs import client as el_agents_client
    from apps.api.channels.whatsapp import client as wa_client

    modules = [brevo_client, plivo_client, twilio_client, wa_client, el_agents_client]
    for mod in modules:
        mod._http = AsyncClient(timeout=10.0, verify=_SHARED_SSL_CONTEXT)
    yield
    for mod in modules:
        try:
            await mod._http.aclose()
        except Exception:  # noqa: BLE001 - best-effort cleanup, never fail a test on it
            pass


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession, fake_redis: FakeRedis, test_engine, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[AsyncClient, None]:
    from apps.api.deps import get_redis_dep
    from apps.api.main import create_app

    app = create_app()

    # /auth/login records last_login_at (and the admin-token bootstrap path
    # persists the default org owner) via its own AsyncSessionLocal() call
    # rather than the request's `db` — same pattern/reasoning as
    # campaign_dialer, follow_up_dispatcher, etc. below — so it needs the
    # same test-engine redirect those already get.
    test_session_factory = async_sessionmaker(bind=test_engine, expire_on_commit=False)
    monkeypatch.setattr(auth_router, "AsyncSessionLocal", test_session_factory)

    # Fire-and-forget Plivo inbound-answer-URL registration
    # (channels/voice/plivo_provisioning.py, triggered by provision_org,
    # update_org, update_org_numbers, and the plivo-credentials settings
    # endpoint) opens its own AsyncSessionLocal() too — redirect it the same
    # way, or it tries to open a real DB connection against whatever
    # DATABASE_URL is configured for this environment, mid-test.
    from apps.api.channels.voice import plivo_provisioning as plivo_provisioning_module

    monkeypatch.setattr(plivo_provisioning_module, "AsyncSessionLocal", test_session_factory)

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    async def override_get_redis() -> AsyncGenerator[FakeRedis, None]:
        yield fake_redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis_dep] = override_get_redis

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture(autouse=True)
def _reset_conversation_config_cache() -> None:
    """The scenario-config caches are module-level and keyed by org/conversation
    id; every test reuses the same ids against a fresh database."""
    from apps.api.core.conversation.config import reset_config_cache

    reset_config_cache()


@pytest.fixture(autouse=True)
def _no_real_db_for_usage_metering(monkeypatch: pytest.MonkeyPatch) -> None:
    """core.usage.record_whatsapp_sent opens its own session via a lazy import of
    apps.api.db.session.AsyncSessionLocal. Never let a test reach the configured
    (real) database through it: fail fast instead - the helper swallows the error."""
    import apps.api.db.session as session_module

    def _blocked(*_a: object, **_k: object) -> None:
        raise RuntimeError("real DB blocked in tests")

    monkeypatch.setattr(session_module, "AsyncSessionLocal", _blocked)


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    """Every test starts with empty rate-limit counters (all tests share one client IP and one process)."""
    from apps.api.rate_limit import limiter

    limiter.reset()
    yield
