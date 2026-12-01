"""ElevenLabs Conversational Agents REST client.

Wraps the ElevenLabs Agents API with explicit timeouts, structured logging
and error normalisation.  Credentials are passed explicitly — no globals.

Endpoints verified against the official docs on 2026-12-01:
  - POST /v1/convai/agents/create, GET/PATCH /v1/convai/agents/{agent_id}
  - POST /v1/convai/tools, PATCH /v1/convai/tools/{tool_id}
  - POST /v1/convai/twilio/outbound-call
  - POST /v1/convai/sip-trunk/outbound-call
  - Post-call webhook header ``ElevenLabs-Signature``

There is no documented API to hang up a live call; the agent ends calls
itself via the ``end_call`` system tool.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any, Literal

import httpx
import structlog

logger = structlog.get_logger(__name__)

_BASE = "https://api.elevenlabs.io/v1"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)

# Shared connection pool — reused across calls, same pattern as plivo_client.py.
_http = httpx.AsyncClient(timeout=_TIMEOUT)

# Post-call webhook signatures older than this are rejected (replay defence).
# Matches the ElevenLabs SDK's construct_event default.
WEBHOOK_TOLERANCE_SECS = 30 * 60

Telephony = Literal["twilio", "sip_trunk"]


def _headers(api_key: str) -> dict[str, str]:
    return {"xi-api-key": api_key, "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# Agent CRUD
# ---------------------------------------------------------------------------


async def create_agent(api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST /v1/convai/agents/create — create a new agent. Response has ``agent_id``."""
    r = await _http.post(
        f"{_BASE}/convai/agents/create",
        headers=_headers(api_key),
        content=json.dumps(payload),
    )
    r.raise_for_status()
    data: dict[str, Any] = r.json()
    logger.info("elevenlabs_agent_created", agent_id=data.get("agent_id"))
    return data


async def get_agent(api_key: str, agent_id: str) -> dict[str, Any]:
    """GET /v1/convai/agents/{agent_id}"""
    r = await _http.get(f"{_BASE}/convai/agents/{agent_id}", headers=_headers(api_key))
    r.raise_for_status()
    return r.json()


async def update_agent(api_key: str, agent_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """PATCH /v1/convai/agents/{agent_id} — partial update. Returns the updated agent dict."""
    r = await _http.patch(
        f"{_BASE}/convai/agents/{agent_id}",
        headers=_headers(api_key),
        content=json.dumps(payload),
    )
    r.raise_for_status()
    data: dict[str, Any] = r.json()
    logger.info("elevenlabs_agent_updated", agent_id=agent_id)
    return data


async def list_agents(api_key: str) -> list[dict[str, Any]]:
    """GET /v1/convai/agents — list all agents in the account."""
    r = await _http.get(f"{_BASE}/convai/agents", headers=_headers(api_key))
    r.raise_for_status()
    return r.json().get("agents", [])


# ---------------------------------------------------------------------------
# Conversations (WebSocket bridge: signed URL to start, transcript after)
# ---------------------------------------------------------------------------


async def get_signed_url(api_key: str, agent_id: str) -> str:
    """GET /v1/convai/conversation/get-signed-url?agent_id= — a one-off wss:// URL for this agent."""
    r = await _http.get(
        f"{_BASE}/convai/conversation/get-signed-url",
        headers=_headers(api_key),
        params={"agent_id": agent_id},
    )
    r.raise_for_status()
    url: str = r.json().get("signed_url") or ""
    if not url:
        raise RuntimeError("ElevenLabs get-signed-url returned no signed_url")
    return url


async def get_conversation(api_key: str, conversation_id: str) -> dict[str, Any] | None:
    """GET /v1/convai/conversations/{id} — the finished conversation, or None on 404."""
    r = await _http.get(
        f"{_BASE}/convai/conversations/{conversation_id}", headers=_headers(api_key)
    )
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


# ---------------------------------------------------------------------------
# Tools (attached to agents via conversation_config.agent.prompt.tool_ids)
# ---------------------------------------------------------------------------


async def create_tool(api_key: str, tool_config: dict[str, Any]) -> str:
    """POST /v1/convai/tools — create a workspace tool. Returns the tool ``id``."""
    r = await _http.post(
        f"{_BASE}/convai/tools",
        headers=_headers(api_key),
        content=json.dumps({"tool_config": tool_config}),
    )
    r.raise_for_status()
    tool_id: str = r.json().get("id") or ""
    if not tool_id:
        raise RuntimeError("ElevenLabs create_tool returned no id")
    logger.info("elevenlabs_tool_created", tool_id=tool_id, name=tool_config.get("name"))
    return tool_id


async def list_tools(api_key: str, search: str | None = None) -> list[dict[str, Any]]:
    """GET /v1/convai/tools — every workspace tool (follows next_cursor pages)."""
    tools: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(50):  # hard stop: 50 pages x 100 tools
        params: dict[str, Any] = {"page_size": 100}
        if search:
            params["search"] = search
        if cursor:
            params["cursor"] = cursor
        r = await _http.get(f"{_BASE}/convai/tools", headers=_headers(api_key), params=params)
        r.raise_for_status()
        data: dict[str, Any] = r.json()
        tools.extend(t for t in data.get("tools") or [] if isinstance(t, dict))
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not cursor:
            break
    return tools


async def update_tool(api_key: str, tool_id: str, tool_config: dict[str, Any]) -> None:
    """PATCH /v1/convai/tools/{tool_id} — replace a tool's config."""
    r = await _http.patch(
        f"{_BASE}/convai/tools/{tool_id}",
        headers=_headers(api_key),
        content=json.dumps({"tool_config": tool_config}),
    )
    r.raise_for_status()
    logger.info("elevenlabs_tool_updated", tool_id=tool_id)


# ---------------------------------------------------------------------------
# Phone numbers (imported in the ElevenLabs dashboard: Twilio or SIP trunk)
# ---------------------------------------------------------------------------


def _normalise_phone_number(item: dict[str, Any]) -> dict[str, Any]:
    assigned = item.get("assigned_agent") or {}
    return {
        "phone_number_id": item.get("phone_number_id") or "",
        "phone_number": item.get("phone_number") or "",
        "label": item.get("label") or "",
        "provider": item.get("provider") or "",
        "assigned_agent_id": assigned.get("agent_id"),
    }


async def list_phone_numbers(api_key: str) -> list[dict[str, Any]]:
    """GET /v1/convai/phone-numbers — top-level JSON array. Returns normalised items."""
    r = await _http.get(f"{_BASE}/convai/phone-numbers", headers=_headers(api_key))
    r.raise_for_status()
    data = r.json()
    items = data if isinstance(data, list) else []
    return [_normalise_phone_number(i) for i in items if isinstance(i, dict)]


async def get_phone_number(api_key: str, phone_number_id: str) -> dict[str, Any] | None:
    """GET /v1/convai/phone-numbers/{id}. Returns the normalised item, or None on 404."""
    r = await _http.get(
        f"{_BASE}/convai/phone-numbers/{phone_number_id}", headers=_headers(api_key)
    )
    if r.status_code in (404, 422):
        return None
    r.raise_for_status()
    return _normalise_phone_number(r.json())


async def assign_phone_number_agent(api_key: str, phone_number_id: str, agent_id: str) -> None:
    """PATCH /v1/convai/phone-numbers/{id} {agent_id} — inbound calls to this number reach the agent."""
    r = await _http.patch(
        f"{_BASE}/convai/phone-numbers/{phone_number_id}",
        headers=_headers(api_key),
        content=json.dumps({"agent_id": agent_id}),
    )
    r.raise_for_status()
    logger.info(
        "elevenlabs_phone_number_assigned", phone_number_id=phone_number_id, agent_id=agent_id
    )


# ---------------------------------------------------------------------------
# Outbound call initiation
# ---------------------------------------------------------------------------


async def initiate_outbound_call(
    api_key: str,
    agent_id: str,
    agent_phone_number_id: str,
    to_e164: str,
    telephony: Telephony = "twilio",
    dynamic_variables: dict[str, Any] | None = None,
    ringing_timeout_secs: int | None = None,
) -> dict[str, Any]:
    """Place an outbound call through an ElevenLabs-managed phone number.

    - Twilio:    POST /v1/convai/twilio/outbound-call   → {success, message, conversation_id, callSid}
    - SIP trunk: POST /v1/convai/sip-trunk/outbound-call → {success, message, conversation_id, sip_call_id}

    ``agent_phone_number_id`` is the ID ElevenLabs assigned when the number was
    imported into the workspace (not the E.164 number itself).

    ``dynamic_variables`` reach the agent and its tools as ``{{name}}`` and come
    back on the post-call webhook under
    ``data.conversation_initiation_client_data.dynamic_variables``.

    Returns a normalised dict: ``conversation_id``, ``call_sid`` (Twilio CallSid
    or SIP Call-ID), ``raw``.
    Raises ``httpx.HTTPStatusError`` on non-2xx, ``RuntimeError`` when
    ElevenLabs answers 200 with ``success: false``.
    """
    path = "twilio/outbound-call" if telephony == "twilio" else "sip-trunk/outbound-call"
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "agent_phone_number_id": agent_phone_number_id,
        "to_number": to_e164,
    }
    if dynamic_variables:
        payload["conversation_initiation_client_data"] = {"dynamic_variables": dynamic_variables}
    if ringing_timeout_secs:
        payload["telephony_call_config"] = {"ringing_timeout_secs": ringing_timeout_secs}

    r = await _http.post(
        f"{_BASE}/convai/{path}",
        headers=_headers(api_key),
        content=json.dumps(payload),
    )
    try:
        r.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "elevenlabs_initiate_call_failed",
            agent_id=agent_id,
            telephony=telephony,
            status=exc.response.status_code,
        )
        raise
    data: dict[str, Any] = r.json()
    if not data.get("success", False):
        logger.warning(
            "elevenlabs_initiate_call_rejected",
            agent_id=agent_id,
            telephony=telephony,
            message=data.get("message"),
        )
        raise RuntimeError(f"ElevenLabs refused the call: {data.get('message')}")

    call_sid = data.get("callSid") or data.get("sip_call_id")
    logger.info(
        "elevenlabs_call_initiated",
        conversation_id=data.get("conversation_id"),
        call_sid=call_sid,
        telephony=telephony,
    )
    return {"conversation_id": data.get("conversation_id"), "call_sid": call_sid, "raw": data}


async def end_call(api_key: str, call_id: str) -> str:
    """ElevenLabs has no documented hang-up endpoint for agent calls.

    The agent ends calls itself via the ``end_call`` system tool. Returns
    ``"unsupported"`` so callers know nothing was done. Never raises.
    """
    logger.info("elevenlabs_end_call_unsupported", call_id=call_id)
    return "unsupported"


# ---------------------------------------------------------------------------
# Webhook signature verification
# ---------------------------------------------------------------------------


def verify_webhook_signature(
    secret: str,
    raw_body: bytes,
    signature_header: str,
    now: float | None = None,
    tolerance_secs: int = WEBHOOK_TOLERANCE_SECS,
) -> bool:
    """Verify an ElevenLabs post-call webhook signature.

    Header ``ElevenLabs-Signature: t=<unix_ts>,v0=<hex>`` where
    ``hex = HMAC_SHA256(secret, f"{t}.{raw_body}")`` — the scheme the official
    SDK's ``construct_event`` checks. Rejects timestamps older than
    ``tolerance_secs``. Returns False (never raises) on any problem.
    """
    if not secret or not signature_header:
        return False
    try:
        parts = dict(p.split("=", 1) for p in signature_header.split(",") if "=" in p)
        timestamp = parts.get("t", "").strip()
        sent = parts.get("v0", "").strip()
        if not timestamp or not sent:
            return False
        current = time.time() if now is None else now
        if current - int(timestamp) > tolerance_secs:
            return False
        signed = f"{timestamp}.".encode() + raw_body
        expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sent)
    except Exception:  # noqa: BLE001
        return False
