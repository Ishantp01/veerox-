"""Opening greeting for voice calls: per-org text, AI disclosure, audio cache.

Three concerns, all backward compatible:

* **Text** — ``Org.voice_greeting`` (NULL for every existing org) is spoken
  verbatim when set. Without it the call opens exactly as it always has: the
  model is asked for a short warm Hindi greeting "adapted to the persona and
  script". The only differences are the brand, which now comes from one place
  (``settings.voice_brand_name``) instead of a literal in the bridge that
  disagreed with the prompt, and an AI-disclosure clause that
  ``VOICE_GREETING_AI_DISCLOSURE=false`` removes again.
* **Disclosure** — a greeting must tell the caller they are talking to an AI.
  ``validate_greeting`` enforces that for text an org saves, so a custom
  greeting cannot silently drop it.
* **Audio cache** (opt-in, ``VOICE_GREETING_AUDIO_CACHE``) — a custom greeting
  is fixed text, so its audio can be synthesized once and replayed instead of
  paying LLM + TTS time before the first word on every call. Entries are keyed
  by org, text, voice and TTS model and live in this process's memory only;
  any miss or failure falls back to the normal spoken greeting.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog

from apps.api.channels.voice import elevenlabs_client
from apps.api.channels.voice.greeting_text import (  # noqa: F401 - re-exported for existing callers
    GreetingError,
    MAX_GREETING_CHARS,
    _CONTROL_RE,
    _DERIVED_MAX,
    _DERIVE_SYSTEM,
    _DERIVE_TIMEOUT_SECONDS,
    _DISCLOSURE_NOTE,
    _DISCLOSURE_RE,
    _derived,
    default_greeting_example,
    derive_script_greeting,
    effective_brand,
    greeting_instruction,
    has_ai_disclosure,
    peek_script_greeting,
    script_greeting_key,
    validate_greeting,
)
from apps.api.channels.voice.voice_profile import ResolvedVoice, platform_model_id, platform_voice_id
from apps.api.config import settings

logger = structlog.get_logger(__name__)

# ---------------------------------------------------------------------------
# Audio cache
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CachedGreeting:
    text: str
    chunks: tuple[str, ...]  # base64 mu-law 8 kHz, as ElevenLabs returned them


Synth = Callable[..., Awaitable[list[str]]]


_SYNTH_TIMEOUT_SECONDS = 8.0


async def synthesize_greeting(text: str, voice: ResolvedVoice | None = None) -> list[str]:
    """One ElevenLabs streaming-TTS turn for ``text``; [] on any failure.
    ``voice`` is the org's resolved profile (None = platform voice)."""
    try:
        session_cm = (
            elevenlabs_client.ElevenLabsTTSSession(profile=voice)
            if voice is not None
            else elevenlabs_client.ElevenLabsTTSSession()
        )
        async with session_cm as session:
            await session.send_text(text)
            await session.finish()

            async def _collect() -> list[str]:
                return [chunk async for chunk in session.audio_chunks()]

            return await asyncio.wait_for(_collect(), timeout=_SYNTH_TIMEOUT_SECONDS)
    except Exception:  # noqa: BLE001 — a cache fill must never affect a call
        logger.warning("voice_greeting_synth_failed", exc_info=True)
        return []




class GreetingAudioCache:
    def __init__(self, max_entries: int = 64, synth: Synth | None = None) -> None:
        self._entries: OrderedDict[str, CachedGreeting] = OrderedDict()
        self._inflight: dict[str, asyncio.Task[None]] = {}
        self._max = max_entries
        self._synth = synth or synthesize_greeting

    @staticmethod
    def key(org_id: UUID | str, text: str, voice: ResolvedVoice | None = None) -> str:
        # Voice and model are part of the key: changing either must not replay
        # audio recorded in the old voice. With an org voice profile the whole
        # profile fingerprint (voice, model, voice settings, speech
        # normalization, pronunciations) is part of it, so changing speed or a
        # respelling also invalidates the cached audio.
        if voice is None:
            raw = f"{org_id}|{platform_voice_id()}|{platform_model_id()}|{text}"
        else:
            raw = f"{org_id}|profile:{voice.audio_fingerprint()}|{text}"
        return hashlib.sha256(raw.encode()).hexdigest()

    def get(
        self, org_id: UUID | str, text: str, voice: ResolvedVoice | None = None
    ) -> CachedGreeting | None:
        key = self.key(org_id, text, voice)
        hit = self._entries.get(key)
        if hit is not None:
            self._entries.move_to_end(key)
        return hit

    def ensure_in_background(
        self, org_id: UUID | str, text: str, voice: ResolvedVoice | None = None
    ) -> None:
        """Start filling the entry for ``text`` unless it exists or is already
        being filled. Never raises, never blocks."""
        if not (settings.voice_greeting_audio_cache and elevenlabs_client.is_configured()):
            return
        key = self.key(org_id, text, voice)
        if key in self._entries or key in self._inflight:
            return

        async def _fill() -> None:
            try:
                chunks = await (self._synth(text) if voice is None else self._synth(text, voice))
                if chunks:
                    self._entries[key] = CachedGreeting(text=text, chunks=tuple(chunks))
                    while len(self._entries) > self._max:
                        self._entries.popitem(last=False)
                    logger.info("voice_greeting_cached", org_id=str(org_id), chunks=len(chunks))
            finally:
                self._inflight.pop(key, None)

        try:
            self._inflight[key] = asyncio.get_running_loop().create_task(_fill())
        except RuntimeError:  # no running loop (sync caller): nothing to do
            return

    def clear(self) -> None:
        self._entries.clear()
        for task in self._inflight.values():
            task.cancel()
        self._inflight.clear()


greeting_cache = GreetingAudioCache()
