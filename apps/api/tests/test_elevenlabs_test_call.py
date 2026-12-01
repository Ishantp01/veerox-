"""POST /admin/voice-agents/{id}/test-call — dial one number with a specific synced agent."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.config import settings
from apps.api.db.models import Org
from apps.api.db.models.voice_agent import VoiceAgent

BASE = "https://api.elevenlabs.io/v1"
ADMIN_HEADERS = {"X-Admin-Token": settings.admin_token}
ORG_ID = uuid.UUID(settings.default_org_id)


@pytest.fixture(autouse=True)
def _configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", True)
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", "m")
    monkeypatch.setattr(settings, "elevenlabs_agents_phone_number_id", None)


async def _seed(
    db: AsyncSession, *, synced: bool = True, number: str | None = "pn_1", org_id=ORG_ID
) -> VoiceAgent:
    if await db.get(Org, org_id) is None:
        db.add(
            Org(
                id=org_id,
                name="Org",
                elevenlabs_agent_id="agent_default",
                elevenlabs_phone_number_id=number,
                elevenlabs_telephony="twilio",
            )
        )
    agent = VoiceAgent(
        org_id=org_id,
        name="Pilot agent",
        external_agent_id="agent_specific" if synced else None,
        sync_status="synced" if synced else "pending",
    )
    db.add(agent)
    await db.commit()
    return agent


def _url(agent: VoiceAgent) -> str:
    return f"/admin/voice-agents/{agent.id}/test-call"


@respx.mock
async def test_dials_with_this_agent_not_org_default(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    agent = await _seed(db_session)
    route = respx.post(f"{BASE}/convai/twilio/outbound-call").mock(
        return_value=httpx.Response(
            200, json={"success": True, "conversation_id": "conv_t", "callSid": "CA1"}
        )
    )
    r = await client.post(_url(agent), headers=ADMIN_HEADERS, json={"to_phone": "9876543210"})
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "queued", "conversation_id": "conv_t", "call_sid": "CA1"}
    sent = json.loads(route.calls.last.request.content)
    assert sent["agent_id"] == "agent_specific"
    assert sent["agent_phone_number_id"] == "pn_1"
    assert sent["to_number"].lstrip("+") == "919876543210"  # org country code applied
    variables = sent["conversation_initiation_client_data"]["dynamic_variables"]
    assert variables["org_id"] == str(ORG_ID)
    assert variables["secret__veerox_tool_token"]


async def test_unsynced_agent_refused(client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _seed(db_session, synced=False)
    r = await client.post(_url(agent), headers=ADMIN_HEADERS, json={"to_phone": "9876543210"})
    assert r.status_code == 409


async def test_kill_switch_refuses(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = await _seed(db_session)
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", False)
    r = await client.post(_url(agent), headers=ADMIN_HEADERS, json={"to_phone": "9876543210"})
    assert r.status_code == 503


async def test_missing_number_named(client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _seed(db_session, number=None)
    r = await client.post(_url(agent), headers=ADMIN_HEADERS, json={"to_phone": "9876543210"})
    assert r.status_code == 503
    assert "calling number" in r.json()["detail"]


async def test_invalid_phone_rejected(client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _seed(db_session)
    r = await client.post(_url(agent), headers=ADMIN_HEADERS, json={"to_phone": "98765"})
    assert r.status_code == 422


async def test_other_orgs_agent_not_found(client: AsyncClient, db_session: AsyncSession) -> None:
    other = uuid.uuid4()
    await _seed(db_session)
    foreign = await _seed(db_session, org_id=other)
    r = await client.post(_url(foreign), headers=ADMIN_HEADERS, json={"to_phone": "9876543210"})
    assert r.status_code == 404


@respx.mock
async def test_elevenlabs_refusal_surfaced(client: AsyncClient, db_session: AsyncSession) -> None:
    agent = await _seed(db_session)
    respx.post(f"{BASE}/convai/twilio/outbound-call").mock(
        return_value=httpx.Response(200, json={"success": False, "message": "Number not verified"})
    )
    r = await client.post(_url(agent), headers=ADMIN_HEADERS, json={"to_phone": "9876543210"})
    assert r.status_code == 502
    assert "Number not verified" in r.json()["detail"]
