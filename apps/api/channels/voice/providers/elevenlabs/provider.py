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
from apps.api.channels.voice.providers.elevenlabs.tool_registry import (
    TOOL_TOKEN_VARIABLE,
    tool_token,
)
from apps.api.config import settings
from apps.api.core.crypto import decrypt_secret

logger = structlog.get_logger(__name__)


def resolve_api_key(org: Any) -> str | None:
    """Org's own encrypted ElevenLabs key, else the platform key."""
    encrypted = getattr(org, "elevenlabs_api_key_encrypted", None) if org is not None else None
    if encrypted:
        try:
            return decrypt_secret(encrypted)
        except Exception:  # noqa: BLE001
            logger.warning(
                "elevenlabs_agents_key_decrypt_failed", org_id=str(getattr(org, "id", ""))
            )
    return settings.elevenlabs_agents_api_key


def resolve_phone_number(org: Any) -> tuple[str | None, str]:
    """(ElevenLabs phone_number_id, telephony) for this org; platform default when unset."""
    if org is not None and getattr(org, "elevenlabs_telephony", None) == "plivo_stream":
        return None, "plivo_stream"
    org_number = getattr(org, "elevenlabs_phone_number_id", None) if org is not None else None
    if org_number:
        return org_number, getattr(org, "elevenlabs_telephony", None) or "twilio"
    return settings.elevenlabs_agents_phone_number_id, settings.elevenlabs_agents_telephony


class ElevenLabsAgentsProvider(VoiceProvider):
    """Routes calls through ElevenLabs' own telephony + AI pipeline.

    The org can carry its own ElevenLabs API key (``elevenlabs_api_key_encrypted``
    on the Org row).  Falls back to the platform key (``settings.elevenlabs_agents_api_key``).
    """

    def __init__(self, org: Any, agent_id: str | None = None) -> None:
        """``agent_id`` overrides the org's default agent (test calls of a specific agent)."""
        self._org = org
        self._agent_id_override = agent_id
        self._api_key = self._resolve_api_key()

    def _resolve_api_key(self) -> str | None:
        return resolve_api_key(self._org)

    def _agent_id(self) -> str | None:
        """The override if given, else the org's default agent (Org.elevenlabs_agent_id, set on sync)."""
        if self._agent_id_override:
            return self._agent_id_override
        return getattr(self._org, "elevenlabs_agent_id", None) if self._org else None

    @property
    def name(self) -> str:
        return "elevenlabs_agents"

    def _phone_number_id(self) -> str | None:
        """ElevenLabs-side ID of the number the agent dials from (org's, else platform default)."""
        return resolve_phone_number(self._org)[0]

    def missing_configuration(self) -> list[str]:
        """Human-readable list of what's missing before this org can place calls."""
        missing: list[str] = []
        if not self._api_key:
            missing.append("API key")
        if not self._agent_id():
            missing.append("synced agent")
        if not self._phone_number_id():
            missing.append("calling number")
        return missing

    def is_configured(self) -> bool:
        return not self.missing_configuration()

    async def initiate_call(
        self,
        to_e164: str,
        answer_url: str,  # not used by ElevenLabs — ElevenLabs manages the call
        org_id: UUID,
        hangup_url: str | None = None,
        from_number: str | None = None,  # ignored — the imported ElevenLabs number is the caller ID
        campaign_target_id: UUID | None = None,
    ) -> CallResult:
        if not self._api_key:
            raise RuntimeError("ElevenLabs Agents: no API key configured for this org.")
        agent_id = self._agent_id()
        if not agent_id:
            raise RuntimeError("ElevenLabs Agents: no agent configured for this org.")
        phone_number_id = self._phone_number_id()
        if not phone_number_id:
            raise RuntimeError(
                "ElevenLabs Agents: no ElevenLabs phone number configured for this org."
            )

        # Dynamic variables: available to the agent/tools as {{org_id}} etc. and
        # echoed back on the post-call webhook. All strings so every tool can
        # reference them even when empty.
        dynamic_variables: dict[str, Any] = {
            "org_id": str(org_id),
            "campaign_target_id": str(campaign_target_id) if campaign_target_id else "",
            "customer_phone": to_e164,
        }
        token = tool_token(org_id)
        if token:
            dynamic_variables[TOOL_TOKEN_VARIABLE] = token

        result = await el_client.initiate_outbound_call(
            api_key=self._api_key,
            agent_id=agent_id,
            agent_phone_number_id=phone_number_id,
            to_e164=to_e164,
            telephony=resolve_phone_number(self._org)[1],  # type: ignore[arg-type]
            dynamic_variables=dynamic_variables,
        )
        # The ElevenLabs conversation_id is the key the post-call webhook and
        # GET /convai/conversations/{id} use, so it is our call_id.
        call_id = result.get("conversation_id") or result.get("call_sid") or ""
        return CallResult(call_id=str(call_id), provider=self.name, raw=result)

    async def end_call(self, call_id: str, org_id: UUID) -> str:
        if not self._api_key:
            return "failed"
        return await el_client.end_call(self._api_key, call_id)
