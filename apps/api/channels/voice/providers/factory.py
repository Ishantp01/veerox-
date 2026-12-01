"""Provider factory — returns the correct VoiceProvider for a given org.

The selection logic:
  1. If ELEVENLABS_AGENTS_ENABLED=false (global kill switch) → always OpenAI Realtime.
  2. If Org.voice_agent_provider == "elevenlabs_agents" AND ElevenLabs is configured → ElevenLabs.
  3. Otherwise → OpenAI Realtime (the existing pipeline, unchanged).

Callers (campaign_dialer, follow_up_dispatcher, admin.outbound_call) should
call ``get_provider_for_org`` and use the returned VoiceProvider instead of
calling ``voice_failover.initiate_call`` directly.  During Phase 7 those
callers are migrated.  Until then this factory is unused — purely additive.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

from uuid import UUID

import structlog

from apps.api.channels.voice.providers.base import VoiceProvider
from apps.api.channels.voice.providers.openai_provider import OpenAIRealtimeProvider
from apps.api.config import settings
from apps.api.core.org_credentials import PlivoCredentials, TwilioCredentials
from apps.api.db.models.org import Org

logger = structlog.get_logger(__name__)


def get_provider_for_org(
    org: Org | None,
    plivo_creds: PlivoCredentials | None,
    twilio_creds: TwilioCredentials | None,
    plivo_from_number: str | None = None,
    twilio_from_number: str | None = None,
    preferred_provider: str | None = None,
) -> VoiceProvider:
    """Return the right VoiceProvider for this org.

    Falls back to OpenAI Realtime for every org until ElevenLabs Agents is
    explicitly enabled both globally and per-org.
    """
    # Global kill switch — a single env var reverts everything.
    if not settings.elevenlabs_agents_enabled:
        return OpenAIRealtimeProvider(
            plivo_creds, twilio_creds, plivo_from_number, twilio_from_number, preferred_provider
        )

    org_provider = getattr(org, "voice_agent_provider", None) if org is not None else None

    if org_provider == "elevenlabs_agents":
        # Lazy import — avoids importing the ElevenLabs client on every request
        # when the feature is disabled.
        try:
            from apps.api.channels.voice.providers.elevenlabs.provider import (
                ElevenLabsAgentsProvider,
            )

            el_provider = ElevenLabsAgentsProvider(org=org)
            if el_provider.is_configured():
                logger.info(
                    "voice_provider_selected",
                    provider="elevenlabs_agents",
                    org_id=str(org.id) if org else None,
                )
                return el_provider
            else:
                logger.warning(
                    "elevenlabs_agents_not_configured_falling_back",
                    org_id=str(org.id) if org else None,
                )
        except Exception:  # noqa: BLE001 — a misconfigured ElevenLabs must never break existing calls
            logger.warning(
                "elevenlabs_agents_provider_load_failed",
                org_id=str(org.id) if org else None,
                exc_info=True,
            )

    # Default: existing OpenAI Realtime pipeline — completely unchanged.
    return OpenAIRealtimeProvider(
        plivo_creds, twilio_creds, plivo_from_number, twilio_from_number, preferred_provider
    )
