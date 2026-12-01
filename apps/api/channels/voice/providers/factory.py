"""Provider factory — returns the correct VoiceProvider for a given org.

The selection logic:
  1. If ELEVENLABS_AGENTS_ENABLED=false (global kill switch) → always OpenAI Realtime.
  2. If Org.voice_agent_provider == "elevenlabs_agents":
       configured → ElevenLabs;
       misconfigured → a provider whose calls fail with VoiceProviderNotConfigured
       (never a silent switch to OpenAI: the org chose ElevenLabs, and a quiet
       fallback would hide a broken setup and run the wrong script/voice).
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

from apps.api.channels.voice.providers.base import CallResult, VoiceProvider
from apps.api.channels.voice.providers.openai_provider import OpenAIRealtimeProvider
from apps.api.config import settings
from apps.api.core.org_credentials import PlivoCredentials, TwilioCredentials
from apps.api.db.models.org import Org

logger = structlog.get_logger(__name__)


class VoiceProviderNotConfigured(RuntimeError):
    """The org's chosen voice provider can't place calls (missing key/agent/number).

    A RuntimeError so every existing caller's ``except (httpx.HTTPError,
    RuntimeError)`` around ``initiate_call`` already handles it.
    """


class UnavailableProvider(VoiceProvider):
    """Stands in for a selected-but-misconfigured provider: every call fails loudly."""

    def __init__(self, provider_name: str, reason: str) -> None:
        self._name = provider_name
        self.reason = reason

    @property
    def name(self) -> str:
        return self._name

    def is_configured(self) -> bool:
        return False

    async def initiate_call(self, *args: object, **kwargs: object) -> CallResult:
        raise VoiceProviderNotConfigured(self.reason)

    async def end_call(self, call_id: str, org_id: UUID) -> str:
        return "failed"


def get_provider_for_org(
    org: Org | None,
    plivo_creds: PlivoCredentials | None,
    twilio_creds: TwilioCredentials | None,
    plivo_from_number: str | None = None,
    twilio_from_number: str | None = None,
    preferred_provider: str | None = None,
) -> VoiceProvider:
    """Return the right VoiceProvider for this org.

    OpenAI Realtime for every org until ElevenLabs Agents is enabled both
    globally and per-org; after that, ElevenLabs or a loud failure.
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
        except Exception:  # noqa: BLE001
            logger.error(
                "elevenlabs_agents_provider_load_failed",
                org_id=str(org.id) if org else None,
                exc_info=True,
            )
            return UnavailableProvider("elevenlabs_agents", "ElevenLabs Agents failed to load")

        missing = el_provider.missing_configuration()
        if missing:
            logger.error(
                "elevenlabs_agents_not_configured",
                org_id=str(org.id) if org else None,
                missing=missing,
            )
            return UnavailableProvider(
                "elevenlabs_agents",
                "ElevenLabs Agents is selected but not set up: missing " + ", ".join(missing),
            )
        logger.info(
            "voice_provider_selected",
            provider="elevenlabs_agents",
            org_id=str(org.id) if org else None,
        )
        return el_provider

    # Default: existing OpenAI Realtime pipeline — completely unchanged.
    return OpenAIRealtimeProvider(
        plivo_creds, twilio_creds, plivo_from_number, twilio_from_number, preferred_provider
    )
