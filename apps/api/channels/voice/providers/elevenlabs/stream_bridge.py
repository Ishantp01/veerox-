"""Plivo Voice API ⇄ Veerox ⇄ ElevenLabs Agent WebSocket ("plivo_stream" telephony).

Why: Indian numbers can't be SIP-trunked to ElevenLabs (Plivo rejects the
call with ``domestic_anchored_terms_not_met``). Here the number stays on
Plivo's normal Voice API, exactly like the OpenAI pipeline: Plivo streams the
call's μ-law 8 kHz audio to Veerox over a WebSocket, and this bridge relays it
to the org's ElevenLabs agent over the agent WebSocket API, and back.

Flow:
  /voice/answer  → org set to ElevenLabs + plivo_stream → ``answer_xml`` →
  Plivo <Stream> → ``/voice/elevenlabs-stream`` (signed URL, see
  ``stream_signature``) → signed ElevenLabs agent URL → audio both ways.

- caller audio: Plivo ``media`` event → ``{"user_audio_chunk": payload}``
  (both μ-law 8 kHz base64; the agent is synced with ulaw_8000 in and out)
- agent audio: ``audio`` event → Plivo ``playAudio``
- barge-in: ``interruption`` → Plivo ``clearAudio``
- keep-alive: ``ping`` → ``pong``
- the agent ends the call (end_call tool) → its socket closes → we let the
  last words play, then hang up the Plivo call
- the caller hangs up → Plivo socket closes → we close the agent socket
- afterwards the finished conversation is fetched from ElevenLabs and saved
  with the same code as the post-call webhook (duplicates are skipped), so
  transcripts land even if the webhook isn't sent for WebSocket conversations.

Tool calls and their per-org token work exactly as for ElevenLabs telephony:
the dynamic variables are sent in ``conversation_initiation_client_data``.

Parity with the OpenAI agent: each call's prompt is built by the same
``call_instructions.system_instructions`` (script, date/time, WhatsApp file +
template catalogs, social links, brand/style, consent prompt, campaign
criteria, script-authority rules) and sent as a per-call override, with the
org's own greeting as the first message — only when the agent allows those
overrides (set on Sync), so an agent synced before this never fails a call.
Call duration is metered as ``voice_seconds`` like OpenAI calls.

Filler gate (``_FillerGate``, ELEVENLABS_STREAM_FILLER_GATE): ElevenLabs decides
interruptions server-side and its ``interruption_ignore_terms`` did not stop
"Okay." / "अच्छा" from cutting the agent on live calls. The OpenAI pipeline's
answer is to judge the caller's speech before letting it interrupt
(turn_controller.BACKCHANNEL_WORDS + local_vad.LocalVAD). The bridge does the
audio half of that before ElevenLabs hears anything: while the agent is
speaking, caller speech is held; once it reaches ``_REAL_SPEECH_SECONDS`` it is
released whole (a real interruption), a shorter burst is replaced with silence
(a back-channel). During the agent's first turn the bar is higher so Plivo's
"this call is now being recorded" announcement can't cut the greeting.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

import structlog
import websockets
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from apps.api.channels.voice.providers.elevenlabs import client as el_client
from apps.api.channels.voice.providers.elevenlabs.provider import resolve_api_key
from apps.api.channels.voice.providers.elevenlabs.tool_registry import (
    TOOL_TOKEN_VARIABLE,
    tool_token,
)
from apps.api.channels.voice import capacity
from apps.api.channels.voice.greeting_text import effective_brand
from apps.api.config import settings
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)

router = APIRouter(tags=["elevenlabs-agents"])

TELEPHONY = "plivo_stream"
STREAM_PATH = "/voice/elevenlabs-stream"
AUDIO_FORMAT = "ulaw_8000"
_ULAW_BYTES_PER_SECOND = 8000
_MAX_TAIL_WAIT_SECONDS = 10.0
_POSTCALL_POLL_SECONDS = 10.0
# Filler gate thresholds (see _FillerGate). Starting points to tune from elevenlabs_stream_gate logs.
_REAL_SPEECH_SECONDS = 0.9  # held caller speech this long while the agent talks = a real interruption
_GREETING_REAL_SPEECH_SECONDS = 2.5  # stricter during the agent's first turn (recording announcement)
_BURST_END_SILENCE_SECONDS = 0.35  # this much quiet ends a held burst
_MAX_HOLD_SECONDS = 4.0  # never hold longer than this
_POSTCALL_MAX_WAIT_SECONDS = 300.0

# Background post-call fetches; held so they aren't garbage-collected mid-run.
_background: set[asyncio.Task[Any]] = set()


# ---------------------------------------------------------------------------
# Signed stream URL (only URLs we put in our own answer XML are accepted)
# ---------------------------------------------------------------------------


def _signing_payload(params: dict[str, str]) -> bytes:
    keys = ("call_uuid", "org_id", "agent", "from", "campaign_target_id")
    return "|".join(f"{k}={params.get(k, '')}" for k in keys).encode()


def stream_signature(params: dict[str, str]) -> str | None:
    secret = settings.elevenlabs_agents_tool_secret
    if not secret:
        return None
    return hmac.new(secret.encode(), b"el-stream|" + _signing_payload(params), hashlib.sha256).hexdigest()


def verify_stream_signature(params: dict[str, str], sig: str) -> bool:
    expected = stream_signature(params)
    return bool(expected and sig) and hmac.compare_digest(expected, sig)


def stream_url(
    *, call_uuid: str, org_id: str, agent: str, caller: str, campaign_target_id: str | None
) -> str:
    base = settings.public_base_url.rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    else:
        ws_base = "wss://" + base
    params = {
        "call_uuid": call_uuid,
        "org_id": org_id,
        "agent": agent,
        "from": caller,
        "campaign_target_id": campaign_target_id or "",
    }
    params["sig"] = stream_signature(params) or ""
    return f"{ws_base}{STREAM_PATH}?{urlencode(params)}"


# ---------------------------------------------------------------------------
# /voice/answer hook
# ---------------------------------------------------------------------------


def _xml_escape(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


_UNAVAILABLE_XML = (
    '<?xml version="1.0" encoding="UTF-8"?><Response>'
    "<Speak>Sorry, our assistant is not available right now. Please try again later.</Speak>"
    "<Hangup/></Response>"
)


async def _org_agent_ids(org_id: UUID) -> tuple[Any, set[str]]:
    """(Org row, external agent ids of this org's synced VoiceAgents)."""
    from apps.api.db.models.org import Org  # noqa: PLC0415
    from apps.api.db.models.voice_agent import VoiceAgent  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        org = await db.get(Org, org_id)
        ids = (
            await db.execute(
                select(VoiceAgent.external_agent_id).where(
                    VoiceAgent.org_id == org_id, VoiceAgent.external_agent_id.is_not(None)
                )
            )
        ).scalars().all()
    return org, {i for i in ids if i}


async def answer_xml(
    *,
    org_id: str | None,
    call_uuid: str,
    caller: str,
    campaign_target_id: str | None,
    test_agent: str | None,
) -> str | None:
    """Plivo answer XML that streams this call to the ElevenLabs bridge, or None
    when the call should take the normal (OpenAI) path.

    Routed here when ELEVENLABS_AGENTS_ENABLED and either:
      - the org is on ElevenLabs with ``plivo_stream`` telephony (normal calls), or
      - the answer URL names one of the org's synced agents (``el_agent``, a test call).
    A routed call that can't be served says so and hangs up (no silent fallback).
    """
    if not settings.elevenlabs_agents_enabled or not org_id:
        return None
    try:
        org_uuid = UUID(org_id)
    except ValueError:
        return None
    org, agent_ids = await _org_agent_ids(org_uuid)
    if org is None:
        return None

    routed = (
        getattr(org, "voice_agent_provider", None) == "elevenlabs_agents"
        and getattr(org, "elevenlabs_telephony", None) == TELEPHONY
    )
    agent = None
    if test_agent:
        if test_agent not in agent_ids:
            logger.warning("elevenlabs_stream_unknown_test_agent", org_id=org_id)
            return _UNAVAILABLE_XML
        agent = test_agent
    elif routed:
        agent = getattr(org, "elevenlabs_agent_id", None)
    else:
        return None

    if not agent or not resolve_api_key(org) or not settings.elevenlabs_agents_tool_secret:
        logger.error(
            "elevenlabs_stream_not_configured",
            org_id=org_id,
            has_agent=bool(agent),
            has_key=bool(resolve_api_key(org)),
            has_tool_secret=bool(settings.elevenlabs_agents_tool_secret),
        )
        return _UNAVAILABLE_XML

    url = stream_url(
        call_uuid=call_uuid,
        org_id=org_id,
        agent=agent,
        caller=caller,
        campaign_target_id=campaign_target_id,
    )
    logger.info("elevenlabs_stream_answer_served", org_id=org_id, call_uuid=call_uuid, test=bool(test_agent))
    return (
        '<?xml version="1.0" encoding="UTF-8"?><Response>'
        '<Stream bidirectional="true" keepCallAlive="true" '
        'contentType="audio/x-mulaw;rate=8000" '
        f'streamTimeout="3600">{_xml_escape(url)}</Stream>'
        "</Response>"
    )


# ---------------------------------------------------------------------------
# Outbound dialing (Plivo Voice API, answered by /voice/answer → bridge)
# ---------------------------------------------------------------------------


def answer_url(org_id: UUID | str, *, test_agent: str | None = None) -> str:
    url = f"{settings.public_base_url.rstrip('/')}/voice/answer?org_id={org_id}"
    if test_agent:
        url += "&" + urlencode({"el_agent": test_agent})
    return url


# ---------------------------------------------------------------------------
# The bridge
# ---------------------------------------------------------------------------


def _silence(payload_b64: str) -> str:
    """Same-length μ-law silence (0xFF) for a dropped frame, so ElevenLabs' audio clock keeps running."""
    import base64  # noqa: PLC0415

    try:
        n = len(base64.b64decode(payload_b64))
    except Exception:  # noqa: BLE001
        n = 160
    return base64.b64encode(b"\xff" * n).decode()


class _FillerGate:
    """Decides which caller frames ElevenLabs hears while the agent is speaking.

    ``process`` returns the payloads to forward now (possibly none, possibly a
    released backlog). Outside agent speech everything passes straight through.
    """

    def __init__(self) -> None:
        from apps.api.channels.voice.local_vad import SPEECH_PROB, LocalVAD  # noqa: PLC0415

        self._vad = LocalVAD()
        self._speech_prob = SPEECH_PROB
        self._held: list[str] = []
        self._held_s = 0.0
        self._voiced_s = 0.0
        self._quiet_s = 0.0
        self._passing = False  # a real interruption was released; pass until the agent stops
        self.dropped_bursts = 0
        self.released = 0

    @staticmethod
    def _seconds(payload_b64: str) -> float:
        return (len(payload_b64) * 3 // 4) / _ULAW_BYTES_PER_SECOND

    def _reset(self) -> None:
        self._held, self._held_s, self._voiced_s, self._quiet_s = [], 0.0, 0.0, 0.0

    def process(self, payload: str, *, agent_speaking: bool, first_turn: bool) -> list[str]:
        self._vad.feed(payload)  # always, so the noise floor keeps adapting
        if not agent_speaking:
            out = self._held + [payload]  # the agent just stopped: what was held is the caller's turn
            self._reset()
            self._passing = False
            return out
        if self._passing:
            return [payload]

        seconds = self._seconds(payload)
        voiced = self._vad.last_prob >= self._speech_prob
        if not voiced and not self._held:
            return [_silence(payload)]  # quiet line while the agent talks: nothing to judge

        self._held.append(payload)
        self._held_s += seconds
        if voiced:
            self._voiced_s += seconds
            self._quiet_s = 0.0
        else:
            self._quiet_s += seconds

        bar = _GREETING_REAL_SPEECH_SECONDS if first_turn else _REAL_SPEECH_SECONDS
        if self._voiced_s >= bar:
            out = self._held  # a real interruption: ElevenLabs hears it from its first syllable
            self._reset()
            self._passing = True
            self.released += 1
            return out
        if self._quiet_s >= _BURST_END_SILENCE_SECONDS or self._held_s >= _MAX_HOLD_SECONDS:
            out = [_silence(p) for p in self._held]  # a back-channel: ElevenLabs hears silence
            self._reset()
            self.dropped_bursts += 1
            return out
        return []


@dataclass
class _Bridge:
    call_uuid: str
    org_id: UUID
    agent_id: str
    api_key: str
    caller: str
    campaign_target_id: str
    conversation_id: str | None = None
    playback_end: float = 0.0
    ended_by: str = ""  # "agent" | "caller" | "error"
    started_at: float = 0.0
    override: dict[str, Any] | None = None
    agent_spoke: bool = False  # the agent has played audio at least once
    first_turn_done: bool = False  # ... and finished that first turn
    live: asyncio.Queue[tuple[str, str] | None] | None = None  # lines to store as they are spoken
    live_task: asyncio.Task[None] | None = None
    ids: tuple[UUID, UUID] | None = None  # (conversation, user) once opened
    agent_ws: Any = None
    advice_task: asyncio.Task[None] | None = None


async def _load_org(org_id: UUID) -> Any:
    from apps.api.db.models.org import Org  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        return await db.get(Org, org_id)


async def _hangup_plivo(org: Any, call_uuid: str) -> str:
    from apps.api.channels.voice import plivo_client  # noqa: PLC0415
    from apps.api.core.org_credentials import resolve_plivo_credentials  # noqa: PLC0415

    creds = resolve_plivo_credentials(org)
    if creds is None or not call_uuid:
        return "no_credentials"
    return await plivo_client.hangup_call(creds, call_uuid)


def _connect_agent(url: str) -> Any:
    """Indirection so tests can swap in a fake agent socket."""
    return websockets.connect(url, max_size=None, open_timeout=10, ping_interval=None)


def _initiation_message(bridge: _Bridge) -> dict[str, Any]:
    variables: dict[str, Any] = {
        "org_id": str(bridge.org_id),
        "campaign_target_id": bridge.campaign_target_id,
        "customer_phone": bridge.caller,
    }
    token = tool_token(bridge.org_id)
    if token:
        variables[TOOL_TOKEN_VARIABLE] = token
    message: dict[str, Any] = {"type": "conversation_initiation_client_data", "dynamic_variables": variables}
    if bridge.override:
        message["conversation_config_override"] = bridge.override
    return message


def _allowed_overrides(agent: dict[str, Any]) -> tuple[bool, bool]:
    """(prompt override allowed, first_message override allowed) on this agent."""
    allowed = (
        ((agent.get("platform_settings") or {}).get("overrides") or {}).get("conversation_config_override") or {}
    ).get("agent") or {}
    return bool((allowed.get("prompt") or {}).get("prompt")), bool(allowed.get("first_message"))


async def _agent_script(org_id: UUID, external_agent_id: str) -> Any:
    """The Script row attached to this org's VoiceAgent card, if any."""
    from apps.api.db.models.script import Script  # noqa: PLC0415
    from apps.api.db.models.voice_agent import VoiceAgent  # noqa: PLC0415

    async with AsyncSessionLocal() as db:
        script_id = (
            await db.execute(
                select(VoiceAgent.script_id)
                .where(VoiceAgent.org_id == org_id, VoiceAgent.external_agent_id == external_agent_id)
                .limit(1)
            )
        ).scalar_one_or_none()
        return await db.get(Script, script_id) if script_id else None


async def _build_instructions(bridge: _Bridge, script: Any) -> str:
    """The exact instructions the OpenAI voice agent would get for this call."""
    from apps.api.channels.voice.call_instructions import system_instructions  # noqa: PLC0415

    target = None
    if bridge.campaign_target_id:
        with contextlib.suppress(ValueError):
            target = UUID(bridge.campaign_target_id)
    return await system_instructions(target, bridge.org_id, bridge.caller, script=script)


async def _write_live_transcript(bridge: _Bridge, log: Any) -> None:
    """Open the call's conversation, then store each line in the order spoken.

    Its own task and queue, so database writes never delay audio and a quick
    hangup (which cancels the pumps) can't cancel them.
    """
    from apps.api.channels.voice.providers.elevenlabs import webhook_handler  # noqa: PLC0415

    assert bridge.live is not None
    try:
        target = UUID(bridge.campaign_target_id) if bridge.campaign_target_id else None
        conversation_id, user_id = await webhook_handler.open_call_conversation(
            bridge.org_id, bridge.caller, bridge.conversation_id or "", bridge.call_uuid, target
        )
    except Exception:  # noqa: BLE001 — never drop the call over bookkeeping
        log.warning("elevenlabs_stream_conversation_open_failed", exc_info=True)
        return
    bridge.ids = (conversation_id, user_id)

    lines, last_agent_line = 0, None
    while (item := await bridge.live.get()) is not None:
        role, text = item
        try:
            if role == "correction":
                if last_agent_line is not None:
                    await webhook_handler.correct_live_line(bridge.org_id, user_id, last_agent_line, text)
                continue
            message_id = await webhook_handler.save_live_line(
                bridge.org_id, conversation_id, user_id, role, text
            )
            lines += 1
            if role == "assistant":
                last_agent_line = message_id
        except Exception:  # noqa: BLE001 — the final transcript still arrives after the call
            log.warning("elevenlabs_stream_live_line_failed", exc_info=True)
    log.info("elevenlabs_stream_live_transcript", lines=lines)


async def _advise(bridge: _Bridge, text: str, log: Any) -> None:
    """Conversation-engine guidance for orgs on live voice mode, sent to the
    agent as background context. It never interrupts and runs no action."""
    from apps.api.core.conversation import voice_decision  # noqa: PLC0415

    if bridge.ids is None:
        return
    try:
        conversation_id, user_id = bridge.ids
        advice = await voice_decision.advise_external_agent(bridge.org_id, user_id, conversation_id, text)
        if advice and bridge.agent_ws is not None:
            await bridge.agent_ws.send(json.dumps({"type": "contextual_update", "text": advice}))
            log.info("elevenlabs_stream_guidance_sent")
    except Exception:  # noqa: BLE001 — guidance is optional
        log.warning("elevenlabs_stream_guidance_failed", exc_info=True)


def _start_advice(bridge: _Bridge, text: str, log: Any) -> None:
    if not settings.conversation_voice_live:
        return
    if bridge.advice_task is not None:
        bridge.advice_task.cancel()  # the caller has moved on
    bridge.advice_task = asyncio.create_task(_advise(bridge, text, log))


def _live_line(msg: dict[str, Any]) -> tuple[str, str] | None:
    """(role, text) from a transcript event of the agent socket, else None."""
    for kind, key, field, role in (
        ("user_transcript", "user_transcription_event", "user_transcript", "user"),
        ("agent_response", "agent_response_event", "agent_response", "assistant"),
        ("agent_response_correction", "agent_response_correction_event", "corrected_agent_response", "correction"),
    ):
        if msg.get("type") == kind:
            text = str((msg.get(key) or {}).get(field) or "").strip()
            return (role, text) if text else None
    return None


async def _campaign_greeting(bridge: _Bridge, org: Any) -> str | None:
    """An opening line derived from the campaign's own script, or None when the
    campaign has none (the org greeting then applies)."""
    if not bridge.campaign_target_id:
        return None
    from apps.api.channels.voice.greeting_text import derive_script_greeting  # noqa: PLC0415
    from apps.api.db.models.call_campaign import CallCampaign  # noqa: PLC0415
    from apps.api.db.models.campaign_target import CampaignTarget  # noqa: PLC0415
    from apps.api.db.models.script import Script  # noqa: PLC0415

    try:
        async with AsyncSessionLocal() as db:
            target = await db.get(CampaignTarget, UUID(bridge.campaign_target_id))
            if target is None or target.org_id != bridge.org_id:
                return None
            campaign = await db.get(CallCampaign, target.campaign_id)
            if campaign is None or campaign.script_id is None:
                return None
            script = await db.get(Script, campaign.script_id)
        if script is None:
            return None
        return await derive_script_greeting(
            script.content, effective_brand(org), settings.voice_greeting_ai_disclosure
        )
    except Exception:  # noqa: BLE001 — a greeting must never fail a call
        logger.warning("elevenlabs_stream_campaign_greeting_failed", exc_info=True)
        return None


async def call_overrides(bridge: _Bridge, org: Any, agent: dict[str, Any] | None, log: Any) -> dict[str, Any] | None:
    """Per-call ``conversation_config_override`` for parity with the OpenAI agent, or None."""
    if agent is None:
        return None
    prompt_ok, greeting_ok = _allowed_overrides(agent)
    if not prompt_ok and not greeting_ok:
        log.warning("elevenlabs_stream_overrides_not_allowed", hint="Sync the agent to enable per-call instructions")
        return None
    override: dict[str, Any] = {}
    if prompt_ok:
        try:
            script = await _agent_script(bridge.org_id, bridge.agent_id)
            override["prompt"] = {"prompt": await _build_instructions(bridge, script)}
        except Exception:  # noqa: BLE001 — fall back to the agent's own prompt, never fail the call
            log.warning("elevenlabs_stream_instructions_failed", exc_info=True)
    greeting = ""
    if greeting_ok:
        greeting = (await _campaign_greeting(bridge, org) or getattr(org, "voice_greeting", None) or "").strip()
    if greeting:
        override["first_message"] = greeting
    return {"agent": override} if override else None


async def _record_call_seconds(bridge: _Bridge, seconds: float, log: Any) -> None:
    """Meter the call like the OpenAI bridge's end-of-call voice_seconds event (idempotent per call)."""
    if not bridge.call_uuid or seconds <= 0:
        return
    from apps.api.core.usage import deterministic_event_id, record_usage  # noqa: PLC0415

    try:
        async with AsyncSessionLocal() as db:
            await record_usage(
                db,
                organization_id=bridge.org_id,
                event_id=deterministic_event_id("voice_call_ended", bridge.call_uuid),
                service="voice",
                usage_type="voice_seconds",
                quantity=round(seconds, 2),
                unit="seconds",
                provider="plivo",
                source="elevenlabs_stream",
                request_id=bridge.call_uuid,
                metadata={
                    "engine": "elevenlabs_agents",
                    "conversation_id": bridge.conversation_id,
                    **({"campaign": True} if bridge.campaign_target_id else {}),
                },
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        log.warning("elevenlabs_stream_usage_failed", exc_info=True)


async def _caller_to_agent(call_ws: WebSocket, agent_ws: Any, bridge: _Bridge, log: Any) -> None:
    gate = _FillerGate() if settings.elevenlabs_stream_filler_gate else None
    try:
        await _pump_caller(call_ws, agent_ws, bridge, gate, log)
    finally:
        if gate is not None:
            log.info("elevenlabs_stream_gate", dropped_bursts=gate.dropped_bursts, released=gate.released)


async def _pump_caller(call_ws: WebSocket, agent_ws: Any, bridge: _Bridge, gate: Any, log: Any) -> None:
    while True:
        try:
            raw = await call_ws.receive_text()
        except WebSocketDisconnect:
            bridge.ended_by = bridge.ended_by or "caller"
            return
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        event = msg.get("event")
        if event == "media":
            payload = (msg.get("media") or {}).get("payload")
            if not payload:
                continue
            if gate is None:
                await agent_ws.send(json.dumps({"user_audio_chunk": payload}))
                continue
            speaking = time.monotonic() < bridge.playback_end
            if bridge.agent_spoke and not speaking:
                bridge.first_turn_done = True
            for chunk in gate.process(payload, agent_speaking=speaking, first_turn=not bridge.first_turn_done):
                await agent_ws.send(json.dumps({"user_audio_chunk": chunk}))
        elif event == "start":
            log.info("elevenlabs_stream_call_started", stream_id=(msg.get("start") or {}).get("streamId"))
        elif event == "stop":
            bridge.ended_by = bridge.ended_by or "caller"
            return


async def _agent_to_caller(call_ws: WebSocket, agent_ws: Any, bridge: _Bridge, log: Any) -> None:
    async for raw in agent_ws:
        try:
            msg = json.loads(raw)
        except (ValueError, TypeError):
            continue
        kind = msg.get("type")
        if kind == "audio":
            payload = (msg.get("audio_event") or {}).get("audio_base_64")
            if payload:
                await call_ws.send_text(
                    json.dumps(
                        {
                            "event": "playAudio",
                            "media": {"contentType": "audio/x-mulaw", "sampleRate": 8000, "payload": payload},
                        }
                    )
                )
                seconds = (len(payload) * 3 // 4) / _ULAW_BYTES_PER_SECOND
                bridge.playback_end = max(bridge.playback_end, time.monotonic()) + seconds
                bridge.agent_spoke = True
        elif (line := _live_line(msg)) is not None:
            if bridge.live is not None:
                bridge.live.put_nowait(line)
            if line[0] == "user":
                _start_advice(bridge, line[1], log)
        elif kind == "interruption":
            await call_ws.send_text(json.dumps({"event": "clearAudio"}))
            bridge.playback_end = 0.0
        elif kind == "ping":
            event_id = (msg.get("ping_event") or {}).get("event_id")
            await agent_ws.send(json.dumps({"type": "pong", "event_id": event_id}))
        elif kind == "conversation_initiation_metadata":
            meta = msg.get("conversation_initiation_metadata_event") or {}
            bridge.conversation_id = meta.get("conversation_id")
            if bridge.conversation_id and bridge.caller and bridge.live is None:
                bridge.live = asyncio.Queue()
                bridge.live_task = asyncio.create_task(_write_live_transcript(bridge, log))
            formats = (meta.get("user_input_audio_format"), meta.get("agent_output_audio_format"))
            log.info("elevenlabs_stream_conversation", conversation_id=bridge.conversation_id, formats=formats)
            if formats != (AUDIO_FORMAT, AUDIO_FORMAT):
                log.error(
                    "elevenlabs_stream_audio_format_mismatch",
                    expected=AUDIO_FORMAT,
                    formats=formats,
                    hint="Sync the agent again: Plivo-via-Veerox needs ulaw_8000 in and out",
                )
    bridge.ended_by = bridge.ended_by or "agent"


# Last settings read per agent, so one failed read doesn't drop the call's instructions.
_agent_settings: dict[str, dict[str, Any]] = {}


async def _safe_get_agent(api_key: str, agent_id: str, log: Any) -> dict[str, Any] | None:
    for attempt in (1, 2):
        try:
            agent = await el_client.get_agent(api_key, agent_id)
        except Exception:  # noqa: BLE001
            log.warning("elevenlabs_stream_get_agent_failed", attempt=attempt, exc_info=True)
            continue
        if agent:
            _agent_settings[agent_id] = agent
        return agent
    # Never read: skip the overrides (the call then runs on the agent's stored prompt).
    return _agent_settings.get(agent_id)


async def run_bridge(call_ws: WebSocket, bridge: _Bridge, org: Any) -> None:
    log = logger.bind(call_uuid=bridge.call_uuid, org_id=str(bridge.org_id))
    bridge.started_at = time.monotonic()
    try:
        signed, agent_config = await asyncio.gather(
            el_client.get_signed_url(bridge.api_key, bridge.agent_id),
            _safe_get_agent(bridge.api_key, bridge.agent_id, log),
        )
        bridge.override = await call_overrides(bridge, org, agent_config, log)
        async with _connect_agent(signed) as agent_ws:
            await agent_ws.send(json.dumps(_initiation_message(bridge)))
            bridge.agent_ws = agent_ws
            tasks = [
                asyncio.create_task(_caller_to_agent(call_ws, agent_ws, bridge, log)),
                asyncio.create_task(_agent_to_caller(call_ws, agent_ws, bridge, log)),
            ]
            limit = settings.voice_max_call_seconds or None  # 0 = no limit
            done, pending = await asyncio.wait(tasks, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                bridge.ended_by = "error"  # hang up: the call hit the maximum length
                log.warning("elevenlabs_stream_max_duration")
            for task in pending:
                task.cancel()
            for task in pending:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            for task in done:
                if task.exception() is not None and not isinstance(
                    task.exception(), websockets.ConnectionClosed
                ):
                    log.warning("elevenlabs_stream_pump_error", error=repr(task.exception()))
    except Exception as exc:  # noqa: BLE001 — never leave the caller on a dead line
        bridge.ended_by = "error"
        log.error("elevenlabs_stream_failed", error_type=type(exc).__name__, error=str(exc)[:200])

    if bridge.advice_task is not None:
        bridge.advice_task.cancel()
    if bridge.live is not None and bridge.live_task is not None:
        bridge.live.put_nowait(None)
        await bridge.live_task
    call_seconds = time.monotonic() - bridge.started_at
    log.info(
        "elevenlabs_stream_ended",
        ended_by=bridge.ended_by,
        conversation_id=bridge.conversation_id,
        seconds=round(call_seconds, 1),
        per_call_instructions=bool(bridge.override and bridge.override["agent"].get("prompt")),
    )
    await _record_call_seconds(bridge, call_seconds, log)
    if bridge.ended_by in ("agent", "error"):
        # Let the farewell finish playing, then end the phone call (keepCallAlive
        # would otherwise hold the line open in silence).
        tail = min(max(bridge.playback_end - time.monotonic(), 0.0) + 0.5, _MAX_TAIL_WAIT_SECONDS)
        await asyncio.sleep(tail)
        result = await _hangup_plivo(org, bridge.call_uuid)
        log.info("elevenlabs_stream_hangup", result=result)

    if bridge.conversation_id:
        task = asyncio.create_task(save_conversation_later(bridge.api_key, bridge.conversation_id))
        _background.add(task)
        task.add_done_callback(_background.discard)


async def save_conversation_later(api_key: str, conversation_id: str) -> None:
    """Fetch the finished conversation and save it like a post-call webhook would."""
    from apps.api.channels.voice.providers.elevenlabs.webhook_handler import (  # noqa: PLC0415
        persist_transcription,
    )

    log = logger.bind(conversation_id=conversation_id)
    waited = 0.0
    while waited <= _POSTCALL_MAX_WAIT_SECONDS:
        await asyncio.sleep(_POSTCALL_POLL_SECONDS)
        waited += _POSTCALL_POLL_SECONDS
        try:
            data = await el_client.get_conversation(api_key, conversation_id)
        except Exception:  # noqa: BLE001
            log.warning("elevenlabs_stream_fetch_conversation_failed", exc_info=True)
            continue
        if not data or data.get("status") not in ("done", "failed"):
            continue
        try:
            await persist_transcription(data)
        except Exception as exc:  # noqa: BLE001
            log.warning("elevenlabs_stream_save_failed", error_type=type(exc).__name__, error=str(exc)[:200])
        return
    log.warning("elevenlabs_stream_conversation_never_finished")


@router.websocket(STREAM_PATH)
async def elevenlabs_stream(ws: WebSocket) -> None:
    q = ws.query_params
    params = {k: q.get(k, "") for k in ("call_uuid", "org_id", "agent", "from", "campaign_target_id")}
    if not verify_stream_signature(params, q.get("sig", "")):
        logger.warning("elevenlabs_stream_bad_signature", call_uuid=params["call_uuid"])
        await ws.close(code=4403)
        return
    try:
        org_id = UUID(params["org_id"])
    except ValueError:
        await ws.close(code=4400)
        return

    await ws.accept()
    org = await _load_org(org_id)
    api_key = resolve_api_key(org) if org is not None else None
    if org is None or not api_key:
        logger.error("elevenlabs_stream_org_unavailable", org_id=params["org_id"])
        await _hangup_plivo(org, params["call_uuid"])
        await ws.close()
        return

    bridge = _Bridge(
        call_uuid=params["call_uuid"],
        org_id=org_id,
        agent_id=params["agent"],
        api_key=api_key,
        caller=params["from"],
        campaign_target_id=params["campaign_target_id"],
    )
    slot = f"el#{params['call_uuid'] or id(ws)}"
    if not capacity.admit(slot):
        logger.warning("elevenlabs_stream_at_capacity", **capacity.snapshot())
        await _hangup_plivo(org, params["call_uuid"])
        await ws.close()
        return
    try:
        await run_bridge(ws, bridge, org)
    finally:
        capacity.release(slot)
    with contextlib.suppress(Exception):
        await ws.close()
