from __future__ import annotations

from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice.org_numbers import replace_org_phone_numbers
from apps.api.channels.voice.providers.elevenlabs import onboarding
from apps.api.config import settings
from apps.api.core.crypto import encrypt_secret
from apps.api.db import startup_seed
from apps.api.db.models.org import Org
from apps.api.db.models.voice_agent import VoiceAgent
from apps.api.schemas.org_numbers import OrgPhoneNumberIn


@pytest.fixture(autouse=True)
def _server_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", True)
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", "s")


async def _org(db: AsyncSession, number: bool = True) -> Org:
    org = Org(
        id=uuid4(),
        name="Acme",
        plivo_auth_id="id",
        plivo_auth_token_encrypted=encrypt_secret("token"),
        elevenlabs_api_key_encrypted=encrypt_secret("key"),
    )
    db.add(org)
    await db.flush()
    if number:
        await replace_org_phone_numbers(
            db, org.id, [OrgPhoneNumberIn(provider="plivo", phone_number="+919800000001")]
        )
    await db.commit()
    return org


async def _agents(db: AsyncSession, org: Org) -> list[VoiceAgent]:
    return list((await db.execute(select(VoiceAgent).where(VoiceAgent.org_id == org.id))).scalars())


async def test_success_switches_org_and_rerun_reuses_agent(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict] = []

    async def fake_sync(**kwargs: object) -> str:
        calls.append(kwargs)
        return "agent_1"

    monkeypatch.setattr(onboarding, "sync_agent", fake_sync)
    org = await _org(db_session)

    assert await onboarding.enable_elevenlabs(db_session, org.id) is None
    assert await onboarding.enable_elevenlabs(db_session, org.id) is None

    assert org.voice_agent_provider == "elevenlabs_agents"
    assert org.elevenlabs_telephony == "plivo_stream"
    assert org.elevenlabs_agent_id == "agent_1"
    assert len(await _agents(db_session, org)) == 1
    assert calls[0]["audio_format"] == "ulaw_8000"
    assert calls[1]["external_agent_id"] == "agent_1"


async def test_bad_key_leaves_engine_unchanged(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_sync(**kwargs: object) -> str:
        request = httpx.Request("GET", "https://api.elevenlabs.io")
        raise httpx.HTTPStatusError("no", request=request, response=httpx.Response(401, request=request))

    monkeypatch.setattr(onboarding, "sync_agent", fake_sync)
    org = await _org(db_session)

    error = await onboarding.enable_elevenlabs(db_session, org.id)

    assert error and "rejected the API key" in error
    assert org.voice_agent_provider != "elevenlabs_agents"
    assert (await _agents(db_session, org))[0].sync_status == "failed"


async def test_missing_plivo_number_is_named(db_session: AsyncSession) -> None:
    org = await _org(db_session, number=False)

    error = await onboarding.enable_elevenlabs(db_session, org.id)

    assert error == "Missing a Plivo number"
    assert await _agents(db_session, org) == []


async def test_create_org_with_key_starts_voice_agent(client, monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.routers import auth as auth_module
    from apps.api.tests.test_auth_endpoints import ADMIN_HEADERS

    calls: list[dict] = []

    async def fake_sync(**kwargs: object) -> str:
        calls.append(kwargs)
        return "agent_new"

    monkeypatch.setattr(onboarding, "sync_agent", fake_sync)

    async def fake_sms(*args: object, **kwargs: object) -> tuple[dict, str]:
        return {}, "plivo"

    # No real Plivo requests from the welcome SMS or number registration.
    monkeypatch.setattr(auth_module.voice_failover, "send_sms", fake_sms)
    monkeypatch.setattr(auth_module, "fire_and_forget_register_org_plivo_numbers", lambda org_id: None)

    response = await client.post(
        "/auth/provision-org",
        json={
            "org_name": "Voice Co",
            "email": "voice@acme.com",
            "mobile": "+919876543210",
            "phone_numbers": [{"provider": "plivo", "phone_number": "+919800000002"}],
            "plivo_auth_id": "id",
            "plivo_auth_token": "token",
            "elevenlabs_api_key": "key",
            "voice_script": "Greet and help.",
        },
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 201, response.text
    assert response.json()["voice_setup"] == "ready"
    assert calls[0]["system_prompt"] == "Greet and help."  # the stored fallback is the real script


async def test_owner_agent_is_set_up_once_from_the_env_key(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []
    org = await _org(db_session)

    @asynccontextmanager
    async def session():
        yield db_session

    async def fake_enable(db: AsyncSession, org_id: object) -> None:
        calls.append(org_id)

    monkeypatch.setattr(startup_seed, "AsyncSessionLocal", session)
    monkeypatch.setattr(startup_seed, "enable_elevenlabs", fake_enable)
    monkeypatch.setattr(settings, "default_org_id", str(org.id))
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "env-key")
    monkeypatch.setattr(settings, "plivo_startup_registration", True)
    monkeypatch.setattr(settings, "environment", "test")

    await startup_seed.ensure_owner_voice_agent()
    org.elevenlabs_agent_id = "agent_1"
    await db_session.commit()
    await startup_seed.ensure_owner_voice_agent()

    assert calls == [org.id]


async def test_edit_org_voice_fields_resync_the_agent(client, monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.routers import auth as auth_module
    from apps.api.tests.test_auth_endpoints import ADMIN_HEADERS

    calls: list[dict] = []

    async def fake_sync(**kwargs: object) -> str:
        calls.append(kwargs)
        return "agent_edit"

    async def fake_sms(*args: object, **kwargs: object) -> tuple[dict, str]:
        return {}, "plivo"

    monkeypatch.setattr(onboarding, "sync_agent", fake_sync)
    monkeypatch.setattr(auth_module.voice_failover, "send_sms", fake_sms)
    monkeypatch.setattr(auth_module, "fire_and_forget_register_org_plivo_numbers", lambda org_id: None)

    created = await client.post(
        "/auth/provision-org",
        json={
            "org_name": "Edit Co",
            "email": "edit@acme.com",
            "mobile": "+919876543210",
            "phone_numbers": [{"provider": "plivo", "phone_number": "+919800000003"}],
            "plivo_auth_id": "id",
            "plivo_auth_token": "token",
            "elevenlabs_api_key": "key",
        },
        headers=ADMIN_HEADERS,
    )

    response = await client.patch(
        f"/billing/orgs/{created.json()['org_id']}",
        json={"elevenlabs_voice_id": "v2", "voice_language": "en", "voice_greeting": "Hi", "voice_script": "New."},
        headers=ADMIN_HEADERS,
    )

    assert response.status_code == 200, response.text
    assert response.json()["voice_setup"] == "ready"
    assert (calls[-1]["voice_id"], calls[-1]["language"], calls[-1]["first_message"]) == ("v2", "en", "Hi")
