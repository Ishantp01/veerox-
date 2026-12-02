"""One-step ElevenLabs setup, run when an org's ElevenLabs key is saved at
organization create/edit time.

Creates (or re-syncs) the org's default agent, then switches the org to
ElevenLabs over its own Plivo numbers. The switch happens only after the sync
succeeds, so a failure leaves the org's voice engine exactly as it was.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice import failover as voice_failover
from apps.api.channels.voice.org_numbers import get_default_numbers
from apps.api.channels.voice.providers.elevenlabs.agent_manager import sync_agent
from apps.api.channels.voice.providers.elevenlabs.provider import resolve_api_key
from apps.api.channels.voice.providers.elevenlabs.tool_registry import tool_token
from apps.api.config import settings
from apps.api.core.org_credentials import resolve_plivo_credentials
from apps.api.db.models.org import Org
from apps.api.db.models.script import Script
from apps.api.db.models.voice_agent import VoiceAgent

logger = structlog.get_logger(__name__)

# The agent's stored prompt only matters if a call can't send its own
# instructions (stream_bridge.call_overrides). It is the org's default voice
# script; this line is for an org that has none.
FALLBACK_PROMPT = "You are a polite phone assistant. Help the caller briefly and clearly."


async def default_voice_script(db: AsyncSession, org_id: UUID) -> Script | None:
    return (
        await db.execute(
            select(Script)
            .where(Script.org_id == org_id, Script.channel == "voice", Script.is_default.is_(True))
            .order_by(Script.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def set_default_voice_script(db: AsyncSession, org_id: UUID, content: str) -> None:
    """Write the org's default voice script, creating it if there is none (no commit)."""
    script = await default_voice_script(db, org_id)
    if script is None:
        db.add(
            Script(
                org_id=org_id,
                name="Default voice script",
                content=content,
                channel="voice",
                is_default=True,
            )
        )
    else:
        script.content = content


async def enable_elevenlabs(
    db: AsyncSession,
    org_id: UUID,
    voice_id: str | None = None,
    language: str | None = None,
    greeting: str | None = None,
    use_default_script: bool = False,
) -> str | None:
    """Set up ElevenLabs for this org. Returns None on success, else why it failed.

    Provider failures don't raise: the organization is already saved by now.
    """
    org = await db.get(Org, org_id)
    if org is None:
        return "Organization not found"

    missing = []
    if not settings.elevenlabs_agents_enabled:
        missing.append("ELEVENLABS_AGENTS_ENABLED=true on the server")
    if not settings.elevenlabs_agents_tool_secret:
        missing.append("ELEVENLABS_AGENTS_TOOL_SECRET on the server")
    api_key = resolve_api_key(org)
    if not api_key:
        missing.append("ElevenLabs API key")
    if not voice_failover.is_configured(resolve_plivo_credentials(org), None):
        missing.append("Plivo credentials")
    plivo_number, _ = await get_default_numbers(db, org_id)
    if not plivo_number:
        missing.append("a Plivo number")
    if missing:
        return "Missing " + ", ".join(missing)

    # Re-running (retry, new key) updates the org's current agent, not a new one.
    agents = (await db.execute(select(VoiceAgent).where(VoiceAgent.org_id == org_id))).scalars().all()
    agent = next((a for a in agents if a.external_agent_id == org.elevenlabs_agent_id), None)
    if agent is None:
        if agents:
            agent = agents[0]
        else:
            agent = VoiceAgent(org_id=org_id, name=org.name, language="hi")
            db.add(agent)
    if voice_id:
        agent.voice_id = voice_id
    if language:
        agent.language = language
    if greeting:
        agent.first_message = greeting
    if use_default_script:
        agent.script_id = None  # a script picked on the agent would win over the default

    script = await db.get(Script, agent.script_id) if agent.script_id else None
    script = script or await default_voice_script(db, org_id)
    sync = {
        "api_key": api_key,
        "name": agent.name,
        "system_prompt": script.content if script else FALLBACK_PROMPT,
        "first_message": agent.first_message or org.voice_greeting,
        "voice_id": agent.voice_id,
        "language": agent.language or "hi",
        "tool_webhook_base_url": f"{settings.public_base_url.rstrip('/')}/webhooks/elevenlabs/tools",
        "tool_token": tool_token(org_id),
        "audio_format": "ulaw_8000",
    }
    try:
        try:
            external_id = await sync_agent(external_agent_id=agent.external_agent_id, **sync)
        except httpx.HTTPStatusError as exc:
            # A key from another ElevenLabs account can't see the old agent.
            if exc.response.status_code != 404 or not agent.external_agent_id:
                raise
            external_id = await sync_agent(external_agent_id=None, **sync)
    except Exception as exc:  # noqa: BLE001
        agent.sync_status = "failed"
        await db.commit()
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        logger.warning(
            "elevenlabs_onboarding_failed", org_id=str(org_id), error_type=type(exc).__name__, status=status
        )
        if status in (401, 403):
            return "ElevenLabs rejected the API key (it needs ElevenLabs Agents access)"
        if status is not None:
            return f"ElevenLabs returned HTTP {status}"
        return f"Could not sync the agent ({type(exc).__name__})"

    agent.external_agent_id = external_id
    agent.sync_status = "synced"
    agent.status = "active"
    agent.last_synced_at = datetime.now(UTC)
    org.elevenlabs_agent_id = external_id
    org.elevenlabs_phone_number_id = None
    org.elevenlabs_telephony = "plivo_stream"
    org.voice_agent_provider = "elevenlabs_agents"
    await db.commit()
    logger.info("elevenlabs_onboarding_ready", org_id=str(org_id))
    return None
