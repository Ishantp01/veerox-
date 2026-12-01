"""OpenAI Realtime provider — wraps the existing Plivo/Twilio failover pipeline.

This is a thin wrapper so the existing code (campaign_dialer, follow_up_dispatcher,
admin.outbound_call) can be migrated to call the provider factory without
any behaviour change. Everything delegates straight to the already-tested
``channels/voice/failover.py``.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog

from apps.api.channels.voice import failover as voice_failover
from apps.api.channels.voice import plivo_client
from apps.api.channels.voice.providers.base import CallResult, VoiceProvider
from apps.api.core.org_credentials import PlivoCredentials, TwilioCredentials

logger = structlog.get_logger(__name__)


class OpenAIRealtimeProvider(VoiceProvider):
    """The existing Plivo-first / Twilio-fallback pipeline that connects
    calls to the OpenAI Realtime bridge (realtime_bridge.py).

    Nothing in this class is new logic — it only delegates to the same
    functions the callers already used directly, so the behaviour is
    byte-for-byte identical.
    """

    def __init__(
        self,
        plivo_creds: PlivoCredentials | None,
        twilio_creds: TwilioCredentials | None,
        plivo_from_number: str | None = None,
        twilio_from_number: str | None = None,
        preferred_provider: str | None = None,
    ) -> None:
        self._plivo_creds = plivo_creds
        self._twilio_creds = twilio_creds
        self._plivo_from = plivo_from_number
        self._twilio_from = twilio_from_number
        self._preferred = preferred_provider

    @property
    def name(self) -> str:
        return "openai_realtime"

    def is_configured(self) -> bool:
        return voice_failover.is_configured(self._plivo_creds, self._twilio_creds)

    async def initiate_call(
        self,
        to_e164: str,
        answer_url: str,
        org_id: UUID,
        hangup_url: str | None = None,
        from_number: str | None = None,
        campaign_target_id: UUID | None = None,
    ) -> CallResult:
        result, provider = await voice_failover.initiate_call(
            self._plivo_creds,
            self._twilio_creds,
            to_e164,
            answer_url,
            hangup_url=hangup_url,
            plivo_from_number=self._plivo_from,
            twilio_from_number=self._twilio_from,
            preferred_provider=self._preferred,
        )
        call_id = result.get("request_uuid") or result.get("sid") or ""
        if isinstance(call_id, list):
            call_id = call_id[0] if call_id else ""
        return CallResult(call_id=str(call_id), provider=self.name, raw=result)

    async def end_call(self, call_id: str, org_id: UUID) -> str:
        """Best-effort hang-up via Plivo (the primary provider)."""
        if self._plivo_creds is None:
            return "failed"
        return await plivo_client.hangup_call(self._plivo_creds, call_id)
