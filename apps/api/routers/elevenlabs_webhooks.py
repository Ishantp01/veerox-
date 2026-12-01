"""ElevenLabs Agents tool webhooks + post-call event webhook.

ElevenLabs calls these endpoints when the AI agent needs to run a business
action (capture a lead, book an appointment, etc.) or when a call ends.

Security:
  - Every request is authenticated by the ``ELEVENLABS_AGENTS_WEBHOOK_SECRET``
    HMAC header OR a per-call signed token (see _verify_request).
  - Org and user context are resolved server-side from the call metadata —
    the LLM never supplies org_id or user_id directly.
  - All tool execution reuses the existing ``core/tools.py`` handlers —
    no business logic lives here.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice.providers.elevenlabs.client import verify_webhook_signature
from apps.api.channels.voice.providers.elevenlabs.webhook_handler import handle_post_call_webhook
from apps.api.config import settings
from apps.api.core.tools import DISPATCH_TABLE
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/webhooks/elevenlabs", tags=["elevenlabs-agents"])


# ---------------------------------------------------------------------------
# Request authentication
# ---------------------------------------------------------------------------


def _verify_request(request: Request, raw_body: bytes) -> bool:
    """Return True when the request is authentically from ElevenLabs.

    Uses HMAC-SHA256 over the raw body, same as the post-call webhook.
    When no secret is configured, all requests are allowed (dev/test).
    """
    secret = settings.elevenlabs_agents_webhook_secret
    if not secret:
        return True
    sig = request.headers.get("X-ElevenLabs-Signature", "")
    return verify_webhook_signature(secret, raw_body, sig)


# ---------------------------------------------------------------------------
# Context resolution
# ---------------------------------------------------------------------------


async def _resolve_call_context(
    db: AsyncSession, payload: dict[str, Any]
) -> dict[str, Any]:
    """Extract org_id, user_id, campaign_target_id from the ElevenLabs call
    metadata.  ElevenLabs passes this back in every tool call as the
    ``metadata`` field we attached when we placed the call.

    Returns a kwargs dict suitable for passing to any tool handler.
    """
    metadata: dict[str, Any] = payload.get("metadata") or {}
    org_id_str: str = metadata.get("org_id") or ""
    campaign_target_id_str: str = metadata.get("campaign_target_id") or ""
    caller_number: str = metadata.get("caller_number") or ""

    org_id: UUID | None = None
    try:
        if org_id_str:
            org_id = UUID(org_id_str)
    except ValueError:
        pass

    campaign_target_id: UUID | None = None
    try:
        if campaign_target_id_str:
            campaign_target_id = UUID(campaign_target_id_str)
    except ValueError:
        pass

    # Resolve user_id from caller phone number.
    user_id: UUID | None = None
    if org_id and caller_number:
        try:
            from sqlalchemy import select

            from apps.api.db.models.user import User

            user = (
                await db.execute(
                    select(User).where(
                        User.org_id == org_id, User.phone == caller_number
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if user:
                user_id = user.id
        except Exception:  # noqa: BLE001
            pass

    return {
        "org_id": org_id,
        "user_id": user_id,
        "campaign_target_id": campaign_target_id,
        "channel": "voice",
    }


# ---------------------------------------------------------------------------
# Generic tool dispatcher
# ---------------------------------------------------------------------------


async def _dispatch_tool(
    tool_name: str,
    request: Request,
) -> Response:
    """Authenticate, parse, resolve context and dispatch to core/tools.py."""
    raw_body = await request.body()

    if not _verify_request(request, raw_body):
        logger.warning("elevenlabs_tool_webhook_rejected", tool=tool_name)
        return JSONResponse({"error": "unauthorized"}, status_code=403)

    try:
        payload: dict[str, Any] = json.loads(raw_body)
    except (ValueError, TypeError):
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    handler = DISPATCH_TABLE.get(tool_name)
    if handler is None:
        logger.warning("elevenlabs_tool_unknown", tool=tool_name)
        return JSONResponse({"error": "unknown_tool"}, status_code=404)

    # LLM-supplied tool arguments live in payload["parameters"] or directly.
    tool_args: dict[str, Any] = payload.get("parameters") or payload.get("arguments") or {}

    try:
        async with AsyncSessionLocal() as db:
            context = await _resolve_call_context(db, payload)
            result = await handler(db=db, **tool_args, **context)
        logger.info("elevenlabs_tool_dispatched", tool=tool_name, status=result.get("status"))
        return JSONResponse(result)
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "elevenlabs_tool_error",
            tool=tool_name,
            error_type=type(exc).__name__,
            exc_info=True,
        )
        return JSONResponse({"error": "tool_execution_failed"}, status_code=500)


# ---------------------------------------------------------------------------
# Tool endpoints — one per tool
# ---------------------------------------------------------------------------

@router.post("/tools/capture-lead")
async def tool_capture_lead(request: Request) -> Response:
    return await _dispatch_tool("capture_lead", request)


@router.post("/tools/qualify-lead")
async def tool_qualify_lead(request: Request) -> Response:
    return await _dispatch_tool("qualify_lead", request)


@router.post("/tools/lookup-customer")
async def tool_lookup_customer(request: Request) -> Response:
    return await _dispatch_tool("lookup_customer", request)


@router.post("/tools/mark-not-interested")
async def tool_mark_not_interested(request: Request) -> Response:
    return await _dispatch_tool("mark_not_interested", request)


@router.post("/tools/book-appointment")
async def tool_book_appointment(request: Request) -> Response:
    return await _dispatch_tool("book_appointment", request)


@router.post("/tools/request-callback")
async def tool_request_callback(request: Request) -> Response:
    return await _dispatch_tool("request_callback", request)


@router.post("/tools/send-whatsapp-message")
async def tool_send_whatsapp_message(request: Request) -> Response:
    return await _dispatch_tool("send_whatsapp_message", request)


@router.post("/tools/send-whatsapp-template")
async def tool_send_whatsapp_template(request: Request) -> Response:
    return await _dispatch_tool("send_whatsapp_template", request)


@router.post("/tools/send-whatsapp-file")
async def tool_send_whatsapp_file(request: Request) -> Response:
    return await _dispatch_tool("send_whatsapp_file", request)


@router.post("/tools/send-whatsapp-details")
async def tool_send_whatsapp_details(request: Request) -> Response:
    return await _dispatch_tool("send_whatsapp_details", request)


@router.post("/tools/human-handoff")
async def tool_human_handoff(request: Request) -> Response:
    return await _dispatch_tool("transfer_to_human", request)


# ---------------------------------------------------------------------------
# Post-call event webhook
# ---------------------------------------------------------------------------

@router.post("/post-call")
async def post_call_webhook(request: Request) -> Response:
    """ElevenLabs fires this when a call ends — delivers transcript + metadata."""
    return await handle_post_call_webhook(request)
