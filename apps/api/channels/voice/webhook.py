"""Voice answer webhook — bridges the call audio to the realtime stream.

Plivo or Twilio (see channels/voice/failover.py) fetches this endpoint when
a call is answered and executes whatever markup we return. Both get a
**bidirectional** mu-law (8 kHz) audio stream to ``/voice/stream`` — the
realtime bridge (``channels/voice/realtime_bridge.py``) then pipes audio
between the caller and the OpenAI Realtime API — but the markup dialect and
the outbound WebSocket message shapes differ per provider, so this endpoint
detects which one is asking (Twilio's POST body carries ``CallSid`` +
``AccountSid``; Plivo's carries ``CallUUID``) and responds accordingly.

The caller's number + call ID + provider are passed through on the WebSocket
URL's query string so the bridge can resolve the caller to a User row, tag
the conversation, and speak the right dialect back.

Twilio side is unverified against a real account — see
channels/voice/twilio_client.py's module docstring.
"""

from __future__ import annotations

import re
import time
from urllib.parse import parse_qs, urlencode
from uuid import UUID

import structlog
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import Response

from sqlalchemy import select

from apps.api import pilot
from apps.api.channels.voice import adapter as voice_adapter
from apps.api.channels.voice import compliance
from apps.api.channels.voice import plivo_client as voice_plivo
from apps.api.channels.voice import signature
from apps.api.channels.voice import twilio_client as voice_twilio
from apps.api.channels.voice.latency import startup_mark
from apps.api.channels.voice.realtime_bridge import mark_inbound_call, start_precall_connect
from apps.api.config import settings
from apps.api.core.org_credentials import resolve_plivo_credentials, resolve_twilio_credentials
from apps.api.core.usage import deterministic_event_id, record_usage
from apps.api.db.models.conversation import Conversation
from apps.api.db.models.org import Org
from apps.api.db.models.org_phone_number import OrgPhoneNumber
from apps.api.db.models.user import User
from apps.api.db.session import AsyncSessionLocal
from apps.api.workers import campaign_dialer

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/voice", tags=["voice"])


def _xml_escape(value: str) -> str:
    """Escape the five XML predefined entities for safe attribute/text use."""
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _ws_stream_url(
    caller: str,
    call_uuid: str,
    campaign_target_id: str | None = None,
    org_id: str | None = None,
    provider: str = "plivo",
) -> str:
    """Build the ``wss://`` URL Plivo/Twilio streams to, carrying caller context.

    Scheme is derived from ``PUBLIC_BASE_URL`` (https -> wss, http -> ws). The
    bridge reads ``from`` / ``call_uuid`` / ``campaign_target_id`` / ``org_id`` /
    ``provider`` from the query string — ``provider`` is what tells it which
    outbound message dialect to speak back (see realtime_bridge.py).
    """
    base = settings.public_base_url.rstrip("/")
    if base.startswith("https://"):
        ws_base = "wss://" + base[len("https://") :]
    elif base.startswith("http://"):
        ws_base = "ws://" + base[len("http://") :]
    else:
        ws_base = "wss://" + base
    params = {"from": caller, "call_uuid": call_uuid, "provider": provider}
    if campaign_target_id:
        params["campaign_target_id"] = campaign_target_id
    if org_id:
        params["org_id"] = org_id
    # Lets /voice/stream tell a stream our answer webhook sent from one anybody opened. Nothing is added when signatures are off.
    params.update(signature.issue_stream_params(call_uuid, caller, org_id, campaign_target_id, provider))
    qs = urlencode(params)
    return f"{ws_base}/voice/stream?{qs}"


def _ws_stream_base_url() -> str:
    """Same scheme derivation as ``_ws_stream_url`` but with no query string.

    Twilio's ``<Connect><Stream>`` drops the ``url`` attribute's query string
    when it opens the actual WebSocket (confirmed against a live call —
    ``ws.query_params`` on the other end come back empty), unlike Plivo which
    preserves it. Twilio's supported alternative is nested ``<Parameter>``
    tags, delivered in the ``start`` event's ``start.customParameters`` — see
    the Twilio branch of ``answer`` below and ``realtime_bridge.voice_stream``,
    which reads them from there instead.
    """
    base = settings.public_base_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://") :] + "/voice/stream"
    if base.startswith("http://"):
        return "ws://" + base[len("http://") :] + "/voice/stream"
    return "wss://" + base + "/voice/stream"


def _normalize_phone(value: str) -> str:
    """Digits only, no `+` — the stored convention for `OrgPhoneNumber.phone_number`
    (see channels/voice/org_numbers.py::replace_org_phone_numbers, which
    normalizes the same way on save) so lookups here are a plain equality check."""
    return re.sub(r"\D", "", value or "")


async def _resolve_org_by_number(to_number: str | None, is_twilio: bool) -> str | None:
    """The org that owns this inbound call's dialed number, if any.

    Matches against *any* of the org's OrgPhoneNumber rows for the provider
    that routed the call (not just its default one) — an org can have
    several dedicated numbers per provider (see db/models/org_phone_number.py).

    Only meaningful for calls Plivo/Twilio route to us unprompted (a real
    inbound call) — an admin/campaign-placed outbound call already carries
    its own ``org_id`` on the answer_url and takes priority over this (see
    ``answer`` below), same as ``channels/whatsapp/adapter.py``'s WABA-number
    lookup for the equivalent WhatsApp gap.
    """
    if not to_number:
        return None
    normalized = _normalize_phone(to_number)
    if not normalized:
        return None
    provider = "twilio" if is_twilio else "plivo"
    async with AsyncSessionLocal() as db:
        org_id = (
            await db.execute(
                select(OrgPhoneNumber.org_id).where(
                    OrgPhoneNumber.provider == provider, OrgPhoneNumber.phone_number == normalized
                )
            )
        ).scalar_one_or_none()
    return str(org_id) if org_id else None


async def _resolve_org_by_last_contact(caller: str) -> str | None:
    """Fallback for a real inbound call to a number no org owns as a
    dedicated line (multiple orgs can share the platform's default number
    when neither has provisioned their own) — the dialed number alone can't
    say whose call this is. If this caller already has a voice history with
    a specific org (an earlier outbound campaign/admin call, or a past
    inbound call that *did* resolve), route back to that org's script
    instead of the static ``settings.default_org_id`` fallback further down
    the chain, which would otherwise ignore any real relationship this lead
    already has with an org.

    Matches on ``User.phone`` using the same normalization the voice adapter
    stores it with (leading ``+`` kept) — NOT this module's own
    ``_normalize_phone`` (digit-only), which is for matching ``Org``'s
    dedicated-number columns instead.
    """
    normalized = voice_adapter._normalize_phone(caller)
    if not normalized:
        return None
    async with AsyncSessionLocal() as db:
        stmt = (
            select(User.org_id)
            .join(Conversation, Conversation.user_id == User.id)
            .where(User.phone == normalized, Conversation.channel == "voice")
            .order_by(Conversation.started_at.desc())
            .limit(1)
        )
        org_id = (await db.execute(stmt)).scalar_one_or_none()
    return str(org_id) if org_id else None


async def _org_plivo_tokens(request: Request) -> list[str]:
    """The Plivo token of the org named on the URL (``org_id``), if that org has its own Plivo account."""
    raw = request.query_params.get("org_id")
    if not raw:
        return []
    try:
        org_uuid = UUID(raw)
    except ValueError:
        return []
    async with AsyncSessionLocal() as db:
        creds = resolve_plivo_credentials(await db.get(Org, org_uuid))
    return [creds.auth_token] if creds is not None else []


async def _call_params(request: Request) -> dict[str, str]:
    """Read Plivo's call params from POST form-body or GET query string.

    Parsed manually (urllib) to avoid a hard dependency on ``python-multipart``
    just for a flat urlencoded body.
    """
    if request.method == "POST":
        raw = (await request.body()).decode("utf-8", "ignore")
        return {k: v[0] for k, v in parse_qs(raw).items()}
    return dict(request.query_params)


async def _after_answer(
    *, call_uuid: str, org_id: str, caller: str, provider: str, is_outbound: bool, is_twilio: bool
) -> None:
    """Work that follows an answered call but must not delay the markup we return: the call-started usage event and the
    org's recording decision (which starts provider-side recording only when its policy says to). The recording decision
    comes first because it is time-sensitive; a slow usage write must not delay it. Never raises."""
    try:
        callback_url = f"{settings.public_base_url.rstrip('/')}/voice/recording-callback"
        async with AsyncSessionLocal() as db:
            org_record = await db.get(Org, UUID(org_id))
        # The org's recording policy for this caller's region (NULL = the legacy behaviour: record
        # every call). "consent" and "off" never start recording here; consent is asked on the call.
        policy = compliance.resolve_recording_policy(
            org_record.voice_compliance if org_record is not None else None, caller
        )
        if not policy.records_automatically:
            logger.info("voice_recording_not_started", call_uuid=call_uuid, mode=policy.mode)
        elif is_twilio:
            twilio_creds = resolve_twilio_credentials(org_record)
            if voice_twilio.is_configured(twilio_creds):
                await voice_twilio.start_recording(twilio_creds, call_uuid, callback_url)
        else:
            plivo_creds = resolve_plivo_credentials(org_record)
            if voice_plivo.is_configured(plivo_creds):
                await voice_plivo.start_recording(plivo_creds, call_uuid, callback_url)
    except Exception:  # noqa: BLE001 - a recording problem must never reach the call
        logger.exception("recording_decision_failed", call_uuid=call_uuid)
    try:
        async with AsyncSessionLocal() as usage_db:
            await record_usage(
                usage_db,
                organization_id=UUID(org_id),
                event_id=deterministic_event_id("voice_call_started", call_uuid),
                service="voice",
                usage_type="ai_request_count",
                quantity=1,
                unit="calls",
                provider=provider,
                source="voice_webhook",
                request_id=call_uuid,
                metadata={"direction": "outbound" if is_outbound else "inbound"},
            )
            await usage_db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("usage_metering_failed", call_uuid=call_uuid)


@router.api_route("/answer", methods=["GET", "POST"])
async def answer(request: Request, background: BackgroundTasks) -> Response:
    """Return the markup executed when a call is answered — Plivo XML or
    TwiML depending on which provider is asking.

    Twilio's POST body carries ``CallSid`` + ``AccountSid`` and never
    ``CallUUID``; Plivo's carries ``CallUUID``. That distinction is reliable
    enough to branch on without needing the provider explicit anywhere else
    in the request.
    """
    received_at = time.monotonic()
    rejected = await signature.guard(request, "answer", lambda: _org_plivo_tokens(request))
    if rejected is not None:
        return rejected
    params = await _call_params(request)
    is_twilio = "CallSid" in params and "CallUUID" not in params
    call_uuid = params.get("CallUUID") or params.get("call_uuid") or params.get("CallSid") or ""
    startup_mark(call_uuid, "answer_received", at=received_at)
    startup_mark(call_uuid, "ticket_checked")
    # Set by the campaign dialer on the answer_url it gives the provider (the
    # provider's own POST body never carries it) — always present in the URL
    # query string regardless of request method.
    campaign_target_id = request.query_params.get("campaign_target_id")
    # Set by routers/admin.py's outbound_call on the answer_url it gives the
    # provider for a dashboard-placed single call (campaign calls resolve
    # their org from the campaign itself instead — see
    # realtime_bridge._resolve_org_id).
    org_id = request.query_params.get("org_id")
    # For a call we placed ourselves (single admin call or campaign dialer —
    # either sets org_id/campaign_target_id on the answer_url), the provider's
    # ``From`` is our own Plivo/Twilio number and ``To`` is the actual person
    # we called — using ``From`` here would resolve every such caller to our
    # own business number (wrong User, wrong phone for any later WhatsApp
    # send). A genuine inbound call has neither set, and ``From`` there really
    # is the caller.
    is_outbound = bool(org_id or campaign_target_id)
    if is_outbound:
        caller = params.get("To") or params.get("to") or "unknown"
    else:
        caller = params.get("From") or params.get("from") or "unknown"
    try:
        # Pilot mode only: the other party must be an allowlisted test phone, inbound or outbound, so a stranger
        # who dials the shared number is hung up on before anything is connected or recorded. No-op elsewhere.
        pilot.check_number_allowed(caller, what="call")
    except pilot.PilotBlocked:
        logger.warning("pilot_call_rejected", call_uuid=call_uuid)
        return Response(
            content='<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>',
            media_type="application/xml",
        )
    if not org_id and not campaign_target_id:
        # A real inbound call — nothing in the URL says which org, so look up
        # the dialed number's owner instead.
        to_number = params.get("To") or params.get("to")
        org_id = await _resolve_org_by_number(to_number, is_twilio)
        if org_id is None:
            # Dialed number isn't any org's dedicated line (orgs sharing the
            # platform default) — prefer whichever org last actually talked
            # to this caller over the static platform-default fallback
            # further down the chain (realtime_bridge._resolve_org_id).
            org_id = await _resolve_org_by_last_contact(caller)

    provider = "twilio" if is_twilio else "plivo"

    # ElevenLabs Agents over Plivo's Voice API ("plivo_stream"): stream this call to
    # the ElevenLabs bridge instead of the OpenAI one. None = the normal path below.
    if not is_twilio:
        from apps.api.channels.voice.providers.elevenlabs import stream_bridge  # noqa: PLC0415

        el_xml = await stream_bridge.answer_xml(
            org_id=org_id,
            call_uuid=call_uuid,
            caller=caller,
            campaign_target_id=campaign_target_id,
            test_agent=request.query_params.get("el_agent"),
        )
        if el_xml is not None:
            if call_uuid and org_id:
                background.add_task(
                    _after_answer, call_uuid=call_uuid, org_id=org_id, caller=caller, provider=provider,
                    is_outbound=is_outbound, is_twilio=is_twilio,
                )
            startup_mark(call_uuid, "answer_served")
            return Response(content=el_xml, media_type="application/xml")

    # Usage metering (req §6) and the recording decision need the database, which on a slow link costs more than the
    # whole rest of this handler. Neither changes the answer we return, so both run after the response has been sent
    # (see ``_after_answer``): the caller is not kept waiting for a bookkeeping write.
    provider = "twilio" if is_twilio else "plivo"

    # Start connecting to OpenAI right now, well before Plivo/Twilio even
    # opens the media stream — see realtime_bridge.py's
    # start_precall_connect/claim_precall_connect for the handoff. Purely
    # additive: harmless if never claimed (self-expires), and voice_stream
    # falls back to connecting fresh exactly as before if this wasn't
    # called or didn't finish in time.
    if (
        not is_outbound
        and settings.voice_listen_first_inbound
        and not settings.voice_greeting_first_inbound
    ):
        mark_inbound_call(call_uuid)
    start_precall_connect(
        call_uuid,
        UUID(campaign_target_id) if campaign_target_id else None,
        UUID(org_id) if org_id else None,
        remote_number=caller,
    )

    if is_twilio:
        # No query string here — Twilio drops it (see _ws_stream_base_url).
        # Everything the bridge needs travels as <Parameter> tags instead,
        # delivered in the "start" event's customParameters.
        ws_url = _ws_stream_base_url()
        param_tags = (
            f'<Parameter name="from" value="{_xml_escape(caller)}" />'
            f'<Parameter name="call_uuid" value="{_xml_escape(call_uuid)}" />'
            '<Parameter name="provider" value="twilio" />'
        )
        if campaign_target_id:
            param_tags += f'<Parameter name="campaign_target_id" value="{_xml_escape(campaign_target_id)}" />'
        if org_id:
            param_tags += f'<Parameter name="org_id" value="{_xml_escape(org_id)}" />'
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            f'<Connect><Stream url="{_xml_escape(ws_url)}">{param_tags}</Stream></Connect>'
            # Twilio resumes TwiML execution here if the Stream connection
            # ends for any reason (bridge crash, network blip) instead of
            # ending the call outright — with nothing after </Connect>,
            # Twilio just hangs up silently, which reads to the caller as an
            # unexplained cut. A brief apology + hangup at least gives them
            # a reason instead of dead air/silence. Plivo's own
            # keepCallAlive="true" (see the branch below) already leaves the
            # PSTN leg open rather than closing it, so this is Twilio-only.
            "<Say>Sorry, we're having a connection issue. Please try calling "
            "again in a moment.</Say><Hangup/>"
            "</Response>"
        )
        logger.info("twilio_answer_served", caller=caller, call_uuid=call_uuid)
    else:
        ws_url = _ws_stream_url(caller, call_uuid, campaign_target_id, org_id, provider=provider)
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<Response>"
            '<Stream bidirectional="true" keepCallAlive="true" '
            'contentType="audio/x-mulaw;rate=8000" '
            f'streamTimeout="3600">{_xml_escape(ws_url)}</Stream>'
            # Deliberately no follow-up verb after </Stream>: Plivo resumes
            # XML execution here any time the Stream connection blips (even
            # transiently, e.g. during normal handshake), and a <Hangup/>
            # here was cutting live calls within ~1s of connecting. Rely on
            # keepCallAlive to hold the PSTN leg open instead — only the
            # caller hanging up (or streamTimeout after 1hr) should end it.
            "</Response>"
        )
        logger.info("plivo_answer_served", caller=caller, call_uuid=call_uuid)

    if call_uuid and org_id:
        background.add_task(
            _after_answer, call_uuid=call_uuid, org_id=org_id, caller=caller, provider=provider,
            is_outbound=is_outbound, is_twilio=is_twilio,
        )
    startup_mark(call_uuid, "answer_served")
    return Response(content=xml, media_type="application/xml")


@router.api_route("/campaign-hangup", methods=["GET", "POST"])
async def campaign_hangup(request: Request) -> Response:
    """Plivo posts call-status changes here — set as ``hangup_url`` on calls
    the campaign dialer places (apps/api/workers/campaign_dialer.py). Lets
    the dialer learn a call ended within seconds, covering no-answer/busy/
    failed/dropped calls where ``qualify_lead`` never fires, rather than
    waiting on the dialer's stale-call timeout.
    """
    rejected = await signature.guard(request, "campaign_hangup", lambda: _org_plivo_tokens(request))
    if rejected is not None:
        return rejected
    params = await _call_params(request)
    campaign_target_id = request.query_params.get("campaign_target_id")
    call_status = params.get("CallStatus") or params.get("call_status")

    if campaign_target_id:
        await campaign_dialer.handle_call_ended(campaign_target_id)
        logger.info(
            "plivo_campaign_hangup",
            campaign_target_id=campaign_target_id,
            call_status=call_status,
        )
    else:
        logger.warning("plivo_campaign_hangup_missing_target_id", received_field_count=len(params))

    return Response(status_code=204)


@router.api_route("/recording-callback", methods=["GET", "POST"])
async def recording_callback(request: Request) -> Response:
    """Plivo/Twilio posts here when a recording started in ``answer``
    finishes processing — ``RecordingUrl`` points at the provider's own
    hosted copy of the audio (no storage of our own needed), matched back to
    its Conversation via the call ID.

    Duration units differ: Plivo's ``RecordingDurationMs`` is milliseconds,
    Twilio's ``RecordingDuration`` is whole seconds.
    """
    rejected = await signature.guard(request, "recording_callback", lambda: _org_plivo_tokens(request))
    if rejected is not None:
        return rejected
    params = await _call_params(request)
    call_uuid = (
        params.get("CallUUID")
        or params.get("call_uuid")
        or params.get("CallSid")
        or ""
    )
    recording_url = params.get("RecordingUrl") or params.get("recording_url")
    duration_ms = params.get("RecordingDurationMs") or params.get("recording_duration_ms")
    duration_secs_raw = params.get("RecordingDuration")

    duration_secs = None
    if duration_ms:
        try:
            duration_secs = float(duration_ms) / 1000.0
        except ValueError:
            duration_secs = None
    elif duration_secs_raw:
        try:
            duration_secs = float(duration_secs_raw)
        except ValueError:
            duration_secs = None

    if call_uuid and recording_url:
        found = await voice_adapter.save_call_recording(call_uuid, recording_url, duration_secs)
        logger.info(
            "plivo_recording_callback",
            call_uuid=call_uuid,
            matched=found,
            duration_secs=duration_secs,
        )
    else:
        logger.warning("plivo_recording_callback_missing_fields", received_field_count=len(params))

    return Response(status_code=204)
