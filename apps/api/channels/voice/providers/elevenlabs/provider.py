"""ElevenLabs Agents VoiceProvider implementation.

Only reached when ELEVENLABS_AGENTS_ENABLED=true AND
Org.voice_agent_provider == "elevenlabs_agents".  Every other org continues
using OpenAIRealtimeProvider, unaffected.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog

from apps.api.channels.voice.providers.base import CallResult, VoiceProvider
from apps.api.channels.voice.providers.elevenlabs import client as el_client
from apps.api.config import settings
from apps.api.core.crypto import decrypt_secret

logger = structlog.get_logger(__name__)


class ElevenLabsAgentsProvider(VoiceProvider):
    """Routes calls through ElevenLabs' own telephony + AI pipeline.

    The org can carry its own ElevenLabs API key (``elevenlabs_api_key_encrypted``
    on the Org row).  Falls back to the platform key (``settings.elevenlabs_agents_api_key``).
    """

    def __init__(self, org: Any) -> None:
        self._org = org
        self._api_key = self._resolve_api_key()

    def _resolve_api_key(self) -> str | None:
        # Per-org encrypted key takes priority over the platform key.
        encrypted = getattr(self._org, "elevenlabs_api_key_encrypted", None) if self._org else None
        if encrypted:
            try:
                return decrypt_secret(encrypted)
            except Exception:  # noqa: BLE001
                logger.warning("elevenlabs_agents_key_decrypt_failed", org_id=str(self._org.id))
        return settings.elevenlabs_agents_api_key

    def _agent_id(self) -> str | None:
        """The external ElevenLabs agent_id stored on the org's VoiceAgent row.

        In Phase 2 this will read from the ``voice_agents`` DB table.
        For now it checks ``Org.elevenlabs_agent_id`` (added in Phase 2 migration)
        with a safe getattr so this is importable before the migration runs.
        """
        return getattr(self._org, "elevenlabs_agent_id", None) if self._org else None

    @property
    def name(self) -> str:
        return "elevenlabs_agents"

    def is_configured(self) -> bool:
        return bool(self._api_key and self._agent_id())

    async def initiate_call(
        self,
        to_e164: str,
        answer_url: str,          # not used by ElevenLabs — ElevenLabs manages the call
        org_id: UUID,
        hangup_url: str | None = None,
        from_number: str | None = None,
        campaign_target_id: UUID | None = None,
    ) -> CallResult:
        if not self._api_key:
            raise RuntimeError("ElevenLabs Agents: no API key configured for this org.")
        agent_id = self._agent_id()
        if not agent_id:
            raise RuntimeError("ElevenLabs Agents: no agent configured for this org.")

        metadata: dict[str, Any] = {"org_id": str(org_id)}
        if campaign_target_id:
            metadata["campaign_target_id"] = str(campaign_target_id)

        result = await el_client.initiate_outbound_call(
            api_key=self._api_key,
            agent_id=agent_id,
            to_e164=to_e164,
            from_number=from_number,
            metadata=metadata,
        )
        call_id = result.get("call_id") or result.get("id") or ""
        return CallResult(call_id=str(call_id), provider=self.name, raw=result)

    async def end_call(self, call_id: str, org_id: UUID) -> str:
        if not self._api_key:
            return "failed"
        return await el_client.end_call(self._api_key, call_id)
