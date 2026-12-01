"""ElevenLabs Agents tool webhooks + post-call event webhook.

ElevenLabs calls these endpoints when the AI agent needs to run a business
action (capture a lead, book an appointment, etc.) or when a call ends.

Security:
  - Requests are authenticated in ``_verify_request``.
  - Tenant and customer are resolved server-side from call context that
    ElevenLabs injects from dynamic variables (see
    ``providers/elevenlabs/tool_registry.py``): the org comes from the
    agent_id → ``Org.elevenlabs_agent_id`` mapping, never from model output.
    Unknown agents and mismatched org_id are rejected (fail closed).
  - All tool execution reuses the existing ``core/tools.py`` handlers —
    no business logic lives here.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from uuid import UUID

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice.providers.elevenlabs.client import verify_webhook_signature
from apps.api.channels.voice.providers.elevenlabs.tool_registry import split_payload
from apps.api.channels.voice.providers.elevenlabs.webhook_handler import handle_post_call_webhook
from apps.api.config import settings
from apps.api.core.tools import DISPATCH_TABLE, _get_or_create_user_by_phone
from apps.api.db.models.campaign_target import CampaignTarget
from apps.api.db.models.org import Org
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
    sig = request.headers.get("ElevenLabs-Signature", "")
    return verify_webhook_signature(secret, raw_body, sig)


# ---------------------------------------------------------------------------
# Context resolution
# ---------------------------------------------------------------------------


class CallContextError(Exception):
    """The request's call context doesn't map to a tenant we trust."""


@dataclass
class CallContext:
    org_id: UUID
    user_id: UUID | None
    campaign_target_id: UUID | None
    customer_phone: str | None
    direction: str  # "outbound" | "inbound"
    el_conversation_id: str


def _parse_uuid(value: str) -> UUID | None:
    try:
        return UUID(value) if value else None
    except ValueError:
        return None


async def _resolve_call_context(db: AsyncSession, context: dict[str, str]) -> CallContext:
    """Map ElevenLabs-injected call context to a Veerox tenant + customer.

    - Org: the one whose ``elevenlabs_agent_id`` is the calling agent. An
      ``org_id`` dynamic variable (outbound calls) must agree with it.
    - Customer phone: ``customer_phone`` (our outbound variable), else the
      inbound caller's number.
    - Campaign target: kept only if it belongs to that org.
    """
    agent_id = context["agent_id"]
    if not agent_id:
        raise CallContextError("missing_agent_id")
    org_ids = (
        await db.execute(select(Org.id).where(Org.elevenlabs_agent_id == agent_id).limit(2))
    ).scalars().all()
    if len(org_ids) != 1:
        raise CallContextError("unknown_agent" if not org_ids else "ambiguous_agent")
    org_id = org_ids[0]

    claimed_org = context["org_id"]
    if claimed_org and _parse_uuid(claimed_org) != org_id:
        raise CallContextError("org_mismatch")

    if context["customer_phone"]:
        direction, customer_phone = "outbound", context["customer_phone"]
    else:
        direction, customer_phone = "inbound", context["caller_id"] or None

    campaign_target_id = _parse_uuid(context["campaign_target_id"])
    if campaign_target_id is not None:
        target_org = (
            await db.execute(
                select(CampaignTarget.org_id).where(CampaignTarget.id == campaign_target_id)
            )
        ).scalar_one_or_none()
        if target_org != org_id:
            logger.warning("elevenlabs_tool_foreign_campaign_target", org_id=str(org_id))
            campaign_target_id = None

    user_id: UUID | None = None
    if customer_phone:
        user = await _get_or_create_user_by_phone(db, org_id, customer_phone)
        user_id = user.id

    return CallContext(
        org_id=org_id,
        user_id=user_id,
        campaign_target_id=campaign_target_id,
        customer_phone=customer_phone,
        direction=direction,
        el_conversation_id=context["el_conversation_id"],
    )


# ---------------------------------------------------------------------------
# Generic tool dispatcher
# ---------------------------------------------------------------------------


async def _dispatch_tool(
    tool_name: str,
    request: Request,
) -> Response:
    """Authenticate, parse, resolve context and dispatch to core/tools.py.

    The body is the flat JSON ElevenLabs builds from the tool's
    request_body_schema: model arguments plus the context fields.
    """
    raw_body = await request.body()

    if not _verify_request(request, raw_body):
        logger.warning("elevenlabs_tool_webhook_rejected", tool=tool_name)
        return JSONResponse({"error": "unauthorized"}, status_code=403)

    try:
        payload = json.loads(raw_body)
    except (ValueError, TypeError):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)

    handler = DISPATCH_TABLE.get(tool_name)
    if handler is None:
        logger.warning("elevenlabs_tool_unknown", tool=tool_name)
        return JSONResponse({"error": "unknown_tool"}, status_code=404)

    context_fields, tool_args = split_payload(payload)

    async with AsyncSessionLocal() as db:
        try:
            ctx = await _resolve_call_context(db, context_fields)
        except CallContextError as exc:
            logger.warning("elevenlabs_tool_context_rejected", tool=tool_name, reason=str(exc))
            return JSONResponse({"error": "unauthorized", "reason": str(exc)}, status_code=403)

        try:
            result = await handler(
                db,
                org_id=ctx.org_id,
                user_id=ctx.user_id,
                channel="voice",
                campaign_target_id=ctx.campaign_target_id,
                conversation_id=None,  # Veerox Conversation row is created post-call
                **tool_args,
            )
            await db.commit()
        except Exception as exc:  # noqa: BLE001
            # Same policy as the OpenAI voice adapter: one bad tool call (e.g. a
            # required argument the model left out) returns an error the agent
            # can recover from instead of failing the whole turn.
            await db.rollback()
            logger.warning(
                "elevenlabs_tool_error",
                tool=tool_name,
                org_id=str(ctx.org_id),
                error_type=type(exc).__name__,
                exc_info=True,
            )
            reason = f"tool_execution_failed:{type(exc).__name__}"
            return JSONResponse({"status": "error", "reason": reason})

    if not isinstance(result, dict):
        result = {"status": "ok", "result": str(result)}
    logger.info(
        "elevenlabs_tool_dispatched",
        tool=tool_name,
        org_id=str(ctx.org_id),
        direction=ctx.direction,
        el_conversation_id=ctx.el_conversation_id,
        status=result.get("status"),
    )
    return JSONResponse(result)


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
@router.post("/tools/transfer-to-human")  # URL agent_manager derives from the tool name
async def tool_human_handoff(request: Request) -> Response:
    return await _dispatch_tool("transfer_to_human", request)


# ---------------------------------------------------------------------------
# Post-call event webhook
# ---------------------------------------------------------------------------

@router.post("/post-call")
async def post_call_webhook(request: Request) -> Response:
    """ElevenLabs fires this when a call ends — delivers transcript + metadata."""
    return await handle_post_call_webhook(request)
