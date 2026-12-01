"""ElevenLabs Agents client + provider — request shapes and signature checks (mocked HTTP)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import respx

from apps.api.channels.voice.providers.elevenlabs import client as el
from apps.api.channels.voice.providers.elevenlabs.provider import ElevenLabsAgentsProvider
from apps.api.config import settings

BASE = "https://api.elevenlabs.io/v1"


def _sign(secret: str, body: bytes, ts: int) -> str:
    mac = hmac.new(secret.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v0={mac}"


# --- outbound call --------------------------------------------------------


@respx.mock
async def test_twilio_outbound_call_request_and_response() -> None:
    route = respx.post(f"{BASE}/convai/twilio/outbound-call").mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "message": "ok", "conversation_id": "conv_1", "callSid": "CA1"},
        )
    )
    out = await el.initiate_outbound_call(
        api_key="k",
        agent_id="agent_1",
        agent_phone_number_id="pn_1",
        to_e164="+919999999999",
        dynamic_variables={"org_id": "o1"},
    )
    sent = json.loads(route.calls.last.request.content)
    assert sent == {
        "agent_id": "agent_1",
        "agent_phone_number_id": "pn_1",
        "to_number": "+919999999999",
        "conversation_initiation_client_data": {"dynamic_variables": {"org_id": "o1"}},
    }
    assert route.calls.last.request.headers["xi-api-key"] == "k"
    assert out["conversation_id"] == "conv_1"
    assert out["call_sid"] == "CA1"


@respx.mock
async def test_sip_trunk_outbound_call_uses_sip_path() -> None:
    route = respx.post(f"{BASE}/convai/sip-trunk/outbound-call").mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "message": "ok", "conversation_id": "conv_2", "sip_call_id": "sip_1"},
        )
    )
    out = await el.initiate_outbound_call(
        api_key="k", agent_id="a", agent_phone_number_id="pn", to_e164="+91", telephony="sip_trunk"
    )
    assert route.called
    assert out["call_sid"] == "sip_1"


@respx.mock
async def test_outbound_call_success_false_raises() -> None:
    respx.post(f"{BASE}/convai/twilio/outbound-call").mock(
        return_value=httpx.Response(200, json={"success": False, "message": "number not verified"})
    )
    with pytest.raises(RuntimeError, match="number not verified"):
        await el.initiate_outbound_call(api_key="k", agent_id="a", agent_phone_number_id="pn", to_e164="+91")


@respx.mock
async def test_outbound_call_http_error_raises() -> None:
    respx.post(f"{BASE}/convai/twilio/outbound-call").mock(return_value=httpx.Response(422, json={"detail": []}))
    with pytest.raises(httpx.HTTPStatusError):
        await el.initiate_outbound_call(api_key="k", agent_id="a", agent_phone_number_id="pn", to_e164="+91")


async def test_end_call_reports_unsupported() -> None:
    assert await el.end_call("k", "conv_1") == "unsupported"


# --- tools ----------------------------------------------------------------


@respx.mock
async def test_create_tool_wraps_tool_config() -> None:
    route = respx.post(f"{BASE}/convai/tools").mock(return_value=httpx.Response(200, json={"id": "tool_1"}))
    tool_id = await el.create_tool("k", {"type": "webhook", "name": "capture_lead"})
    assert tool_id == "tool_1"
    assert json.loads(route.calls.last.request.content) == {
        "tool_config": {"type": "webhook", "name": "capture_lead"}
    }


# --- signature ------------------------------------------------------------


def test_signature_valid() -> None:
    body = b'{"type":"post_call_transcription"}'
    ts = int(time.time())
    assert el.verify_webhook_signature("s3cret", body, _sign("s3cret", body, ts))


def test_signature_wrong_secret_or_tampered_body() -> None:
    body = b'{"a":1}'
    ts = int(time.time())
    assert not el.verify_webhook_signature("other", body, _sign("s3cret", body, ts))
    assert not el.verify_webhook_signature("s3cret", b'{"a":2}', _sign("s3cret", body, ts))


def test_signature_expired_timestamp_rejected() -> None:
    body = b"{}"
    old = int(time.time()) - el.WEBHOOK_TOLERANCE_SECS - 5
    assert not el.verify_webhook_signature("s3cret", body, _sign("s3cret", body, old))


@pytest.mark.parametrize("header", ["", "garbage", "sha256=abc", "t=123", "v0=abc"])
def test_signature_malformed_headers_rejected(header: str) -> None:
    assert not el.verify_webhook_signature("s3cret", b"{}", header)


def test_signature_empty_secret_rejected() -> None:
    body = b"{}"
    assert not el.verify_webhook_signature("", body, _sign("", body, int(time.time())))


# --- provider -------------------------------------------------------------


def _org() -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), elevenlabs_api_key_encrypted=None, elevenlabs_agent_id="agent_1")


def test_provider_not_configured_without_phone_number_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_phone_number_id", None)
    assert not ElevenLabsAgentsProvider(org=_org()).is_configured()


@respx.mock
async def test_provider_initiate_call_passes_context_and_returns_conversation_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_phone_number_id", "pn_1")
    monkeypatch.setattr(settings, "elevenlabs_agents_telephony", "twilio")
    route = respx.post(f"{BASE}/convai/twilio/outbound-call").mock(
        return_value=httpx.Response(
            200, json={"success": True, "message": "ok", "conversation_id": "conv_9", "callSid": "CA9"}
        )
    )
    org = _org()
    provider = ElevenLabsAgentsProvider(org=org)
    assert provider.is_configured()

    result = await provider.initiate_call(to_e164="+919000000000", answer_url="unused", org_id=org.id)

    sent = json.loads(route.calls.last.request.content)
    assert sent["agent_id"] == "agent_1"
    assert sent["agent_phone_number_id"] == "pn_1"
    assert sent["conversation_initiation_client_data"]["dynamic_variables"] == {
        "org_id": str(org.id),
        "campaign_target_id": "",
        "customer_phone": "+919000000000",
    }
    assert result.call_id == "conv_9"
    assert result.provider == "elevenlabs_agents"
