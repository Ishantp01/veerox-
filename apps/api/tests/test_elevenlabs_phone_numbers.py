"""ElevenLabs Agents — per-org phone number mapping (client, provider, admin routes)."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice.providers.elevenlabs import client as el
from apps.api.channels.voice.providers.elevenlabs.provider import (
    ElevenLabsAgentsProvider,
    resolve_phone_number,
)
from apps.api.config import settings
from apps.api.db.models import Org

BASE = "https://api.elevenlabs.io/v1"
ADMIN_HEADERS = {"X-Admin-Token": settings.admin_token}
ORG_ID = uuid.UUID(settings.default_org_id)

TWILIO_NUMBER = {
    "provider": "twilio",
    "label": "Pilot",
    "phone_number": "+15550001111",
    "phone_number_id": "pn_twilio",
    "assigned_agent": None,
}
SIP_NUMBER = {
    "provider": "sip_trunk",
    "label": "Plivo SIP",
    "phone_number": "+918000000000",
    "phone_number_id": "pn_sip",
    "assigned_agent": {"agent_id": "agent_other", "agent_name": "Other"},
}


@pytest.fixture(autouse=True)
def _platform_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_phone_number_id", None)
    monkeypatch.setattr(settings, "elevenlabs_agents_telephony", "twilio")


# --- client ---------------------------------------------------------------


@respx.mock
async def test_list_phone_numbers_normalises_items() -> None:
    respx.get(f"{BASE}/convai/phone-numbers").mock(return_value=httpx.Response(200, json=[TWILIO_NUMBER, SIP_NUMBER]))
    out = await el.list_phone_numbers("k")
    assert out == [
        {"phone_number_id": "pn_twilio", "phone_number": "+15550001111", "label": "Pilot",
         "provider": "twilio", "assigned_agent_id": None},
        {"phone_number_id": "pn_sip", "phone_number": "+918000000000", "label": "Plivo SIP",
         "provider": "sip_trunk", "assigned_agent_id": "agent_other"},
    ]


@respx.mock
async def test_get_phone_number_404_is_none() -> None:
    respx.get(f"{BASE}/convai/phone-numbers/nope").mock(return_value=httpx.Response(404, json={}))
    assert await el.get_phone_number("k", "nope") is None


@respx.mock
async def test_assign_phone_number_agent_patches_agent_id() -> None:
    route = respx.patch(f"{BASE}/convai/phone-numbers/pn_sip").mock(return_value=httpx.Response(200, json=SIP_NUMBER))
    await el.assign_phone_number_agent("k", "pn_sip", "agent_1")
    assert json.loads(route.calls.last.request.content) == {"agent_id": "agent_1"}


# --- provider -------------------------------------------------------------


def test_org_number_wins_over_platform_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_phone_number_id", "pn_platform")
    org = SimpleNamespace(elevenlabs_phone_number_id="pn_sip", elevenlabs_telephony="sip_trunk")
    assert resolve_phone_number(org) == ("pn_sip", "sip_trunk")
    blank = SimpleNamespace(elevenlabs_phone_number_id=None, elevenlabs_telephony=None)
    assert resolve_phone_number(blank) == ("pn_platform", "twilio")


@respx.mock
async def test_provider_dials_through_org_sip_number() -> None:
    route = respx.post(f"{BASE}/convai/sip-trunk/outbound-call").mock(
        return_value=httpx.Response(200, json={"success": True, "message": "ok", "conversation_id": "c1", "sip_call_id": "s1"})
    )
    org = SimpleNamespace(
        id=uuid.uuid4(), elevenlabs_api_key_encrypted=None, elevenlabs_agent_id="agent_1",
        elevenlabs_phone_number_id="pn_sip", elevenlabs_telephony="sip_trunk",
    )
    result = await ElevenLabsAgentsProvider(org=org).initiate_call(to_e164="+91", answer_url="", org_id=org.id)
    assert json.loads(route.calls.last.request.content)["agent_phone_number_id"] == "pn_sip"
    assert result.call_id == "c1"


# --- admin routes ---------------------------------------------------------


async def _seed_org(db: AsyncSession, **fields) -> Org:
    org = Org(id=ORG_ID, name="Org", **fields)
    db.add(org)
    await db.commit()
    return org


@respx.mock
async def test_get_lists_numbers_and_marks_selection(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session, elevenlabs_phone_number_id="pn_sip", elevenlabs_telephony="sip_trunk")
    respx.get(f"{BASE}/convai/phone-numbers").mock(return_value=httpx.Response(200, json=[TWILIO_NUMBER, SIP_NUMBER]))
    r = await client.get("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is True
    assert body["phone_number_id"] == "pn_sip"
    assert {n["phone_number_id"]: n["selected"] for n in body["numbers"]} == {"pn_twilio": False, "pn_sip": True}


async def test_get_without_key_reports_unconfigured(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", None)
    await _seed_org(db_session)
    r = await client.get("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert r.json()["configured"] is False


@respx.mock
async def test_put_saves_number_and_assigns_synced_agent(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session, elevenlabs_agent_id="agent_1")
    respx.get(f"{BASE}/convai/phone-numbers/pn_sip").mock(return_value=httpx.Response(200, json=SIP_NUMBER))
    assign = respx.patch(f"{BASE}/convai/phone-numbers/pn_sip").mock(return_value=httpx.Response(200, json=SIP_NUMBER))
    respx.get(f"{BASE}/convai/phone-numbers").mock(return_value=httpx.Response(200, json=[SIP_NUMBER]))

    r = await client.put("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS, json={"phone_number_id": "pn_sip"})

    assert r.status_code == 200, r.text
    assert r.json()["telephony"] == "sip_trunk"
    assert json.loads(assign.calls.last.request.content) == {"agent_id": "agent_1"}
    org = await db_session.get(Org, ORG_ID)
    await db_session.refresh(org)
    assert (org.elevenlabs_phone_number_id, org.elevenlabs_telephony) == ("pn_sip", "sip_trunk")


@respx.mock
async def test_put_unknown_number_404(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session)
    respx.get(f"{BASE}/convai/phone-numbers/missing").mock(return_value=httpx.Response(404, json={}))
    r = await client.put("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS, json={"phone_number_id": "missing"})
    assert r.status_code == 404


@respx.mock
async def test_put_rejects_exotel_number(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session)
    respx.get(f"{BASE}/convai/phone-numbers/pn_ex").mock(
        return_value=httpx.Response(200, json={**TWILIO_NUMBER, "provider": "exotel", "phone_number_id": "pn_ex"})
    )
    r = await client.put("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS, json={"phone_number_id": "pn_ex"})
    assert r.status_code == 422


async def test_put_rejects_number_owned_by_another_org(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session)
    db_session.add(Org(id=uuid.uuid4(), name="Other", elevenlabs_phone_number_id="pn_sip"))
    await db_session.commit()
    r = await client.put("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS, json={"phone_number_id": "pn_sip"})
    assert r.status_code == 409


async def test_put_null_clears_selection(client: AsyncClient, db_session: AsyncSession, monkeypatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", None)
    await _seed_org(db_session, elevenlabs_phone_number_id="pn_sip", elevenlabs_telephony="sip_trunk")
    r = await client.put("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS, json={"phone_number_id": None})
    assert r.status_code == 200
    assert r.json()["phone_number_id"] is None


async def test_voice_provider_switch_now_persists(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session)
    r = await client.put(
        "/admin/settings/voice-provider", headers=ADMIN_HEADERS, json={"voice_agent_provider": "elevenlabs_agents"}
    )
    assert r.status_code == 200
    org = await db_session.get(Org, ORG_ID)
    await db_session.refresh(org)
    assert org.voice_agent_provider == "elevenlabs_agents"


@respx.mock
async def test_get_explains_rejected_key(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session)
    respx.get(f"{BASE}/convai/phone-numbers").mock(return_value=httpx.Response(401, json={}))
    r = await client.get("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert "HTTP 401" in r.json()["error"]
    assert "ELEVENLABS_AGENTS_API_KEY" in r.json()["error"]


@respx.mock
async def test_get_shows_elevenlabs_reason(client: AsyncClient, db_session: AsyncSession) -> None:
    await _seed_org(db_session)
    respx.get(f"{BASE}/convai/phone-numbers").mock(
        return_value=httpx.Response(400, json={"detail": {"status": "x", "message": "Workspace is in EU residency"}})
    )
    r = await client.get("/admin/settings/elevenlabs-number", headers=ADMIN_HEADERS)
    assert r.json()["error"] == "ElevenLabs returned HTTP 400 while loading numbers: Workspace is in EU residency."
