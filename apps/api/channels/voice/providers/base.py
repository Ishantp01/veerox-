"""Abstract interface every voice provider must implement.

A provider is responsible for:
  - placing an outbound call (initiate_call)
  - reporting whether it is usable for a given org (is_configured)
  - ending a live call (end_call)

The existing Plivo/Twilio pipeline is wrapped in OpenAIRealtimeProvider.
ElevenLabs Agents is a second implementation.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any
from uuid import UUID


@dataclass
class CallResult:
    """Normalised result from a successful call placement."""
    call_id: str           # provider-specific call/request ID
    provider: str          # "openai_realtime" | "elevenlabs_agents"
    raw: dict[str, Any]    # original provider response, for logging


class VoiceProvider(ABC):
    """One voice backend.  Implementations must be stateless and async-safe."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Short identifier, e.g. ``"openai_realtime"`` or ``"elevenlabs_agents"``."""

    @abstractmethod
    def is_configured(self) -> bool:
        """True when this provider has the credentials it needs to place calls."""

    @abstractmethod
    async def initiate_call(
        self,
        to_e164: str,
        answer_url: str,
        org_id: UUID,
        hangup_url: str | None = None,
        from_number: str | None = None,
        campaign_target_id: UUID | None = None,
    ) -> CallResult:
        """Place an outbound call.

        ``answer_url`` is the Veerox webhook URL passed to Plivo/Twilio;
        for ElevenLabs Agents it is ignored (ElevenLabs manages the call).
        ``from_number`` is the E.164 caller-ID number; may be ignored by
        providers that manage their own numbers (e.g. ElevenLabs).

        Raises ``RuntimeError`` when not configured.
        Raises ``httpx.HTTPError`` on a provider API failure.
        """

    @abstractmethod
    async def end_call(self, call_id: str, org_id: UUID) -> str:
        """Hang up ``call_id``.

        Returns ``"ok"``, ``"already_ended"`` or ``"failed"``.
        Never raises — best-effort.
        """
