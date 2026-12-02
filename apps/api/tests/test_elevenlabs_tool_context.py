"""ElevenLabs tool webhooks — server-side call context (tenant, customer, campaign target)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from apps.api.channels.voice.providers.elevenlabs import agent_manager
from apps.api.channels.voice.providers.elevenlabs.tool_registry import (
    CONTEXT_FIELDS,
    TOOL_TOKEN_HEADER,
    tool_token,
    context_body_properties,
    split_payload,
)
from apps.api.config import settings
from apps.api.core.tools import DISPATCH_TABLE
from apps.api.db.models import Org, User
from apps.api.db.models.conversation import Conversation
from apps.api.routers import elevenlabs_webhooks

ORG_A = uuid.uuid4()
ORG_B = uuid.uuid4()
URL = "/webhooks/elevenlabs/tools/lookup-customer"


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch, test_engine) -> list[dict[str, Any]]:
    """Route the webhook's own sessions to the test DB and record handler kwargs."""
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", "master-secret")
    monkeypatch.setattr(
        elevenlabs_webhooks,
        "AsyncSessionLocal",
        async_sessionmaker(bind=test_engine, expire_on_commit=False),
    )
    seen: list[dict[str, Any]] = []

    async def fake_handler(db, **kwargs):
        seen.append(kwargs)
        return {"status": "found"}

    monkeypatch.setitem(DISPATCH_TABLE, "lookup_customer", fake_handler)
    return seen


@pytest.fixture
async def orgs(db_session: AsyncSession) -> None:
    db_session.add_all(
        [
            Org(id=ORG_A, name="A", elevenlabs_agent_id="agent_a"),
            Org(id=ORG_B, name="B", elevenlabs_agent_id="agent_b"),
        ]
    )
    await db_session.commit()


_AGENT_ORG = {"agent_a": ORG_A, "agent_b": ORG_B}


async def _post(client: AsyncClient, url: str, json: dict[str, Any], token: str | None = None):
    """POST with the per-org tool token ElevenLabs would send for this body's agent."""
    if token is None:
        token = tool_token(_AGENT_ORG.get(json.get("agent_id", ""), ORG_A)) or ""
    return await client.post(url, json=json, headers={TOOL_TOKEN_HEADER: token})


def _body(**overrides: str) -> dict[str, Any]:
    body: dict[str, Any] = {field: "" for field in CONTEXT_FIELDS}
    body.update({"agent_id": "agent_a", "el_conversation_id": "conv_1", "phone": "+919811111111"})
    body.update(overrides)
    return body


# --- unit -----------------------------------------------------------------


def test_context_properties_are_filled_by_dynamic_variables() -> None:
    props = context_body_properties()
    assert props["agent_id"]["dynamic_variable"] == "system__agent_id"
    assert props["org_id"]["dynamic_variable"] == "org_id"
    assert set(props) == set(CONTEXT_FIELDS)


def test_split_payload_strips_context_and_reserved_kwargs() -> None:
    ctx, args = split_payload(
        {"agent_id": " a ", "org_id": "x", "user_id": "evil", "channel": "x", "phone": "1"}
    )
    assert ctx["agent_id"] == "a"
    assert args == {"phone": "1"}


def test_agent_payload_declares_placeholders() -> None:
    payload = agent_manager._build_agent_payload("n", "p", None, None)
    placeholders = payload["conversation_config"]["agent"]["dynamic_variables"][
        "dynamic_variable_placeholders"
    ]
    assert placeholders == {"org_id": "", "campaign_target_id": "", "customer_phone": ""}


# --- webhook --------------------------------------------------------------


async def test_outbound_resolves_org_from_agent_and_customer_from_dynamic_var(
    client: AsyncClient, orgs: None, calls: list, db_session: AsyncSession
) -> None:
    r = await _post(
        client,
        URL,
        json=_body(org_id=str(ORG_A), customer_phone="+919800000001", caller_id="+15550000000"),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"status": "found"}
    kwargs = calls[0]
    assert kwargs["org_id"] == ORG_A
    assert kwargs["channel"] == "voice"
    assert kwargs["phone"] == "+919811111111"  # model argument passes through
    user = (await db_session.execute(select(User).where(User.id == kwargs["user_id"]))).scalar_one()
    assert (user.org_id, user.phone.lstrip("+")) == (ORG_A, "919800000001")


async def test_inbound_uses_caller_id(
    client: AsyncClient, orgs: None, calls: list, db_session: AsyncSession
) -> None:
    r = await _post(client, URL, json=_body(agent_id="agent_b", caller_id="+919822222222"))
    assert r.status_code == 200
    user = (
        await db_session.execute(select(User).where(User.id == calls[0]["user_id"]))
    ).scalar_one()
    assert (user.org_id, user.phone.lstrip("+")) == (ORG_B, "919822222222")


async def test_model_cannot_override_tenant(client: AsyncClient, orgs: None, calls: list) -> None:
    body = _body(caller_id="+919833333333")
    body["user_id"] = str(uuid.uuid4())
    body["channel"] = "whatsapp"
    r = await _post(client, URL, json=body)
    assert r.status_code == 200
    assert calls[0]["org_id"] == ORG_A and calls[0]["channel"] == "voice"
    assert calls[0]["user_id"] != uuid.UUID(body["user_id"])


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"agent_id": ""}, "missing_agent_id"),
        ({"agent_id": "agent_unknown"}, "unknown_agent"),
        ({"org_id": str(ORG_B)}, "org_mismatch"),
    ],
)
async def test_untrusted_context_rejected(
    client: AsyncClient, orgs: None, calls: list, overrides: dict, reason: str
) -> None:
    r = await _post(client, URL, json=_body(**overrides))
    assert r.status_code == 403
    assert r.json()["reason"] == reason
    assert calls == []


async def test_foreign_campaign_target_dropped(
    client: AsyncClient, orgs: None, calls: list
) -> None:
    r = await _post(client, URL, json=_body(campaign_target_id=str(uuid.uuid4())))
    assert r.status_code == 200
    assert calls[0]["campaign_target_id"] is None


async def test_handler_exception_returns_recoverable_error(
    client: AsyncClient, orgs: None, calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(db, **kwargs):
        raise TypeError("missing arg")

    monkeypatch.setitem(DISPATCH_TABLE, "lookup_customer", boom)
    r = await _post(client, URL, json=_body())
    assert r.status_code == 200
    assert r.json() == {"status": "error", "reason": "tool_execution_failed:TypeError"}


async def test_transfer_to_human_alias_route(
    client: AsyncClient, orgs: None, calls: list, monkeypatch
) -> None:
    seen: list = []

    async def fake(db, **kwargs):
        seen.append(kwargs)
        return {"status": "notified"}

    monkeypatch.setitem(DISPATCH_TABLE, "transfer_to_human", fake)
    r = await _post(
        client, "/webhooks/elevenlabs/tools/transfer-to-human", json=_body(reason="wants human")
    )
    assert r.status_code == 200
    assert seen[0]["reason"] == "wants human"


# --- auth -----------------------------------------------------------------


async def test_missing_or_wrong_token_rejected_before_any_write(
    client: AsyncClient, orgs: None, calls: list, db_session: AsyncSession
) -> None:
    for token in ("", "deadbeef", tool_token(ORG_B)):  # ORG_B's token can't act for agent_a
        r = await _post(client, URL, json=_body(caller_id="+919844444444"), token=token)
        assert r.status_code == 403
        assert r.json()["reason"] == "bad_token"
    assert calls == []
    users = (await db_session.execute(select(User).where(User.org_id == ORG_A))).scalars().all()
    assert users == []  # no customer row created by unauthenticated calls


async def test_no_master_secret_fails_closed(
    client: AsyncClient, orgs: None, calls: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = tool_token(ORG_A)
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", None)
    r = await _post(client, URL, json=_body(), token=token)
    assert r.status_code == 503
    assert calls == []


def test_tokens_differ_per_org(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", "m")
    assert tool_token(ORG_A) != tool_token(ORG_B)
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", None)
    assert tool_token(ORG_A) is None


async def test_consent_is_refused_unless_the_org_asks_for_it_and_handoff_gets_the_conversation(
    client: AsyncClient, orgs: None, calls: list, db_session: AsyncSession
) -> None:
    user = User(org_id=ORG_A, phone="+919800000001")
    db_session.add(user)
    await db_session.flush()
    conversation = Conversation(
        org_id=ORG_A, user_id=user.id, channel="voice", external_conversation_id="conv_live"
    )
    db_session.add(conversation)
    await db_session.commit()
    body = _body(customer_phone="+919800000001", el_conversation_id="conv_live")

    await _post(client, URL, json=body)
    assert calls[-1]["conversation_id"] == conversation.id

    url = "/webhooks/elevenlabs/tools/recording-consent"
    r = await _post(client, url, json={**body, "granted": True})
    assert r.json()["reason"] == "consent_not_requested_for_this_call"

    org = await db_session.get(Org, ORG_A)
    org.voice_compliance = {"recording_mode": "consent"}
    await db_session.commit()
    r = await _post(client, url, json={**body, "granted": False})
    assert r.json() == {"status": "ok", "recording": "not_recording"}
    await db_session.refresh(conversation)
    assert conversation.tags == ["recording:declined"]
