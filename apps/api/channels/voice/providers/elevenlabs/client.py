"""ElevenLabs Conversational Agents REST client.

Wraps the ElevenLabs Agents API with explicit timeouts, structured logging
and error normalisation.  Credentials are passed explicitly — no globals.

Reference: https://elevenlabs.io/docs/api-reference/agents

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import structlog

logger = structlog.get_logger(__name__)

_BASE = "https://api.elevenlabs.io/v1"
_TIMEOUT = httpx.Timeout(10.0, connect=5.0)

# Shared connection pool — reused across calls, same pattern as plivo_client.py.
_http = httpx.AsyncClient(timeout=_TIMEOUT)


def _headers(api_key: str) -> dict[str, str]:
    return {"xi-api-key": api_key, "Content-Type": "application/json"}


# ---------------------------------------------------------------------------
# Agent CRUD
# ---------------------------------------------------------------------------


async def create_agent(api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST /v1/convai/agents/create — create a new agent. Returns the agent dict."""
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
# Outbound call initiation
# ---------------------------------------------------------------------------


async def initiate_outbound_call(
    api_key: str,
    agent_id: str,
    to_e164: str,
    from_number: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """POST /v1/convai/agents/{agent_id}/call — place an outbound call.

    Returns the raw response which should contain a ``call_id``.
    Raises ``httpx.HTTPStatusError`` on a non-2xx response.

    NOTE: exact payload shape should be verified against live ElevenLabs
    account before trusting in production.
    """
    payload: dict[str, Any] = {"to_number": to_e164}
    if from_number:
        payload["from_number"] = from_number
    if metadata:
        payload["metadata"] = metadata

    r = await _http.post(
        f"{_BASE}/convai/agents/{agent_id}/call",
        headers=_headers(api_key),
        content=json.dumps(payload),
    )
    try:
        r.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.warning(
            "elevenlabs_initiate_call_failed",
            to=to_e164,
            agent_id=agent_id,
            status=exc.response.status_code,
        )
        raise
    data: dict[str, Any] = r.json()
    logger.info("elevenlabs_call_initiated", to=to_e164, call_id=data.get("call_id"))
    return data


async def end_call(api_key: str, call_id: str) -> str:
    """DELETE /v1/convai/calls/{call_id} — hang up a live call.

    Returns ``"ok"``, ``"already_ended"`` or ``"failed"``.  Never raises.
    """
    try:
        r = await _http.delete(
            f"{_BASE}/convai/calls/{call_id}",
            headers=_headers(api_key),
        )
        if r.status_code in (404, 410):
            return "already_ended"
        r.raise_for_status()
        logger.info("elevenlabs_call_ended", call_id=call_id)
        return "ok"
    except httpx.HTTPError as exc:
        logger.warning(
            "elevenlabs_end_call_failed",
            call_id=call_id,
            error_type=type(exc).__name__,
        )
        return "failed"


# ---------------------------------------------------------------------------
# Webhook signature verification
# ---------------------------------------------------------------------------


def verify_webhook_signature(
    secret: str,
    raw_body: bytes,
    signature_header: str,
) -> bool:
    """Verify an ElevenLabs webhook HMAC-SHA256 signature.

    ElevenLabs sends ``X-ElevenLabs-Signature: sha256=<hex>`` on every
    post-call webhook.  Returns True when valid.

    NOTE: exact header name and format must be confirmed against live
    ElevenLabs webhooks before relying on this in production.
    """
    try:
        expected = hmac.new(
            secret.encode(), raw_body, hashlib.sha256
        ).hexdigest()
        sent = signature_header.removeprefix("sha256=")
        return hmac.compare_digest(expected, sent)
    except Exception:  # noqa: BLE001
        return False
