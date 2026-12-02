"""Post-call webhook handler for ElevenLabs Agents.

ElevenLabs POSTs ``/webhooks/elevenlabs/post-call`` with
``{"type", "event_timestamp", "data": {...}}``. Types handled:

- ``post_call_transcription``: saved as a voice Conversation + Message rows
  (the same tables the OpenAI Realtime pipeline writes), linked to the
  customer's User and Lead.
- ``call_initiation_failure``: logged (the call never connected).
- ``post_call_audio`` and anything else: acknowledged and ignored.

Tenant: resolved from ``data.agent_id`` → ``Org.elevenlabs_agent_id`` (the
same trusted mapping tool calls use); an ``org_id`` dynamic variable must agree.
Customer: ``customer_phone`` dynamic variable (outbound) else the caller's
number (inbound), resolved with the same helper tool calls use so both land
on one User.

Ack policy (ElevenLabs retries 5xx/429/408 up to 5 times, not other 4xx):
- bad signature → 403, malformed body → 400 (retrying won't help)
- unmappable data (unknown agent, no customer number) → 200 + error log
- transient failure while saving → 500 so ElevenLabs retries
Dedup on ``Conversation.external_conversation_id`` (unique index in Postgres).

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog
from fastapi import Request
from fastapi.responses import Response
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from apps.api.channels.voice.providers.elevenlabs.client import verify_webhook_signature
from apps.api.core import chat_events
from apps.api.config import settings
from apps.api.core.tools import _get_or_create_user_by_phone, get_or_create_lead_for_user
from apps.api.db.models.campaign_target import CampaignTarget
from apps.api.db.models.conversation import Conversation
from apps.api.db.models.message import Message
from apps.api.db.models.org import Org
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)

PROVIDER = "elevenlabs_agents"


class _Unmappable(Exception):
    """The event can't be attributed to a tenant/customer; retrying won't fix it."""


async def handle_post_call_webhook(request: Request) -> Response:
    """Entry point called by the elevenlabs_webhooks router."""
    raw_body = await request.body()

    # Fail closed: without a secret nothing can be verified, so nothing is accepted.
    secret = settings.elevenlabs_agents_webhook_secret
    if not secret:
        logger.error("elevenlabs_post_call_secret_not_configured")
        return Response(status_code=503)
    sig = request.headers.get("ElevenLabs-Signature", "")
    if not verify_webhook_signature(secret, raw_body, sig):
        logger.warning("elevenlabs_post_call_signature_rejected")
        return Response(status_code=403)

    try:
        payload = json.loads(raw_body)
    except (ValueError, TypeError):
        logger.warning("elevenlabs_post_call_bad_json")
        return Response(status_code=400)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        logger.warning("elevenlabs_post_call_bad_shape")
        return Response(status_code=400)

    event_type = payload.get("type") or ""
    data: dict[str, Any] = payload["data"]

    if event_type == "call_initiation_failure":
        logger.warning(
            "elevenlabs_call_initiation_failure",
            agent_id=data.get("agent_id"),
            conversation_id=data.get("conversation_id"),
            reason=data.get("failure_reason"),
        )
        return Response(status_code=200)
    if event_type != "post_call_transcription":
        logger.info("elevenlabs_post_call_event_ignored", event_type=event_type)
        return Response(status_code=200)

    external_conversation_id = str(data.get("conversation_id") or "")
    if not external_conversation_id:
        logger.warning("elevenlabs_post_call_missing_conversation_id")
        return Response(status_code=400)

    try:
        await persist_transcription(data)
    except _Unmappable as exc:
        logger.error(
            "elevenlabs_post_call_unmappable",
            external_conversation_id=external_conversation_id,
            agent_id=data.get("agent_id"),
            reason=str(exc),
        )
        return Response(status_code=200)
    except Exception:  # noqa: BLE001 — transient: let ElevenLabs retry
        logger.warning(
            "elevenlabs_post_call_persist_failed",
            external_conversation_id=external_conversation_id,
            exc_info=True,
        )
        return Response(status_code=500)
    return Response(status_code=200)


def _dynamic_variables(data: dict[str, Any]) -> dict[str, Any]:
    client_data = data.get("conversation_initiation_client_data") or {}
    variables = client_data.get("dynamic_variables") or {}
    return variables if isinstance(variables, dict) else {}


def _customer_phone(data: dict[str, Any], variables: dict[str, Any]) -> str | None:
    """Outbound: our customer_phone variable. Inbound: the caller's number."""
    if variables.get("customer_phone"):
        return str(variables["customer_phone"])
    phone_call = (data.get("metadata") or {}).get("phone_call") or {}
    for candidate in (
        phone_call.get("external_number"),
        variables.get("system__caller_id"),
    ):
        if candidate:
            return str(candidate)
    return None


def _parse_uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value)) if value else None
    except ValueError:
        return None


async def open_call_conversation(
    org_id: UUID, phone: str, external_conversation_id: str, call_uuid: str, target_id: UUID | None = None
) -> tuple[UUID, UUID]:
    """Create the call's conversation the moment it connects. Returns (conversation id, user id).

    Live lines are written to it, and a campaign target is linked to it right
    away: ``campaign_dialer.handle_call_ended`` redials any target with no
    conversation. ``persist_transcription`` completes the row after the call.
    """
    async with AsyncSessionLocal() as db:
        user = await _get_or_create_user_by_phone(db, org_id, phone)
        await get_or_create_lead_for_user(
            db, org_id, user.id, name=user.name, phone=user.phone, channel="voice"
        )
        conversation = Conversation(
            org_id=org_id,
            user_id=user.id,
            channel="voice",
            started_at=datetime.now(UTC),
            plivo_call_uuid=call_uuid or None,
            voice_agent_provider=PROVIDER,
            external_conversation_id=external_conversation_id,
        )
        db.add(conversation)
        await db.flush()
        if target_id is not None:
            target = await db.get(CampaignTarget, target_id)
            if target is not None and target.org_id == org_id:
                target.conversation_id = conversation.id
                target.external_call_id = external_conversation_id
        ids = (conversation.id, user.id)
        await db.commit()
    chat_events.publish(org_id, ids[1])
    return ids


async def save_live_line(org_id: UUID, conversation_id: UUID, user_id: UUID, role: str, text: str) -> UUID:
    """One line spoken on a call still in progress, shown in chat at once."""
    async with AsyncSessionLocal() as db:
        message = Message(
            org_id=org_id,
            conversation_id=conversation_id,
            user_id=user_id,
            role=role,
            content=text,
            channel="voice",
            created_at=datetime.now(UTC),
        )
        db.add(message)
        await db.flush()
        message_id = message.id
        await db.commit()
    chat_events.publish(org_id, user_id)
    return message_id


async def correct_live_line(org_id: UUID, user_id: UUID, message_id: UUID, text: str) -> None:
    """The caller interrupted: keep only what the agent actually got to say."""
    async with AsyncSessionLocal() as db:
        message = await db.get(Message, message_id)
        if message is None:
            return
        message.content = text
        await db.commit()
    chat_events.publish(org_id, user_id)


async def persist_transcription(data: dict[str, Any]) -> UUID | None:
    """Save one post_call_transcription event. Returns the Conversation id (None if duplicate)."""
    external_conversation_id = str(data["conversation_id"])
    variables = _dynamic_variables(data)
    metadata: dict[str, Any] = data.get("metadata") or {}

    async with AsyncSessionLocal() as db:
        # Locked so two deliveries can't both fill a row opened at connect time.
        existing = (
            await db.execute(
                select(Conversation)
                .where(Conversation.external_conversation_id == external_conversation_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if existing is not None and existing.ended_at is not None:
            logger.info(
                "elevenlabs_post_call_duplicate", external_conversation_id=external_conversation_id
            )
            return None

        agent_id = str(data.get("agent_id") or "")
        org_ids = (
            (await db.execute(select(Org.id).where(Org.elevenlabs_agent_id == agent_id).limit(2)))
            .scalars()
            .all()
            if agent_id
            else []
        )
        if len(org_ids) != 1:
            raise _Unmappable("unknown_agent" if not org_ids else "ambiguous_agent")
        org_id = org_ids[0]
        claimed = variables.get("org_id")
        if claimed and _parse_uuid(claimed) != org_id:
            raise _Unmappable("org_mismatch")

        phone = _customer_phone(data, variables)
        if not phone:
            raise _Unmappable("no_customer_number")
        user = await _get_or_create_user_by_phone(db, org_id, phone)
        await get_or_create_lead_for_user(
            db, org_id, user.id, name=user.name, phone=user.phone, channel="voice"
        )

        start_unix = metadata.get("start_time_unix_secs")
        started_at = (
            datetime.fromtimestamp(float(start_unix), tz=UTC) if start_unix else datetime.now(UTC)
        )
        duration = float(metadata.get("call_duration_secs") or 0) or None
        analysis: dict[str, Any] = data.get("analysis") or {}

        if existing is not None and existing.org_id != org_id:
            raise _Unmappable("org_mismatch")
        conversation = existing or Conversation(
            org_id=org_id,
            channel="voice",
            voice_agent_provider=PROVIDER,
            external_conversation_id=external_conversation_id,
        )
        conversation.user_id = user.id
        conversation.started_at = started_at
        conversation.ended_at = started_at + timedelta(seconds=duration or 0)
        conversation.recording_duration_secs = duration
        conversation.summary = analysis.get("transcript_summary") or None
        db.add(conversation)
        await db.flush()

        transcript = [
            t for t in data.get("transcript") or [] if isinstance(t, dict) and (t.get("message") or "").strip()
        ]
        if existing is not None and transcript:
            # The final transcript replaces the lines saved while the call ran.
            await db.execute(delete(Message).where(Message.conversation_id == conversation.id))

        turns = 0
        for turn in transcript:  # tool-call-only turns carry no speech
            text = turn["message"].strip()
            offset = turn.get("time_in_call_secs")
            db.add(
                Message(
                    org_id=org_id,
                    conversation_id=conversation.id,
                    user_id=user.id,
                    role="assistant" if turn.get("role") == "agent" else "user",
                    content=text,
                    channel="voice",
                    # Keep the call's real turn order and timing.
                    created_at=started_at + timedelta(seconds=float(offset or 0) + turns * 1e-3),
                )
            )
            turns += 1

        target_id = _parse_uuid(variables.get("campaign_target_id"))
        if target_id is not None:
            target = await db.get(CampaignTarget, target_id)
            if target is not None and target.org_id == org_id:
                # Same proof-of-connection marker the OpenAI pipeline sets.
                target.conversation_id = conversation.id
                target.external_call_id = external_conversation_id

        try:
            await db.commit()
        except IntegrityError:
            # A concurrent retry of the same event won the unique index.
            await db.rollback()
            logger.info(
                "elevenlabs_post_call_duplicate_race",
                external_conversation_id=external_conversation_id,
            )
            return None

    chat_events.publish(org_id, user.id)  # the chat page refetches now, not on its backup poll
    logger.info(
        "elevenlabs_post_call_persisted",
        conversation_id=str(conversation.id),
        org_id=str(org_id),
        turns=turns,
        duration_secs=duration,
        call_successful=analysis.get("call_successful"),
    )
    return conversation.id
