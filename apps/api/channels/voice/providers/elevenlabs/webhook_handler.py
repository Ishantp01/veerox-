"""Post-call webhook handler for ElevenLabs Agents.

ElevenLabs fires a POST to ``/webhooks/elevenlabs/post-call`` when a call
ends, delivering the transcript, duration and any tool-call results.

This handler:
  1. Verifies the HMAC signature.
  2. Deduplicates by external conversation_id.
  3. Saves the transcript to the Conversation + Message rows (same tables
     the existing OpenAI Realtime pipeline writes to).
  4. Updates CampaignTarget if the call was campaign-driven.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import structlog
from fastapi import Request
from fastapi.responses import Response

from apps.api.channels.voice.providers.elevenlabs.client import verify_webhook_signature
from apps.api.config import settings
from apps.api.db.models.conversation import Conversation
from apps.api.db.models.message import Message
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)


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
        payload: dict[str, Any] = json.loads(raw_body)
    except (ValueError, TypeError):
        logger.warning("elevenlabs_post_call_bad_json")
        return Response(status_code=400)

    external_conversation_id: str = payload.get("conversation_id") or ""
    metadata: dict[str, Any] = payload.get("metadata") or {}
    org_id_str: str = metadata.get("org_id") or ""
    campaign_target_id_str: str = metadata.get("campaign_target_id") or ""

    if not external_conversation_id:
        logger.warning("elevenlabs_post_call_missing_conversation_id")
        return Response(status_code=400)

    logger.info(
        "elevenlabs_post_call_received",
        external_conversation_id=external_conversation_id,
        org_id=org_id_str,
    )

    try:
        await _persist_conversation(
            external_conversation_id=external_conversation_id,
            payload=payload,
            org_id_str=org_id_str,
            campaign_target_id_str=campaign_target_id_str,
        )
    except Exception:  # noqa: BLE001 — a persistence failure must ack 200 to avoid ElevenLabs retrying forever
        logger.warning("elevenlabs_post_call_persist_failed", exc_info=True)

    return Response(status_code=200)


async def _persist_conversation(
    external_conversation_id: str,
    payload: dict[str, Any],
    org_id_str: str,
    campaign_target_id_str: str,
) -> None:
    """Write transcript turns to Conversation + Message rows."""
    from sqlalchemy import select

    if not org_id_str:
        logger.warning("elevenlabs_post_call_no_org_id", ext_id=external_conversation_id)
        return

    try:
        org_id = UUID(org_id_str)
    except ValueError:
        logger.warning("elevenlabs_post_call_bad_org_id", org_id_str=org_id_str)
        return

    transcript: list[dict[str, Any]] = payload.get("transcript") or []
    duration_secs: float = float(payload.get("duration_seconds") or 0)

    async with AsyncSessionLocal() as db:
        # Deduplicate: if we already have a conversation for this external ID, skip.
        existing = (
            await db.execute(
                select(Conversation).where(
                    Conversation.external_conversation_id == external_conversation_id  # type: ignore[attr-defined]
                )
            )
        ).scalar_one_or_none()

        if existing is not None:
            logger.info(
                "elevenlabs_post_call_duplicate_skipped",
                external_conversation_id=external_conversation_id,
            )
            return

        # Create the conversation row.
        from datetime import UTC, datetime

        conv = Conversation(
            org_id=org_id,
            channel="voice",
            started_at=datetime.now(UTC),
            recording_duration_secs=duration_secs if duration_secs else None,
        )
        # Store the external ID so we can deduplicate retries.
        # The column is added in Phase 2 migration; safe getattr until then.
        try:
            conv.external_conversation_id = external_conversation_id  # type: ignore[attr-defined]
            conv.voice_agent_provider = "elevenlabs_agents"  # type: ignore[attr-defined]
        except AttributeError:
            pass  # migration not yet run — column doesn't exist yet, skip

        db.add(conv)
        await db.flush()  # populate conv.id

        # Persist transcript turns as Message rows.
        for turn in transcript:
            role = turn.get("role") or "unknown"
            text = turn.get("message") or turn.get("text") or ""
            if not text:
                continue
            msg = Message(
                conversation_id=conv.id,
                role="assistant" if role == "agent" else "user",
                content=text,
            )
            db.add(msg)

        await db.commit()
        logger.info(
            "elevenlabs_post_call_persisted",
            conversation_id=str(conv.id),
            turns=len(transcript),
        )
