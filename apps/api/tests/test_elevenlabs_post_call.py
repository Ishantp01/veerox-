"""ElevenLabs post-call webhook — real payload shape, persistence, ack policy."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.channels.voice.providers.elevenlabs import webhook_handler
from apps.api.config import settings
from apps.api.db.models import CallCampaign, CampaignTarget, Conversation, Lead, Message, Org, User

SECRET = "whsec_test"
URL = "/webhooks/elevenlabs/post-call"
ORG_A = uuid.uuid4()
START = 1_764_576_000  # 2025-12-01T08:00:00Z


@pytest.fixture(autouse=True)
def _wired(monkeypatch: pytest.MonkeyPatch, test_engine) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_webhook_secret", SECRET)
    monkeypatch.setattr(
        webhook_handler,
        "AsyncSessionLocal",
        async_sessionmaker(bind=test_engine, expire_on_commit=False),
    )


@pytest.fixture
async def org(db_session: AsyncSession) -> None:
    db_session.add(Org(id=ORG_A, name="A", elevenlabs_agent_id="agent_a"))
    await db_session.commit()


def _event(**data_overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "agent_id": "agent_a",
        "conversation_id": "conv_123",
        "status": "done",
        "transcript": [
            {
                "role": "agent",
                "message": "Namaste, main Veerox se bol rahi hoon.",
                "time_in_call_secs": 0,
            },
            {"role": "user", "message": "Haan boliye.", "time_in_call_secs": 3},
            {
                "role": "agent",
                "message": None,
                "tool_calls": [{"tool_name": "capture_lead"}],
                "time_in_call_secs": 5,
            },
            {"role": "agent", "message": "Dhanyavaad!", "time_in_call_secs": 9},
        ],
        "metadata": {"start_time_unix_secs": START, "call_duration_secs": 42},
        "analysis": {
            "call_successful": "success",
            "transcript_summary": "Customer was interested.",
        },
        "conversation_initiation_client_data": {
            "dynamic_variables": {
                "org_id": str(ORG_A),
                "customer_phone": "+919800000001",
                "campaign_target_id": "",
            }
        },
    }
    data.update(data_overrides)
    return {"type": "post_call_transcription", "event_timestamp": START + 60, "data": data}


async def _post(client: AsyncClient, event: dict[str, Any], secret: str = SECRET):
    body = json.dumps(event).encode()
    ts = int(time.time())
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return await client.post(
        URL,
        content=body,
        headers={"ElevenLabs-Signature": f"t={ts},v0={mac}", "Content-Type": "application/json"},
    )


async def _conversations(db: AsyncSession) -> list[Conversation]:
    db.expire_all()
    return list((await db.execute(select(Conversation))).scalars().all())


async def test_outbound_call_saved_with_user_lead_and_ordered_messages(
    client: AsyncClient, org: None, db_session: AsyncSession
) -> None:
    r = await _post(client, _event())
    assert r.status_code == 200

    [conv] = await _conversations(db_session)
    assert conv.org_id == ORG_A
    assert conv.channel == "voice"
    assert conv.voice_agent_provider == "elevenlabs_agents"
    assert conv.external_conversation_id == "conv_123"
    assert conv.recording_duration_secs == 42
    assert conv.summary == "Customer was interested."
    assert (conv.ended_at - conv.started_at).total_seconds() == 42

    user = await db_session.get(User, conv.user_id)
    assert user.phone.lstrip("+") == "919800000001"
    lead = (await db_session.execute(select(Lead).where(Lead.user_id == user.id))).scalar_one()
    assert lead.org_id == ORG_A

    msgs = (
        (
            await db_session.execute(
                select(Message)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.created_at)
            )
        )
        .scalars()
        .all()
    )
    assert [(m.role, m.content) for m in msgs] == [
        ("assistant", "Namaste, main Veerox se bol rahi hoon."),
        ("user", "Haan boliye."),
        ("assistant", "Dhanyavaad!"),
    ]
    assert all(m.org_id == ORG_A and m.user_id == user.id and m.channel == "voice" for m in msgs)


async def test_inbound_uses_external_number(
    client: AsyncClient, org: None, db_session: AsyncSession
) -> None:
    event = _event(
        conversation_initiation_client_data={"dynamic_variables": {}},
        metadata={
            "start_time_unix_secs": START,
            "call_duration_secs": 10,
            "phone_call": {"direction": "inbound", "external_number": "+919822222222"},
        },
    )
    assert (await _post(client, event)).status_code == 200
    [conv] = await _conversations(db_session)
    user = await db_session.get(User, conv.user_id)
    assert user.phone.lstrip("+") == "919822222222"


async def test_duplicate_delivery_saved_once(
    client: AsyncClient, org: None, db_session: AsyncSession
) -> None:
    assert (await _post(client, _event())).status_code == 200
    assert (await _post(client, _event())).status_code == 200
    assert len(await _conversations(db_session)) == 1


async def test_campaign_target_linked(
    client: AsyncClient, org: None, db_session: AsyncSession
) -> None:
    campaign = CallCampaign(org_id=ORG_A, name="C", criteria="x")
    db_session.add(campaign)
    await db_session.flush()
    target = CampaignTarget(campaign_id=campaign.id, org_id=ORG_A, phone="+919800000001")
    db_session.add(target)
    await db_session.commit()

    event = _event()
    event["data"]["conversation_initiation_client_data"]["dynamic_variables"][
        "campaign_target_id"
    ] = str(target.id)
    assert (await _post(client, event)).status_code == 200

    [conv] = await _conversations(db_session)
    await db_session.refresh(target)
    assert target.conversation_id == conv.id
    assert target.external_call_id == "conv_123"


@pytest.mark.parametrize(
    "overrides",
    [
        {"agent_id": "agent_unknown"},
        {
            "conversation_initiation_client_data": {
                "dynamic_variables": {"org_id": str(uuid.uuid4())}
            }
        },
        {
            "conversation_initiation_client_data": {"dynamic_variables": {}},
            "metadata": {},
        },  # no number
    ],
)
async def test_unmappable_acked_but_not_saved(
    client: AsyncClient, org: None, db_session: AsyncSession, overrides: dict
) -> None:
    assert (await _post(client, _event(**overrides))).status_code == 200
    assert await _conversations(db_session) == []


async def test_transient_failure_returns_500_for_retry(
    client: AsyncClient, org: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(data):
        raise RuntimeError("db down")

    monkeypatch.setattr(webhook_handler, "persist_transcription", boom)
    assert (await _post(client, _event())).status_code == 500


@pytest.mark.parametrize(
    "event_type", ["call_initiation_failure", "post_call_audio", "something_new"]
)
async def test_other_event_types_acked(
    client: AsyncClient, org: None, db_session: AsyncSession, event_type: str
) -> None:
    event = _event()
    event["type"] = event_type
    assert (await _post(client, event)).status_code == 200
    assert await _conversations(db_session) == []


async def test_bad_signature_and_bad_shape(client: AsyncClient, org: None) -> None:
    assert (await _post(client, _event(), secret="wrong")).status_code == 403
    assert (await _post(client, {"type": "post_call_transcription"})).status_code == 400
    assert (await _post(client, {"type": "post_call_transcription", "data": {}})).status_code == 400


async def test_campaign_call_linked_at_connect_then_filled_once(
    client: AsyncClient, org: None, db_session: AsyncSession
) -> None:
    campaign = CallCampaign(org_id=ORG_A, name="C", criteria="x")
    db_session.add(campaign)
    await db_session.flush()
    target = CampaignTarget(campaign_id=campaign.id, org_id=ORG_A, phone="+919800000001")
    db_session.add(target)
    await db_session.commit()

    conversation_id, user_id = await webhook_handler.open_call_conversation(
        ORG_A, "+919800000001", "conv_123", "plivo-uuid", target.id
    )
    said = await webhook_handler.save_live_line(ORG_A, conversation_id, user_id, "assistant", "Namaste ji")
    await webhook_handler.correct_live_line(ORG_A, user_id, said, "Namaste")
    live = (await db_session.execute(select(Message.content))).scalars().all()
    assert live == ["Namaste"]  # visible while the call is still running
    await db_session.refresh(target)
    linked = target.conversation_id
    assert linked is not None  # answered, so the hangup webhook won't redial

    event = _event()
    event["data"]["conversation_initiation_client_data"]["dynamic_variables"]["campaign_target_id"] = str(
        target.id
    )
    assert (await _post(client, event)).status_code == 200
    assert (await _post(client, event)).status_code == 200

    [conv] = await _conversations(db_session)
    assert conv.id == linked
    assert conv.plivo_call_uuid == "plivo-uuid"
    assert conv.summary == "Customer was interested."
    messages = (await db_session.execute(select(Message).where(Message.conversation_id == conv.id))).scalars().all()
    assert len(messages) == 3
