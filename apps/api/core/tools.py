"""Tool definitions and handler implementations for the agent loop.

Each handler takes ``db: AsyncSession`` as its first positional argument so
the agent loop can inject a session at call time. Optional ``user_id`` is
also accepted as a kwarg by every handler so the agent layer can pass
caller context where the LLM args alone are insufficient (most notably
``transfer_to_human``, where neither phone nor user_id is in the schema).

Handlers are idempotent where possible — see the Redis-backed dedupe in
``capture_lead`` — per the "Idempotency on tool calls" guidance in
``longrunning/operations/pitfalls.md``.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice import failover as voice_failover
from apps.api.channels.voice.org_numbers import get_default_whatsapp_number_id, get_rotating_numbers
from apps.api.channels.whatsapp import client as wa_client
from apps.api.core.whatsapp_trigger import send_whatsapp_details
from apps.api.config import settings
from apps.api.core.phone import normalize_phone, phone_problem
from apps.api.core.org_credentials import (
    resolve_meta_credentials,
    resolve_plivo_credentials,
    resolve_twilio_credentials,
)
from apps.api.core.plan_limits import is_within_plan_limit
from apps.api.core.usage import deterministic_event_id, record_usage, record_whatsapp_sent
from apps.api.core.whatsapp_render import record_outbound_template, record_outbound_whatsapp
from apps.api.core.whatsapp_assets import asset_public_url, load_org_assets, resolve_asset
from apps.api.core.whatsapp_template_catalog import load_active_templates, resolve_template
from apps.api.db.models.account_user import AccountUser
from apps.api.db.models.call_campaign import CallCampaign
from apps.api.db.models.campaign_target import CampaignTarget
from apps.api.db.models.appointment import Appointment
from apps.api.db.models.conversation import Conversation
from apps.api.db.models.follow_up import FollowUpTask
from apps.api.db.models.lead import Lead
from apps.api.db.models.message import Message
from apps.api.db.models.org import Org
from apps.api.db.models.org_membership import OrgMembership
from apps.api.db.models.template import WhatsAppTemplate
from apps.api.db.models.user import User
from apps.api.redis_client import get_redis_pool

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Tool JSON Schemas — surfaced to the LLM via tool_choice="auto".
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "capture_lead",
            "description": "Capture a lead's contact information and intent for follow-up.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Full name of the lead."},
                    "phone": {"type": "string", "description": "Phone number of the lead."},
                    "intent": {
                        "type": "string",
                        "description": "The lead's primary intent or reason for contact.",
                    },
                },
                "required": ["phone", "intent"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_appointment",
            "description": "Book an appointment for the caller at a requested date and time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "The caller's full name. Required unless you already have it from "
                            "earlier in this conversation (e.g. a prior capture_lead call or "
                            "returning-user context) — if you don't have it yet, ask for it "
                            "before booking rather than omitting this."
                        ),
                    },
                    "date": {
                        "type": "string",
                        "description": "Requested appointment date (ISO 8601, e.g. 2025-06-01).",
                    },
                    "time": {
                        "type": "string",
                        "description": "Requested appointment time (HH:MM, 24-hour).",
                    },
                    "timezone": {
                        "type": "string",
                        "description": (
                            "IANA timezone name (e.g. 'America/New_York', 'Europe/London') "
                            "that date/time above are in. Defaults to IST (Asia/Kolkata) — "
                            "only set this if the caller explicitly asks to book in a "
                            "different timezone. This only affects this one booking, not "
                            "any default going forward."
                        ),
                    },
                    "notes": {
                        "type": "string",
                        "description": "Optional notes or reason for the appointment.",
                    },
                },
                "required": ["date", "time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_callback",
            "description": (
                "Record a time to call the caller back — use this when they say "
                "they're busy right now and give a different time to reach them "
                "('call me tomorrow', 'call me after 5pm', 'try again Monday "
                "morning'), instead of booking a real appointment. Do NOT use "
                "this for booking an actual appointment/meeting — use "
                "book_appointment for that."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "The caller's full name, if known from earlier in this "
                            "conversation (e.g. a prior capture_lead call or "
                            "returning-user context). Optional — don't stop to ask "
                            "for it just to log a callback time."
                        ),
                    },
                    "date": {
                        "type": "string",
                        "description": "Date to call back (ISO 8601, e.g. 2025-06-01).",
                    },
                    "time": {
                        "type": "string",
                        "description": "Time to call back (HH:MM, 24-hour). Default to a sensible time of day if the caller only gave a date.",
                    },
                    "timezone": {
                        "type": "string",
                        "description": (
                            "IANA timezone name (e.g. 'America/New_York', "
                            "'Europe/London') that date/time above are in. "
                            "Defaults to IST (Asia/Kolkata) — only set this if "
                            "the caller explicitly asks for a different timezone."
                        ),
                    },
                    "notes": {
                        "type": "string",
                        "description": "Optional short note on why/what to call back about.",
                    },
                },
                "required": ["date", "time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "transfer_to_human",
            "description": (
                "Transfer the conversation to a human agent: call this whenever the AI "
                "cannot resolve the query, OR the caller explicitly asks to be connected "
                "to a human, a live agent, or a team member. After calling this, tell the "
                "caller a team member will follow up with them shortly - do not claim "
                "you're transferring them live or put them on hold."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Reason for handing off to a human agent (Human Support).",
                    },
                    "urgency": {
                        "type": "string",
                        "enum": ["low", "medium", "high"],
                        "description": "Urgency level of the transfer.",
                    },
                },
                "required": ["reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "qualify_lead",
            "description": (
                "Record the qualification verdict for a prospect on an outbound calling "
                "campaign, once you have asked enough questions to judge them against the "
                "stated criteria. Call this exactly once, near the end of the call, "
                "regardless of whether the prospect qualifies or not."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "interested": {
                        "type": "boolean",
                        "description": "Whether the prospect meets the criteria and is interested.",
                    },
                    "reason": {
                        "type": "string",
                        "description": "Brief explanation of the verdict, referencing the criteria.",
                    },
                    "name": {
                        "type": "string",
                        "description": "The prospect's name, if given during the call.",
                    },
                },
                "required": ["interested", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mark_not_interested",
            "description": (
                "Mark this customer as not interested so their lead is closed as lost. "
                "Call this when the customer clearly declines the product/service or asks "
                "not to be contacted again ('not interested', 'stop calling/messaging', "
                "'remove me', 'don't contact me'). Do NOT call it for a soft 'maybe "
                "later', a pricing objection you're still handling, or someone who just "
                "wants a human — use transfer_to_human for that. After calling it, "
                "acknowledge politely and don't keep pitching."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "Brief note on why they declined, in their own words if given.",
                    },
                },
                "required": ["reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "lookup_customer",
            "description": (
                "Look up an existing customer by phone number to retrieve their profile."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "description": "Phone number to look up (E.164 format preferred).",
                    },
                },
                "required": ["phone"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_whatsapp_message",
            "description": (
                "Send a WhatsApp text message to the caller — use this when someone on a "
                "call (or in WhatsApp chat) asks to receive information (pricing, links, "
                "confirmations, etc.) in writing over WhatsApp. If they don't give a "
                "different number, it goes to their own number automatically."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "message": {
                        "type": "string",
                        "description": "The message text to send over WhatsApp.",
                    },
                    "phone": {
                        "type": "string",
                        "description": (
                            "Phone number to send to (E.164 preferred). Omit to use the "
                            "current caller's own number."
                        ),
                    },
                    "appointment_date": {
                        "type": "string",
                        "description": (
                            "Only when this message is confirming an appointment you just "
                            "booked with book_appointment: the appointment's date, e.g. "
                            "'Aug 13, 2026'. Lets delivery fall back to an approved template "
                            "if the caller has no open WhatsApp session with us (the normal "
                            "case for a phone call) — omit for any other kind of message."
                        ),
                    },
                    "appointment_time": {
                        "type": "string",
                        "description": (
                            "Only when confirming an appointment: the appointment's time "
                            "with timezone, e.g. '5:35 PM IST'. Pass together with "
                            "appointment_date, never alone."
                        ),
                    },
                },
                "required": ["message"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_whatsapp_file",
            "description": (
                "Send one of the business's saved files (a document/PDF, image, or "
                "video) to the contact over WhatsApp — use this when someone asks for "
                "information the business keeps as a file: a price list, brochure, plan, "
                "catalogue, spec sheet, company profile/info, etc. Match on what the "
                "contact actually wants, not the exact wording of the file's name or "
                "description — e.g. 'what do you guys do', 'tell me about your company', "
                "or 'who are you' should all be recognized as asking for a company-info "
                "file if one is listed, even though none of those phrases appear in its "
                "name or description. The files you can send are listed in your "
                "instructions; pass the file's name exactly as written there. Only works "
                "while the contact has an open WhatsApp chat with us (they've messaged "
                "recently). If they don't name a different number, it goes to their own."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": (
                            "The exact name of the file to send, as listed in your "
                            "instructions (e.g. 'Price List 2026')."
                        ),
                    },
                    "caption": {
                        "type": "string",
                        "description": (
                            "Optional short caption to send alongside the file, e.g. "
                            "'Here's our current pricing.'"
                        ),
                    },
                    "phone": {
                        "type": "string",
                        "description": (
                            "Phone number to send to (E.164 preferred). Omit to use the "
                            "current contact's own number."
                        ),
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_whatsapp_template",
            "description": (
                "Send one of the business's pre-approved WhatsApp templates — the "
                "available templates, with their body/header variables and buttons, "
                "are listed in your instructions. Use this instead of "
                "send_whatsapp_message whenever the contact has no open 24h WhatsApp "
                "session (send_whatsapp_message will fail there), or when the "
                "business specifically wants an approved template sent (e.g. an "
                "offer with a coupon-code button). Never invent a template name — "
                "only use one listed in your instructions."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "The exact template name, as listed in your instructions.",
                    },
                    "phone": {
                        "type": "string",
                        "description": (
                            "Phone number to send to (E.164 preferred). Omit to use the "
                            "current contact's own number."
                        ),
                    },
                    "body_params": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Ordered values for the template body's {{1}}, {{2}}, ... "
                            "placeholders, matching the 'body params in order' list shown "
                            "for this template in your instructions."
                        ),
                    },
                    "header_param": {
                        "type": "string",
                        "description": (
                            "For a TEXT header with a {{1}} variable: the value to fill it "
                            "with. For an IMAGE/VIDEO/DOCUMENT header (see your instructions) "
                            "this is REQUIRED every send — pass the exact name of one of the "
                            "business's saved WhatsApp files (same list send_whatsapp_file "
                            "uses), or a direct https:// URL if you have one. Omitting it for "
                            "a media-header template makes the send fail."
                        ),
                    },
                    "button_values": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "index": {
                                    "type": "integer",
                                    "description": "The button's [n] position shown in your instructions.",
                                },
                                "value": {
                                    "type": "string",
                                    "description": (
                                        "The dynamic URL suffix for a dynamic URL button, or "
                                        "the coupon code for a copy-code button."
                                    ),
                                },
                            },
                            "required": ["index", "value"],
                        },
                        "description": (
                            "Only for templates with a dynamic URL or copy-code button "
                            "(see 'buttons' in your instructions) — one entry per such button. "
                            "Quick-reply and call buttons need no entry."
                        ),
                    },
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "initiate_ai_call",
            "description": (
                "Place an outbound AI voice call to the caller — use this when someone "
                "chatting over WhatsApp wants to keep talking to the AI itself but over voice "
                "instead of text, OR when someone already on a voice call asks to be called "
                "back on a DIFFERENT number (e.g. \"call me on this other number instead\"). "
                "Do NOT use this for 'connect me to an agent/human/team member' or any request "
                "for a person to reach out — that's transfer_to_human, even if their wording "
                "says 'call' or 'connect'. If they don't give a different number, it calls "
                "their own number automatically. On an active voice call with no `phone` (or "
                "their own number), the call is placed to that same number about 35 seconds "
                "later, after they hang up — tell them to disconnect and expect the call. "
                "With a DIFFERENT number the call is placed right away and the current call "
                "keeps running as-is; don't end or mention ending this call because of it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {
                        "type": "string",
                        "description": (
                            "Phone number to call (E.164 preferred). Omit to use the "
                            "current caller's own number (on a voice call this rings them "
                            "back after they hang up)."
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": "Brief reason for the call, for context/logging.",
                    },
                },
                "required": [],
            },
        },
    },
]


# Redis key prefixes — keep names stable, the dashboard reads them too.
_HANDOFF_QUEUE_KEY = "human_handoff_queue"

# Per-org round-robin pointer for transfer_to_human's team notification (see
# below) — an ever-incrementing counter, not a bounded index, so the team
# list can grow/shrink between calls without needing to reset or clamp it;
# the modulo against the current team size happens at read time instead.
_TRANSFER_ROUND_ROBIN_PREFIX = "veerox:transfer_round_robin:"

# All bookings are interpreted in IST unless the caller explicitly asks for a
# different timezone on that specific booking (see book_appointment's
# ``timezone`` arg) — the org has no configured locale of its own, so this is
# the fixed default rather than something derived from Org/User rows.
DEFAULT_BOOKING_TIMEZONE = "Asia/Kolkata"


def _default_org_id() -> UUID:
    """Cast the settings string to a UUID once per call site."""
    return UUID(settings.default_org_id)


def _normalize_phone(phone: str) -> str:
    """Strip non-digit characters except a leading ``+`` for E.164 friendliness."""
    cleaned = re.sub(r"[^\d+]", "", phone or "")
    return cleaned


def _same_phone(a: str, b: str) -> bool:
    """Loose equality for two phone numbers that may differ in country-code
    formatting (``+919876543210`` vs ``9876543210``) — compares the last 10
    digits (an Indian mobile number's full national significant number) so
    a +91 prefix mismatch doesn't cause a false "different number"."""
    digits_a = re.sub(r"\D", "", a or "")
    digits_b = re.sub(r"\D", "", b or "")
    return bool(digits_a) and bool(digits_b) and digits_a[-10:] == digits_b[-10:]


async def _org_phone(db: AsyncSession, org_id: UUID, phone: str) -> str:
    """A customer-typed number, with the org's default country code added when
    it was given without one (core/phone.py). A number that was already
    international keeps its original form, so it still matches users stored
    by the WhatsApp/voice adapters."""
    org = await db.get(Org, org_id)
    cleaned = _normalize_phone(phone)
    full = normalize_phone(phone, org.default_country_code if org else None)
    return cleaned if cleaned.lstrip("+") == full.lstrip("+") else full


def _format_display_time(time_str: str) -> str:
    """Render a 24-hour ``HH:MM`` time (the LLM's tool-call format) as
    12-hour clock time for customer-facing WhatsApp templates, e.g.
    ``"15:00"`` -> ``"3:00 PM"``. Falls back to the raw value if it doesn't
    parse, so a malformed time still reaches the template instead of
    crashing the send."""
    try:
        return datetime.strptime(time_str, "%H:%M").strftime("%I:%M %p").lstrip("0")
    except ValueError:
        return time_str


async def _get_or_create_user_by_phone(
    db: AsyncSession,
    org_id: UUID,
    phone: str,
    name: str | None = None,
) -> User:
    """Resolve a user by ``(org_id, phone)``, creating a stub row if missing.

    The composite unique constraint on ``users(org_id, phone)`` keeps this
    safe under concurrent first-contact events; on collision SQLAlchemy will
    surface an IntegrityError which the caller can choose to handle.
    """
    normalized = await _org_phone(db, org_id, phone)
    digits = normalized.lstrip("+")
    stmt = select(User).where(User.org_id == org_id, User.phone.in_([digits, f"+{digits}"]))
    existing = (await db.execute(stmt)).scalars().first()
    if existing is not None:
        if name and not existing.name:
            existing.name = name
        return existing

    user = User(org_id=org_id, phone=normalized, name=name)
    db.add(user)
    await db.flush()  # populate user.id without committing the outer transaction
    return user


async def get_or_create_lead_for_user(
    db: AsyncSession,
    org_id: UUID,
    user_id: UUID,
    *,
    name: str | None = None,
    phone: str | None = None,
    channel: str | None = None,
    intent: str | None = None,
) -> Lead:
    """Resolve the one lead for ``(org_id, user_id)``, creating it if missing.

    Every channel resolves a caller to the same deduped ``User`` row
    (``_get_or_create_user_by_phone`` here, and each channel adapter's own
    local copy), so ``user_id`` is the correct permanent dedup key for a
    lead — one customer, one lead, no matter how many times they call or
    message. The composite unique constraint on ``leads(org_id, user_id)``
    keeps this safe under concurrent first-contact events, same as
    ``_get_or_create_user_by_phone`` relies on for ``users``.

    Fills in blank fields on an existing lead (e.g. a first WhatsApp message
    with no name yet, followed by a call where the caller gives their name)
    rather than overwriting anything already captured.
    """
    existing = (
        await db.execute(select(Lead).where(Lead.org_id == org_id, Lead.user_id == user_id))
    ).scalar_one_or_none()
    if existing is not None:
        if name and not existing.name:
            existing.name = name
        if phone and not existing.phone:
            existing.phone = phone
        if channel and not existing.channel:
            existing.channel = channel
        if intent and not existing.intent:
            existing.intent = intent
        # A returning customer re-engaging is what should bubble this lead
        # back to the top of the Leads page — created_at alone would leave it
        # buried under leads created since their last contact.
        existing.last_activity_at = datetime.now(UTC)
        return existing

    lead = Lead(
        org_id=org_id,
        user_id=user_id,
        name=name,
        phone=phone,
        channel=channel,
        intent=intent,
    )
    db.add(lead)
    await db.flush()  # populate lead.id without committing the outer transaction
    return lead


# ---------------------------------------------------------------------------
# Handlers — each takes ``db`` first, then LLM-supplied args, plus an
# optional ``user_id`` kwarg the agent layer may inject for caller context.
# ---------------------------------------------------------------------------


async def capture_lead(
    db: AsyncSession,
    phone: str,
    intent: str,
    name: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Persist (or update) this customer's lead with the intent the AI just
    captured. One lead per ``(org_id, user_id)`` — see
    ``get_or_create_lead_for_user``; a returning customer's lead is updated
    in place rather than duplicated. ``org_id`` is caller context injected
    by the dispatch layer (the call/message's already-resolved tenant);
    falls back to the platform default only if the caller genuinely has no
    org context to give (e.g. CLI/test invocations).
    """
    org_id = org_id or _default_org_id()
    phone = await _org_phone(db, org_id, phone)

    user = await _get_or_create_user_by_phone(
        db, org_id=org_id, phone=phone, name=name
    )
    # Prefer the explicit user_id passed by the agent (caller context) when present.
    effective_user_id = user_id or user.id

    lead = await get_or_create_lead_for_user(
        db,
        org_id,
        effective_user_id,
        name=name or user.name,
        phone=_normalize_phone(phone),
        channel=channel,
        intent=intent,
    )
    await db.commit()

    logger.info(
        "capture_lead_persisted",
        lead_id=str(lead.id),
        org_id=str(org_id),
        user_id=str(effective_user_id),
        intent=intent,
    )
    return {"status": "ok", "lead_id": str(lead.id)}


APPOINTMENT_CONFLICT_WINDOW_MINUTES = 30


async def find_conflicting_appointment(
    db: AsyncSession,
    org_id: UUID,
    scheduled_at: datetime,
    exclude_appointment_id: UUID | None = None,
) -> Appointment | None:
    """Return an existing appointment within ``APPOINTMENT_CONFLICT_WINDOW_MINUTES``
    of ``scheduled_at`` for this org, or ``None`` if the slot is free.

    Cancelled/no-show appointments have freed up their slot, so they're
    excluded from the check.
    """
    window = timedelta(minutes=APPOINTMENT_CONFLICT_WINDOW_MINUTES)
    stmt = (
        select(Appointment)
        .where(
            Appointment.org_id == org_id,
            Appointment.scheduled_at > scheduled_at - window,
            Appointment.scheduled_at < scheduled_at + window,
            Appointment.status.notin_(("cancelled", "no_show")),
        )
        .limit(1)
    )
    if exclude_appointment_id is not None:
        stmt = stmt.where(Appointment.id != exclude_appointment_id)
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def book_appointment(
    db: AsyncSession,
    date: str,
    time: str,
    name: str | None = None,
    timezone: str | None = None,
    notes: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Record a booking: a ``Lead`` (intent='booking', for the CRM timeline)
    plus an ``Appointment`` row (for the Appointments page/calendar).

    ``user_id``/``org_id`` are caller context injected by the agent dispatch
    layer (``core/agent.py``'s ``_dispatch_tool`` and the voice adapter's
    ``_dispatch_realtime_tool``) — they must NOT also be properties on this
    tool's LLM-facing schema above, or the injected kwarg and the LLM's own
    argument collide (``TypeError: got multiple values for argument
    'user_id'``), which previously made every booking silently fail before
    any row was written. ``org_id`` is the call/message's already-resolved
    tenant; without threading it through, every booking landed in the
    platform default org regardless of which org's number was actually
    called, invisible to every other org's dashboard.

    ``date``/``time`` come from the LLM per the tool schema above — ISO 8601
    date, HH:MM 24-hour time. ``timezone`` is the IANA zone that pair should
    be read in; it defaults to IST (``DEFAULT_BOOKING_TIMEZONE``) and only
    ever applies to this one booking — there's no per-org/per-user override
    stored anywhere, by design (the caller says "book it for 3pm Berlin
    time" once, not "change my timezone"). The local wall-clock time is
    resolved in that zone, then converted to UTC for storage — ``Appointment
    .scheduled_at`` stays UTC regardless of what zone the caller booked in.
    Malformed date/time/timezone values fail the booking outright rather
    than silently landing on the CRM with no calendar entry.

    ``name`` is required — either passed by the LLM this call, or already on
    file for this user (e.g. from a prior ``capture_lead`` this conversation,
    or a returning contact). A booking is only useful to a human follow-up if
    it's attached to who it's for, not just a phone number, so a caller with
    no known name fails here with ``missing_name`` instead of landing on the
    calendar anonymously — the agent is expected to ask for the name and
    retry rather than silently booking without it.

    The phone number itself is never an LLM argument — it's not something the
    caller states, it's the channel identity ``user_id`` already resolves to
    (``users.phone`` is non-nullable, set the moment the User row was
    created). ``booking_user`` only comes back ``None`` here if ``user_id``
    is stale/invalid, which shouldn't happen in normal operation — but if it
    does, failing with ``missing_phone`` beats silently writing a Lead with
    no way to reach the person.
    """
    if user_id is None:
        return {"status": "error", "reason": "missing_user_id"}

    org_id = org_id or _default_org_id()
    booking_user_id = user_id
    booking_user = await db.get(User, booking_user_id)

    if booking_user is None or not booking_user.phone:
        return {"status": "error", "reason": "missing_phone"}

    resolved_name = name or booking_user.name
    if not resolved_name:
        return {"status": "error", "reason": "missing_name"}
    if not booking_user.name:
        booking_user.name = resolved_name

    tz_name = timezone or DEFAULT_BOOKING_TIMEZONE
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return {"status": "error", "reason": "invalid_timezone"}

    try:
        local_dt = datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=tz)
    except ValueError:
        return {"status": "error", "reason": "invalid_date_or_time"}
    scheduled_at = local_dt.astimezone(UTC)

    if scheduled_at <= datetime.now(UTC):
        # Caught here rather than left to the LLM's judgment — the model has
        # no reliable sense of "now" on its own and will otherwise happily
        # book a plausible-sounding past date/time straight onto the
        # calendar. Returned as a normal tool error so the agent's next turn
        # can ask the caller for a different, future time instead of the
        # booking silently landing in the past.
        return {"status": "error", "reason": "date_in_past"}

    if await find_conflicting_appointment(db, org_id, scheduled_at) is not None:
        # Keeps appointments at least APPOINTMENT_CONFLICT_WINDOW_MINUTES apart
        # org-wide — e.g. a 2:00 PM booking blocks 2:29 PM. Checked before any
        # row is written so a rejected slot leaves no partial Lead/Appointment.
        return {"status": "error", "reason": "slot_conflict"}

    metadata: dict[str, Any] = {
        "date": date,
        "time": time,
        "timezone": tz_name,
        "notes": notes,
        "booked_at": datetime.now(UTC).isoformat(),
    }

    lead = await get_or_create_lead_for_user(
        db, org_id, booking_user_id, name=resolved_name, phone=booking_user.phone
    )
    # A booking is a stronger, more current signal than whatever intent the
    # lead had before, so it overrides rather than filling-if-blank.
    lead.intent = "booking"
    lead.channel = channel
    lead.metadata_ = metadata
    await db.flush()  # populate lead.id for the Appointment FK below

    appointment = Appointment(
        org_id=org_id,
        lead_id=lead.id,
        scheduled_at=scheduled_at,
        notes=notes,
    )
    db.add(appointment)

    # Schedule reminders at each offset before the appointment, sent by the
    # follow-up dispatcher (workers/follow_up_dispatcher.py) via the
    # dedicated appointment_reminder template (distinct wording from the
    # immediate confirmation below, same pre-approved-template mechanism) —
    # it works outside the 24h free-text session window, which a reminder
    # sent hours after booking usually is. Offsets that have already passed
    # by booking time (e.g. booking 10 minutes out) are skipped rather than
    # firing immediately.
    await schedule_appointment_reminders(db, org_id, lead.id, resolved_name, date, time, scheduled_at)

    await db.commit()

    logger.info(
        "book_appointment_persisted",
        lead_id=str(lead.id),
        appointment_id=str(appointment.id),
        user_id=str(booking_user_id),
        date=date,
        time=time,
        timezone=tz_name,
    )

    # Auto-notify the caller on WhatsApp so the booking is confirmed even on
    # channels (voice) where the agent's spoken reply is the only other
    # confirmation. Sent straight via the pre-approved appointment_confirmation
    # template (not plain text) so it reaches the person even when we've
    # never messaged them before and no 24h session is open — the common
    # case for a call-initiated booking. Best-effort: a failed send must not
    # undo the booking that already committed above.
    await send_appointment_confirmation(
        db, org_id, appointment.id, booking_user.phone, resolved_name, date, time
    )

    return {
        "status": "ok",
        "lead_id": str(lead.id),
        "appointment_id": str(appointment.id),
        "date": date,
        "time": time,
        "timezone": tz_name,
    }


# A callback may be asked for "right now"; this much slack avoids rejecting it because the model's idea of the
# current time is a little behind.
CALLBACK_PAST_GRACE = timedelta(minutes=5)


async def request_callback(
    db: AsyncSession,
    date: str,
    time: str,
    name: str | None = None,
    timezone: str | None = None,
    notes: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Log a requested callback time as an ``Appointment`` row (so it shows
    up on the Appointments page's Call Back column) without treating it as a
    real booked appointment — no slot-conflict check, no reminders, no
    confirmation message, unlike ``book_appointment`` above. ``scheduled_at``
    is set to the same time as ``callback_at`` since the column is
    NOT NULL and there's no real appointment slot to distinguish it from;
    ``callback_at`` is what the Call Back column reads.

    Doesn't require a name — logging a callback time shouldn't be blocked on
    the agent stopping to ask for one, unlike a real booking.
    """
    if user_id is None:
        return {"status": "error", "reason": "missing_user_id"}

    org_id = org_id or _default_org_id()
    callback_user = await db.get(User, user_id)
    if callback_user is None or not callback_user.phone:
        return {"status": "error", "reason": "missing_phone"}

    resolved_name = name or callback_user.name

    tz_name = timezone or DEFAULT_BOOKING_TIMEZONE
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return {"status": "error", "reason": "invalid_timezone"}

    try:
        local_dt = datetime.fromisoformat(f"{date}T{time}").replace(tzinfo=tz)
    except ValueError:
        return {"status": "error", "reason": "invalid_date_or_time"}
    callback_at = local_dt.astimezone(UTC)

    if callback_at < datetime.now(UTC) - CALLBACK_PAST_GRACE:
        # The model has no reliable sense of "now": a callback in the past would sit on the Call Back column
        # forever and never ring. A few minutes of slack allows "call me right now".
        return {
            "status": "error",
            "reason": "date_in_past",
            "note": "That callback time has already passed. Ask the caller for a time in the future.",
        }

    lead = await get_or_create_lead_for_user(
        db, org_id, user_id, name=resolved_name, phone=callback_user.phone
    )
    await db.flush()  # populate lead.id for the Appointment FK below

    # The same callback asked for twice (the model repeating itself, or the model and the decision layer both
    # acting on it) is one callback: report the one that exists instead of adding a second row.
    existing = (
        await db.execute(
            select(Appointment).where(
                Appointment.org_id == org_id,
                Appointment.lead_id == lead.id,
                Appointment.callback_at == callback_at,
                Appointment.status.notin_(("cancelled", "no_show")),
            ).limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {
            "status": "ok",
            "duplicate": True,
            "lead_id": str(lead.id),
            "appointment_id": str(existing.id),
            "date": date,
            "time": time,
            "timezone": tz_name,
        }

    appointment = Appointment(
        org_id=org_id,
        lead_id=lead.id,
        scheduled_at=callback_at,
        callback_at=callback_at,
        notes=notes,
    )
    db.add(appointment)
    await db.commit()

    logger.info(
        "request_callback_persisted",
        lead_id=str(lead.id),
        appointment_id=str(appointment.id),
        user_id=str(user_id),
        date=date,
        time=time,
        timezone=tz_name,
    )

    return {
        "status": "ok",
        "lead_id": str(lead.id),
        "appointment_id": str(appointment.id),
        "date": date,
        "time": time,
        "timezone": tz_name,
    }


# Template for transfer_to_human's team notification (see below) — two
# params: the caller's own number, and an optional reason. Meta requires
# every {{n}} to be filled on every send, so "optional" is handled by
# substituting _NO_REASON_GIVEN when the caller/LLM didn't supply one,
# rather than omitting the placeholder.
#
# Submitted to Meta for review but not yet approved — sending an
# unapproved template name fails outright, so transfer_to_human falls back
# to the older (worse-fitting, but already-approved) appointment_confirmation
# template until this flips to True. Check the WhatsApp Templates dashboard
# page (or wa_client.list_templates()) for APPROVED status, then flip it.
_AGENT_CONNECT_TEMPLATE_NAME = "agent_connect_request"
_AGENT_CONNECT_TEMPLATE_APPROVED = False
_NO_REASON_GIVEN = "Not specified"


async def _handoff_language(db: AsyncSession, template_name: str, org_id: UUID | None = None) -> str:
    """The language code Meta has the org's handoff template under (e.g. ``hi``
    for ``welcome_message_hindi``). Sending the wrong code fails with Meta
    error 132001 ("template name does not exist in en_US"), so use the synced
    row's own language — the org's own row first, else any row with that name
    — and only fall back to ``en_US`` when there is none."""
    rows = (
        await db.execute(select(WhatsAppTemplate).where(WhatsAppTemplate.name == template_name))
    ).scalars().all()
    row = next((r for r in rows if r.org_id == org_id), None) or next(iter(rows), None)
    return row.language if row and row.language else "en_US"


async def _handoff_body_params(
    db: AsyncSession, template_name: str, *, phone: str | None, reason: str | None
) -> list[str]:
    """Body params for whichever handoff template the org picked on the
    WhatsApp settings page, sized to that template's own ``{{n}}`` count.

    A handoff only ever really carries two facts — the caller's number and
    the reason — so ``{{1}}``/``{{2}}`` get those. A template with only one
    variable gets just the number; a zero-variable one gets nothing; a
    template with three or more has the extra slots padded with the reason
    so the Meta send doesn't fail on a param-count mismatch. Defaults to two
    params if the chosen template has no local row (shouldn't happen — the
    dropdown only lists synced templates).
    """
    row = (
        await db.execute(select(WhatsAppTemplate).where(WhatsAppTemplate.name == template_name))
    ).scalars().first()
    count = len(row.param_labels) if row and row.param_labels is not None else 2
    caller = phone or "not provided"
    why = reason or _NO_REASON_GIVEN
    return ([caller, why] + [why] * count)[:count]


async def _org_owner_account_ids(db: AsyncSession, org_id: UUID) -> set[UUID]:
    """Account ids of the org's owner membership(s) — the provisioning account
    (``invited_by_id IS NULL``) that the Team page doesn't list."""
    result = await db.execute(
        select(OrgMembership.account_user_id).where(
            OrgMembership.org_id == org_id, OrgMembership.invited_by_id.is_(None)
        )
    )
    return set(result.scalars().all())


async def _resolve_team_notify_targets(db: AsyncSession, org_id: UUID) -> list[tuple[UUID, str]]:
    """Every org teammate's ``(account_user_id, WhatsApp-notify number)`` for
    a human handoff, in a stable order (earliest-added membership first).

    Includes everyone on the org with a mobile on file — of ANY role, not
    just admins, since a plain "member" invite (the dashboard's invite
    form default role) is just as valid a notify target once someone's
    bothered to give them a phone number. Order matters here: callers use
    this list for round-robin assignment (see ``transfer_to_human``), which
    only spreads leads evenly if the same teammate lands at the same index
    on every call. Returns an empty list when nobody on the org has a
    mobile number on file (``AccountUser.mobile`` is optional — only set
    when SMS'd a login token at provisioning, or filled in on the team
    invite form).
    """
    result = await db.execute(
        select(AccountUser.id, AccountUser.mobile)
        .join(OrgMembership, OrgMembership.account_user_id == AccountUser.id)
        .where(
            OrgMembership.org_id == org_id,
            AccountUser.mobile.is_not(None),
            # The org owner (the account the org was provisioned under,
            # ``invited_by_id IS NULL``) isn't a team member — the Team page
            # hides it (team/page.tsx `!m.is_owner`) — so it must not be
            # pinged with handoffs either.
            OrgMembership.invited_by_id.is_not(None),
        )
        .order_by(OrgMembership.created_at)
    )
    seen: set[str] = set()
    targets: list[tuple[UUID, str]] = []
    for account_user_id, mobile in result.all():
        # A teammate could theoretically hold more than one membership row
        # on the same org; de-dupe here in Python instead of SELECT DISTINCT
        # so the ORDER BY above (on a column not in the SELECT list) stays
        # valid under Postgres's DISTINCT rules.
        if mobile and mobile not in seen:
            seen.add(mobile)
            targets.append((account_user_id, mobile))
    return targets


async def transfer_to_human(
    db: AsyncSession,
    reason: str,
    urgency: str = "medium",
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    conversation_id: UUID | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Escalate to a human: enqueue in Redis, write a Human Support ``Lead``,
    and best-effort WhatsApp-notify one team member on the org, picked by
    round-robin over ``_resolve_team_notify_targets`` (see
    ``_TRANSFER_ROUND_ROBIN_PREFIX``). Round-robin instead of notifying
    everyone every time so leads land on whoever's turn it is rather than
    piling every handoff on the whole team at once. Whichever teammate is
    picked is also written straight onto the Lead as
    ``claimed_by_account_user_id`` (see below) so it shows up on their own
    Leads dashboard immediately — no manual claim/assign step, and nobody
    else on the org can reassign it (assignment is automatic-only; there is
    no manual "assign lead" action anywhere in the product).

    Exception: when the Human Support is raised from a campaign call/chat (the
    conversation is linked to a ``CampaignTarget``), it skips the round-robin
    and goes to that campaign's creator
    (``CallCampaign.created_by_account_user_id``) — both the Lead assignment
    and the WhatsApp notification. If that person has no mobile on file the
    Lead is still assigned to them, just without the WhatsApp ping.

    Sends the org's chosen handoff template (``Org.agent_connect_template_name``,
    set on the WhatsApp settings page) — any approved template, its params
    sized to its own placeholder count (``_handoff_body_params``). When
    unset, sends ``agent_connect_request`` once that template is
    Meta-approved (``_AGENT_CONNECT_TEMPLATE_APPROVED``); until then, falls
    back to the already-approved ``appointment_confirmation`` template
    reused with Human Support-shaped params, same as before that template existed.

    The ``Lead`` row is only written when the agent layer supplies a
    ``user_id`` (the LLM args don't carry one). When absent, the Redis
    enqueue still happens so operators see the request on the dashboard.
    ``conversation_id`` is likewise agent-layer context (see module
    docstring) — threaded through so the Human Support dashboard can link
    straight to the transcript.
    """
    org_id = org_id or _default_org_id()
    redis = get_redis_pool()

    phone: str | None = None
    name: str | None = None
    if user_id is not None:
        user = await db.get(User, user_id)
        if user is not None:
            phone = user.phone
            name = user.name

    # Resolve (or create) the Lead now, before deciding who gets notified —
    # its existing claim, if any, wins below over both the campaign-owner
    # and round-robin routing. A teammate who already owns this lead (e.g.
    # put it on auto follow-up themselves) must get an interested reply
    # back on their own dashboard, not have it redistributed to whoever's
    # turn the round-robin counter lands on next — sales incentives are
    # tied to individual leads, so reassigning an already-claimed lead here
    # would silently move a closed-able deal onto someone else's plate.
    lead: Lead | None = None
    existing_owner: tuple[UUID, str | None] | None = None
    # The hidden org owner never receives handoffs (see
    # _resolve_team_notify_targets), so a claim by them — e.g. left by an
    # earlier round-robin or a failed send — doesn't pin the lead: it is
    # re-routed to a real teammate below.
    owner_account_ids = await _org_owner_account_ids(db, org_id)
    if user_id is not None:
        lead = await get_or_create_lead_for_user(db, org_id, user_id, phone=phone, channel=channel)
        if (
            lead.claimed_by_account_user_id is not None
            and lead.claimed_by_account_user_id not in owner_account_ids
        ):
            owner = await db.get(AccountUser, lead.claimed_by_account_user_id)
            existing_owner = (lead.claimed_by_account_user_id, owner.mobile if owner else None)

    # A Human Support raised from a campaign call/chat goes straight to that
    # campaign's creator — they own its outreach (see
    # CallCampaign.created_by_account_user_id) — instead of the team
    # round-robin. CampaignTarget.conversation_id is set for both channels
    # (voice bridge's attach_campaign_conversation, WhatsApp core/agent.py).
    campaign_owner: tuple[UUID, str | None] | None = None
    if conversation_id is not None:
        target = (
            await db.execute(
                select(CampaignTarget).where(CampaignTarget.conversation_id == conversation_id)
            )
        ).scalar_one_or_none()
        if target is not None:
            campaign = await db.get(CallCampaign, target.campaign_id)
            if (
                campaign is not None
                and campaign.created_by_account_user_id is not None
                and campaign.created_by_account_user_id not in owner_account_ids
            ):
                owner = await db.get(AccountUser, campaign.created_by_account_user_id)
                campaign_owner = (campaign.created_by_account_user_id, owner.mobile if owner else None)

    notify_targets = await _resolve_team_notify_targets(db, org_id)
    notify_account_user_id: UUID | None = None
    notify_phone: str | None = None
    if existing_owner is not None:
        notify_account_user_id, notify_phone = existing_owner
    elif campaign_owner is not None:
        notify_account_user_id, notify_phone = campaign_owner
    elif notify_targets:
        # INCR is atomic across concurrent calls, so two Human Support requests landing
        # at the same instant still get distinct, consecutive turns instead
        # of racing onto the same teammate. The counter only ever grows —
        # taking it modulo the *current* team size at read time is what
        # lets people be added/removed between calls with no reset needed.
        turn = await redis.incr(f"{_TRANSFER_ROUND_ROBIN_PREFIX}{org_id}")
        notify_account_user_id, notify_phone = notify_targets[(turn - 1) % len(notify_targets)]

    org = await db.get(Org, org_id)
    notified = False
    if notify_account_user_id is not None and notify_phone:
        # An org-chosen template (WhatsApp settings page) wins over the
        # built-ins. Any approved template can be picked; its params are
        # sized to its own {{n}} count — {{1}} caller number, {{2}} reason,
        # extras padded (see _handoff_body_params).
        chosen = org.agent_connect_template_name if org else None
        if chosen:
            template_name = chosen
            body_params = await _handoff_body_params(db, chosen, phone=phone, reason=reason)
        elif _AGENT_CONNECT_TEMPLATE_APPROVED:
            template_name = _AGENT_CONNECT_TEMPLATE_NAME
            body_params = [phone or "not provided", reason or _NO_REASON_GIVEN]
        else:
            template_name = _APPOINTMENT_TEMPLATE_NAME
            body_params = [
                name or "there",
                "a new lead requesting human follow-up",
                phone or "not provided",
            ]

        # Every branch above (chosen, agent_connect_request, the appointment
        # fallback) needs the language Meta has that template under, not a
        # blanket en_US.
        template_language = await _handoff_language(db, template_name, org_id)

        phone_number_id = await get_default_whatsapp_number_id(db, org_id)
        meta_creds = resolve_meta_credentials(org)
        if meta_creds is None:
            logger.warning("transfer_to_human_notify_not_configured", org_id=str(org_id))
        else:
            try:
                await wa_client.send_template(
                    meta_creds.access_token,
                    _normalize_phone(notify_phone),
                    template_name,
                    language_code=template_language,
                    body_params=body_params,
                    phone_number_id=phone_number_id,
                )
                notified = True
            except httpx.HTTPError:
                logger.warning(
                    "transfer_to_human_notify_send_error",
                    org_id=str(org_id),
                    notify_phone=notify_phone,
                    exc_info=True,
                )
    elif campaign_owner is not None:
        # Lead still lands on the campaign owner's dashboard below; we just
        # can't WhatsApp them. Not falling back to round-robin — that would
        # defeat the point of routing it to them.
        logger.warning(
            "transfer_to_human_campaign_owner_no_mobile",
            org_id=str(org_id),
            account_user_id=str(notify_account_user_id),
        )
    else:
        logger.warning("transfer_to_human_no_notify_phone", org_id=str(org_id))

    payload = {
        "reason": reason,
        "urgency": urgency,
        "user_id": str(user_id) if user_id else None,
        "org_id": str(org_id),
        "channel": channel,
        "phone": phone,
        "conversation_id": str(conversation_id) if conversation_id else None,
        "requested_at": datetime.now(UTC).isoformat(),
    }
    # redis-py stubs type rpush as `Awaitable[int] | int` because the same
    # method exists on the sync client — the async client always returns the
    # awaitable, so the await is correct at runtime.
    await redis.rpush(_HANDOFF_QUEUE_KEY, json.dumps(payload))  # type: ignore[misc]

    lead_id: str | None = None
    if lead is not None:
        # An escalation is a stronger, more current signal than whatever
        # intent the lead had before, so it overrides rather than
        # filling-if-blank. `notify_account_user_id` is already this lead's
        # existing owner when it had one (see `existing_owner` above), so
        # this reaffirms the same claim rather than reassigning it.
        lead.conversation_id = conversation_id
        lead.intent = "human_support"
        lead.metadata_ = {"reason": reason, "urgency": urgency}
        if notify_account_user_id is not None:
            lead.claimed_by_account_user_id = notify_account_user_id
            lead.claimed_at = datetime.now(UTC)
        await db.commit()
        lead_id = str(lead.id)

    logger.info(
        "transfer_to_human_enqueued",
        org_id=str(org_id),
        user_id=str(user_id) if user_id else None,
        urgency=urgency,
        lead_id=lead_id,
    )

    # Only say someone was notified when a notification really went out. The request itself is recorded either
    # way (queue + Human Support lead), so the agent can still promise a follow-up, but not a notification.
    return {
        "status": "ok",
        "notified": notified,
        "message": (
            "A team member has been notified and will follow up with you shortly."
            if notified
            else "Your request has been recorded for the team and they will follow up with you."
        ),
        "lead_id": lead_id,
    }


async def qualify_lead(
    db: AsyncSession,
    interested: bool,
    reason: str,
    name: str | None = None,
    user_id: UUID | None = None,
    campaign_target_id: UUID | None = None,
    channel: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Record a campaign call's qualification verdict.

    Only meaningful mid-campaign-call — ``campaign_target_id`` is injected by
    the voice adapter from call context, never supplied by the LLM. Writes a
    ``Lead`` row only when ``interested`` is true, so uninterested prospects
    never reach the CRM.
    """
    if campaign_target_id is None:
        logger.warning("qualify_lead_no_campaign_target")
        return {"status": "error", "reason": "no_campaign_target"}

    target = await db.get(CampaignTarget, campaign_target_id)
    if target is None:
        return {"status": "error", "reason": "campaign_target_not_found"}

    target.status = "completed"
    target.qualified = interested
    target.disposition_reason = reason

    lead_id: str | None = None
    if interested:
        org_id = target.org_id
        resolved_name = name or target.name
        user = await _get_or_create_user_by_phone(
            db, org_id=org_id, phone=target.phone, name=resolved_name
        )
        lead = await get_or_create_lead_for_user(
            db, org_id, user_id or user.id, name=resolved_name, phone=_normalize_phone(target.phone)
        )
        # A campaign qualification is a stronger, more current signal than
        # whatever intent/status the lead had before, so it overrides
        # rather than filling-if-blank.
        lead.intent = "qualified_campaign_lead"
        lead.channel = channel
        lead.status = "qualified"
        lead.metadata_ = {"campaign_id": str(target.campaign_id), "reason": reason}
        lead.tags = target.tags
        await db.flush()
        lead_id = str(lead.id)

    await db.commit()

    logger.info(
        "qualify_lead_recorded",
        campaign_target_id=str(campaign_target_id),
        interested=interested,
        lead_id=lead_id,
    )
    return {"status": "ok", "interested": interested, "lead_id": lead_id}


async def mark_not_interested(
    db: AsyncSession,
    reason: str,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Close the current customer's lead as lost when they clearly decline.

    Acts on that customer's most recent ``Lead`` for this org (the row the
    member's outbound call/message created — see
    ``admin._claim_customer_lead_for_member``). Sets ``status="lost"``,
    records the reason on ``metadata_``, and cancels any pending follow-up
    tasks so the customer isn't chased further. Leaves a ``converted`` lead
    untouched — a won deal isn't undone by a later "not interested".

    ``user_id``/``org_id`` are agent-layer context (the LLM args carry only
    ``reason``); a no-op when there's no user context or no lead yet.
    """
    org_id = org_id or _default_org_id()
    if user_id is None:
        return {"status": "error", "reason": "no_user_context"}

    lead = (
        await db.execute(
            select(Lead)
            .where(Lead.org_id == org_id, Lead.user_id == user_id)
            .order_by(Lead.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if lead is None:
        return {"status": "noop", "reason": "no_lead"}
    if lead.status == "converted":
        return {"status": "noop", "reason": "lead_converted", "lead_id": str(lead.id)}

    lead.status = "lost"
    meta = dict(lead.metadata_ or {})
    meta["not_interested_reason"] = reason
    lead.metadata_ = meta

    await db.execute(
        update(FollowUpTask)
        .where(FollowUpTask.lead_id == lead.id, FollowUpTask.status == "pending")
        .values(status="cancelled")
    )
    await db.commit()

    logger.info("mark_not_interested_recorded", lead_id=str(lead.id), org_id=str(org_id))
    return {"status": "ok", "lead_id": str(lead.id)}


async def lookup_customer(
    db: AsyncSession,
    phone: str,
    org_id: UUID | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Look up a user by phone within the caller's org.

    Returns the user's name and most-recent conversation timestamp, or
    ``{"found": False}`` when no row matches.
    """
    org_id = org_id or _default_org_id()
    digits = (await _org_phone(db, org_id, phone)).lstrip("+")

    user_stmt = select(User).where(User.org_id == org_id, User.phone.in_([digits, f"+{digits}"]))
    user = (await db.execute(user_stmt)).scalars().first()
    if user is None:
        return {"found": False}

    conv_stmt = (
        select(Conversation.started_at)
        .where(Conversation.user_id == user.id)
        .order_by(Conversation.started_at.desc())
        .limit(1)
    )
    last_seen = (await db.execute(conv_stmt)).scalar_one_or_none()

    return {
        "found": True,
        "user_id": str(user.id),
        "name": user.name,
        "phone": user.phone,
        "last_conversation_at": last_seen.isoformat() if last_seen else None,
    }


def _meta_error_code(exc: httpx.HTTPStatusError) -> int | None:
    try:
        body = exc.response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error.get("code") if isinstance(error, dict) else None


# Meta error 131047: "Re-engagement message" — the recipient has no open
# 24h customer-service session (the common case for a call-initiated send,
# since a phone call never opens one), so free-form text is rejected.
_REENGAGEMENT_ERROR_CODE = 131047


async def _session_open_for(
    db: AsyncSession, org_id: UUID, normalized: str, caller: User | None, channel: str | None
) -> bool:
    """Whether a free-form text/file to ``normalized`` can be delivered now.

    The contact we're chatting with on WhatsApp right now is always open (their
    current message isn't stored yet); anyone else — another number, or anyone
    reached from a phone call — needs an inbound WhatsApp message in the last 24h.
    """
    if channel == "whatsapp" and caller is not None and caller.phone and _same_phone(
        normalized, caller.phone
    ):
        return True
    return await _has_open_whatsapp_session(db, org_id, normalized)


async def _has_open_whatsapp_session(db: AsyncSession, org_id: UUID, phone: str) -> bool:
    """True if ``phone`` messaged us on WhatsApp in the last 24h.

    Meta can answer a plain text/file send to a number with no open session
    with HTTP 200 and only report the failure later in a status webhook,
    which the app doesn't read — so the tool would say "ok" for a message that
    never arrived. Checking our own inbound history first avoids relying on
    Meta's synchronous error. Matches on the last 10 digits, since stored
    numbers differ in country-code formatting.
    """
    digits = re.sub(r"\D", "", phone or "")[-10:]
    if not digits:
        return False
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    found = (
        await db.execute(
            select(Message.id)
            .join(User, User.id == Message.user_id)
            .where(
                Message.org_id == org_id,
                Message.role == "user",
                Message.channel == "whatsapp",
                Message.created_at >= cutoff,
                User.phone.like(f"%{digits}"),
            )
            .limit(1)
        )
    ).first()
    return found is not None

# Returned to the model with an outside-the-window failure so it retries with
# the one thing Meta allows there, instead of telling the caller "sent".
_OUTSIDE_WINDOW_HINT = (
    "This contact has no open 24h WhatsApp session (a phone call doesn't open one), so "
    "plain text/files are rejected. Retry now with send_whatsapp_template using an "
    "approved template from your instructions (company info/intro/follow-up). If none "
    "fits or it fails, call transfer_to_human (reason: the details they asked for and "
    "the number) so the team sends it, and tell the customer only that the team will "
    "share it shortly. NEVER mention templates, WhatsApp windows, Meta or any technical "
    "reason to the customer, and never claim it was sent."
)

_APPOINTMENT_TEMPLATE_NAME = "appointment_confirmation"

# Separate pre-approved template for reminders (see book_appointment's
# reminder FollowUpTasks below) — same 3 positional params (name, date,
# time) as _APPOINTMENT_TEMPLATE_NAME but reminder-specific wording ("this
# is a reminder that your appointment is scheduled for...").
_APPOINTMENT_REMINDER_TEMPLATE_NAME = "appointment_reminder"

# Reminders fire this many minutes before the appointment (see
# book_appointment) — 1 hour, 30 minutes, and 5 minutes out.
_APPOINTMENT_REMINDER_OFFSETS_MINUTES = (60, 30, 5)


async def _appointment_body_params(
    db: AsyncSession, template_name: str, *, name: str | None, date: str, time: str
) -> list[str]:
    """Body params for whichever appointment template the org picked (or the
    built-in default), sized to that template's own ``{{n}}`` count — same
    padding convention as ``_handoff_body_params``.

    A booking only ever carries three facts — who, date, and time — so a
    template with fewer than 3 variables gets that leading subset; one with
    more has the extra slots padded with the formatted time. Defaults to 3
    params if the chosen template has no local row (shouldn't happen — the
    dropdown only lists synced templates).
    """
    row = (
        await db.execute(select(WhatsAppTemplate).where(WhatsAppTemplate.name == template_name))
    ).scalars().first()
    count = len(row.param_labels) if row and row.param_labels is not None else 3
    formatted_time = _format_display_time(time)
    return ([name or "there", date, formatted_time] + [formatted_time] * count)[:count]


async def schedule_appointment_reminders(
    db: AsyncSession,
    org_id: UUID,
    lead_id: UUID,
    name: str | None,
    date: str,
    time: str,
    scheduled_at: datetime,
) -> None:
    """Queue the pre-appointment reminder FollowUpTasks (see
    ``_APPOINTMENT_REMINDER_OFFSETS_MINUTES``) for a just-booked appointment.

    Shared by ``book_appointment`` (AI-driven bookings) and the CRM's manual
    "New Appointment" dialog (``routers/appointments.py``) so both paths get
    identical reminder behavior. Only queues ``db.add`` calls — the caller is
    responsible for committing.
    """
    org = await db.get(Org, org_id)
    template_name = (
        org.appointment_reminder_template_name if org else None
    ) or _APPOINTMENT_REMINDER_TEMPLATE_NAME
    reminder_params = await _appointment_body_params(db, template_name, name=name, date=date, time=time)
    now = datetime.now(UTC)
    for offset_minutes in _APPOINTMENT_REMINDER_OFFSETS_MINUTES:
        reminder_at = scheduled_at - timedelta(minutes=offset_minutes)
        if reminder_at <= now:
            continue
        db.add(
            FollowUpTask(
                org_id=org_id,
                lead_id=lead_id,
                rule_id=None,
                run_at=reminder_at,
                status="pending",
                template_name=template_name,
                template_params=reminder_params,
            )
        )


async def send_appointment_confirmation(
    db: AsyncSession,
    org_id: UUID,
    appointment_id: UUID,
    phone: str | None,
    name: str | None,
    date: str,
    time: str,
) -> None:
    """Best-effort immediate WhatsApp confirmation for a just-booked
    appointment, via the org's chosen template (WhatsApp settings page) or
    the pre-approved ``appointment_confirmation`` default (works even with
    no open 24h session). A failed send must not undo the booking that
    already committed — callers invoke this after ``db.commit``.
    """
    if not phone:
        logger.warning(
            "appointment_confirmation_send_failed",
            appointment_id=str(appointment_id),
            reason="no_phone_number_available",
        )
        return

    org = await db.get(Org, org_id)
    meta_creds = resolve_meta_credentials(org)
    if meta_creds is None:
        logger.warning(
            "appointment_confirmation_not_configured",
            appointment_id=str(appointment_id),
            org_id=str(org_id),
        )
        return

    normalized = normalize_phone(phone, org.default_country_code if org else None)
    try:
        await _send_appointment_confirmation_template(
            db, org, org_id, meta_creds.access_token, normalized, name, date, time
        )
    except httpx.HTTPError:
        logger.warning(
            "appointment_confirmation_send_error",
            appointment_id=str(appointment_id),
            exc_info=True,
        )


async def _send_appointment_confirmation_template(
    db: AsyncSession,
    org: Org | None,
    org_id: UUID,
    access_token: str,
    to_e164: str,
    name: str | None,
    date: str,
    time: str,
) -> None:
    """Send the org's appointment-confirmation template to ``to_e164``.

    Uses the org's chosen template (or the built-in default) with the
    language it was actually approved in — sending under the wrong language
    code makes Meta answer "template does not exist" even though it's
    approved. Raises ``httpx.HTTPError`` on failure.
    """
    template_name = (
        org.appointment_confirmation_template_name if org else None
    ) or _APPOINTMENT_TEMPLATE_NAME
    row = (
        await db.execute(
            select(WhatsAppTemplate).where(
                WhatsAppTemplate.org_id == org_id, WhatsAppTemplate.name == template_name
            )
        )
    ).scalars().first()
    body_params = await _appointment_body_params(db, template_name, name=name, date=date, time=time)
    phone_number_id = await get_default_whatsapp_number_id(db, org_id)
    sent = await wa_client.send_template(
        access_token,
        to_e164,
        template_name,
        language_code=(row.language if row and row.language else "en_US"),
        body_params=body_params,
        phone_number_id=phone_number_id,
    )
    await record_whatsapp_sent(org_id, source="appointment_confirmation", response=sent)
    await record_outbound_template(org_id, to_e164, template_name, body_params)


async def send_whatsapp_message(
    db: AsyncSession,
    message: str,
    phone: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    appointment_date: str | None = None,
    appointment_time: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Send a free-form WhatsApp text to the caller, from either channel.

    Lets the AI act on "send that to me on WhatsApp" mid-call, and lets a
    WhatsApp conversation send a message to a *different* number the caller
    names. ``phone`` is optional: when omitted, falls back to the current
    caller's own number (resolved via ``user_id``) — the common case.

    Free-form text only works inside Meta's 24h customer-service window
    (the recipient must have messaged us recently). A call never opens that
    window, so a voice caller's first WhatsApp send is normally *outside*
    it and Meta rejects it with error 131047 ("re-engagement message"). When
    that happens and the caller supplied ``appointment_date``/
    ``appointment_time`` (i.e. this is a booking confirmation), we retry via
    the pre-approved ``appointment_confirmation`` template, which — being
    Meta-approved — is allowed to reach someone with no open session. Any
    other free-form send outside the window still surfaces as
    ``status="error"`` so the model can tell the caller a human follow-up is
    needed instead.
    """
    org_id = org_id or _default_org_id()

    target_phone = phone
    caller: User | None = None
    if user_id is not None:
        caller = await db.get(User, user_id)
    if not target_phone:
        target_phone = caller.phone if caller else None

    if not target_phone:
        return {"status": "error", "reason": "no_phone_number_available"}

    org = await db.get(Org, org_id)
    meta_creds = resolve_meta_credentials(org)
    if meta_creds is None:
        return {"status": "error", "reason": "whatsapp_not_configured"}
    if not await is_within_plan_limit(db, org_id, "whatsapp_messages"):
        return {"status": "error", "reason": "plan_limit_reached"}

    normalized = normalize_phone(target_phone, org.default_country_code if org else None)
    if phone:  # a number the caller dictated: reject a mis-heard one so the agent asks again instead of texting a stranger
        bad = phone_problem(normalized, org.default_country_code if org else None)
        if bad:
            return bad
    phone_number_id = await get_default_whatsapp_number_id(db, org_id)

    # An appointment confirmation goes straight out as the approved template:
    # the recipient (especially a number the caller named) usually has no open
    # 24h session, so trying plain text first would just fail.
    if appointment_date and appointment_time:
        try:
            await _send_appointment_confirmation_template(
                db,
                org,
                org_id,
                meta_creds.access_token,
                normalized,
                caller.name if caller and caller.name else None,
                appointment_date,
                appointment_time,
            )
        except httpx.HTTPError as exc2:
            logger.warning(
                "send_whatsapp_message_template_fallback_failed",
                phone=normalized,
                error=str(exc2),
                meta_error=wa_client._meta_error_detail(exc2),
            )
        else:
            logger.info(
                "send_whatsapp_message_tool_ok",
                phone=normalized,
                org_id=str(org_id),
                via="template",
            )
            return {"status": "ok", "phone": normalized, "via": "template"}

    if not await _session_open_for(db, org_id, normalized, caller, channel):
        logger.info("send_whatsapp_message_tool_no_open_session", phone=normalized)
        return {
            "status": "error",
            "reason": "outside_24h_window",
            "hint": _OUTSIDE_WINDOW_HINT,
        }

    try:
        sent_text = await wa_client.send_text(
            meta_creds.access_token, normalized, message, phone_number_id=phone_number_id
        )
        await record_whatsapp_sent(org_id, source="send_whatsapp_message_tool", response=sent_text)
        await record_outbound_whatsapp(org_id, normalized, message)
    except httpx.HTTPStatusError as exc:
        if _meta_error_code(exc) == _REENGAGEMENT_ERROR_CODE:
            logger.info("send_whatsapp_message_tool_outside_window", phone=normalized)
            return {
                "status": "error",
                "reason": "outside_24h_window",
                "hint": _OUTSIDE_WINDOW_HINT,
            }
        logger.warning(
            "send_whatsapp_message_tool_failed",
            phone=normalized,
            error=str(exc),
        )
        return {"status": "error", "reason": "whatsapp_send_failed"}
    except httpx.HTTPError as exc:
        logger.warning(
            "send_whatsapp_message_tool_failed",
            phone=normalized,
            error=str(exc),
        )
        return {"status": "error", "reason": "whatsapp_send_failed"}

    logger.info("send_whatsapp_message_tool_ok", phone=normalized, org_id=str(org_id), via="text")
    return {"status": "ok", "phone": normalized}


async def _send_file_via_template(
    db: AsyncSession,
    org_id: UUID,
    access_token: str,
    normalized: str,
    resolved: Any,
    phone_number_id: str | None,
) -> dict[str, Any]:
    """Deliver a file to a contact with no open session, as the media header
    of an approved template. Uses any active template whose header matches the
    file's type and that needs no body variables we can't know; if none works
    the model gets the hint (retry/escalate) instead of a false "sent"."""
    for template in await load_active_templates(db, org_id):
        if (template.header_type or "").upper() != resolved.media_type.upper():
            continue
        if template.param_labels or any(
            b.get("type") in ("COPY_CODE",)
            or (b.get("type") == "URL" and "{{1}}" in (b.get("url") or ""))
            for b in (template.buttons or [])
        ):
            continue
        try:
            await wa_client.send_template(
                access_token,
                normalized,
                template.name,
                language_code=template.language,
                header_params=[asset_public_url(resolved)],
                header_type=template.header_type,
                phone_number_id=phone_number_id,
            )
        except httpx.HTTPError:
            continue
        logger.info(
            "send_whatsapp_file_tool_ok",
            phone=normalized,
            file=resolved.name,
            via="template",
            template=template.name,
        )
        return {"status": "ok", "phone": normalized, "file": resolved.name, "via": "template"}
    return {"status": "error", "reason": "outside_24h_window", "hint": _OUTSIDE_WINDOW_HINT}


async def send_whatsapp_file(
    db: AsyncSession,
    name: str,
    caption: str | None = None,
    phone: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Send one of the org's saved WhatsApp media assets to the contact.

    Resolves ``name`` against the org's library (see
    ``core/whatsapp_assets.py``), then hands Meta a public link to the file
    (``routers/media.py`` serves the bytes). Media, like free-form text,
    only reaches a contact inside Meta's 24h window — outside it Meta
    rejects with error 131047 and this returns ``reason="outside_24h_window"``
    so the model can ask the contact to message first.
    """
    org_id = org_id or _default_org_id()

    target_phone = phone
    caller: User | None = None
    if user_id is not None:
        caller = await db.get(User, user_id)
    if not target_phone:
        target_phone = caller.phone if caller else None
    if not target_phone:
        return {"status": "error", "reason": "no_phone_number_available"}

    resolved = await resolve_asset(db, org_id, name)
    if resolved is None:
        available = [a.name for a in await load_org_assets(db, org_id)]
        return {
            "status": "error",
            "reason": "no_matching_file",
            "requested": name,
            "available": available,
        }
    if isinstance(resolved, list):
        return {"status": "error", "reason": "ambiguous_file_name", "matches": resolved}

    org = await db.get(Org, org_id)
    meta_creds = resolve_meta_credentials(org)
    if meta_creds is None:
        return {"status": "error", "reason": "whatsapp_not_configured"}

    normalized = normalize_phone(target_phone, org.default_country_code if org else None)
    if phone:  # a number the caller dictated: reject a mis-heard one so the agent asks again instead of texting a stranger
        bad = phone_problem(normalized, org.default_country_code if org else None)
        if bad:
            return bad
    phone_number_id = await get_default_whatsapp_number_id(db, org_id)

    if not await _session_open_for(db, org_id, normalized, caller, channel):
        logger.info("send_whatsapp_file_tool_no_open_session", phone=normalized, file=resolved.name)
        return await _send_file_via_template(
            db, org_id, meta_creds.access_token, normalized, resolved, phone_number_id
        )

    try:
        sent = await wa_client.send_media(
            meta_creds.access_token,
            normalized,
            resolved.media_type,
            asset_public_url(resolved),
            caption=caption,
            filename=resolved.filename,
            phone_number_id=phone_number_id,
        )
    except httpx.HTTPStatusError as exc:
        if _meta_error_code(exc) == _REENGAGEMENT_ERROR_CODE:
            logger.info(
                "send_whatsapp_file_tool_outside_window",
                phone=normalized,
                file=resolved.name,
            )
            return await _send_file_via_template(
                db, org_id, meta_creds.access_token, normalized, resolved, phone_number_id
            )
        logger.warning(
            "send_whatsapp_file_tool_failed", phone=normalized, error=str(exc)
        )
        return {"status": "error", "reason": "whatsapp_send_failed"}
    except httpx.HTTPError as exc:
        logger.warning(
            "send_whatsapp_file_tool_failed", phone=normalized, error=str(exc)
        )
        return {"status": "error", "reason": "whatsapp_send_failed"}

    logger.info(
        "send_whatsapp_file_tool_ok",
        phone=normalized,
        org_id=str(org_id),
        file=resolved.name,
        media_type=resolved.media_type,
    )

    # Usage metering (req §6's media-processing bullet): the outbound send
    # itself (whatsapp_messages) plus the bytes transferred (bandwidth_gb),
    # keyed to Meta's own outbound message id when present so a retried
    # tool call never double-counts.
    outbound_messages = sent.get("messages") if isinstance(sent, dict) else None
    outbound_id = None
    if isinstance(outbound_messages, list) and outbound_messages:
        first = outbound_messages[0]
        if isinstance(first, dict) and isinstance(first.get("id"), str):
            outbound_id = first["id"]
    event_key = outbound_id or f"{resolved.id}:{normalized}"
    try:
        await record_usage(
            db,
            organization_id=org_id,
            event_id=deterministic_event_id("whatsapp_media_outbound", event_key),
            service="whatsapp",
            usage_type="whatsapp_messages",
            quantity=1,
            unit="messages",
            provider="meta",
            source="send_whatsapp_file_tool",
            metadata={"direction": "outbound", "media_type": resolved.media_type},
        )
        await record_usage(
            db,
            organization_id=org_id,
            event_id=deterministic_event_id("whatsapp_media_bandwidth", event_key),
            service="network",
            usage_type="bandwidth_gb",
            quantity=resolved.size_bytes / (1024**3),
            unit="gb",
            source="send_whatsapp_file_tool",
        )
        await db.commit()
    except Exception:  # noqa: BLE001
        # `db` is the agent turn's shared session — a failed commit must be
        # rolled back rather than left pending, or the next tool call /
        # persist_turn in this same turn would inherit a broken
        # transaction. Matches every other try/commit/except pattern in
        # this codebase (e.g. routers/crm.py).
        await db.rollback()
        logger.exception("usage_metering_failed", file=resolved.name)

    return {"status": "ok", "phone": normalized, "file": resolved.name}


async def send_whatsapp_template(
    db: AsyncSession,
    name: str,
    body_params: list[str] | None = None,
    header_param: str | None = None,
    button_values: list[dict[str, Any]] | None = None,
    phone: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Send one of the org's approved WhatsApp templates to the contact.

    Resolves ``name`` against the org's active templates (see
    ``core/whatsapp_template_catalog.py``, which also lists them in the
    system prompt), then submits them exactly like the human-driven "Send
    WhatsApp Message" form does (``routers/admin.py``'s outbound_whatsapp).
    Unlike ``send_whatsapp_message``, this reaches a contact with no open
    24h session, since Meta-approved templates are the one way to do that.
    """
    org_id = org_id or _default_org_id()

    target_phone = phone
    caller: User | None = None
    if user_id is not None:
        caller = await db.get(User, user_id)
    if not target_phone:
        target_phone = caller.phone if caller else None
    if not target_phone:
        return {"status": "error", "reason": "no_phone_number_available"}

    resolved = await resolve_template(db, org_id, name)
    if resolved is None:
        return {"status": "error", "reason": "no_matching_template", "requested": name}
    if isinstance(resolved, list):
        return {"status": "error", "reason": "ambiguous_template_name", "matches": resolved}

    org = await db.get(Org, org_id)
    meta_creds = resolve_meta_credentials(org)
    if meta_creds is None:
        return {"status": "error", "reason": "whatsapp_not_configured"}
    if not await is_within_plan_limit(db, org_id, "whatsapp_messages"):
        return {"status": "error", "reason": "plan_limit_reached"}

    normalized = normalize_phone(target_phone, org.default_country_code if org else None)
    if phone:  # a number the caller dictated: reject a mis-heard one so the agent asks again instead of texting a stranger
        bad = phone_problem(normalized, org.default_country_code if org else None)
        if bad:
            return bad
    phone_number_id = await get_default_whatsapp_number_id(db, org_id)

    # A media header (IMAGE/VIDEO/DOCUMENT) has no {{1}} — the header IS the
    # parameter, and Meta rejects the send outright if it's missing ("Format
    # mismatch, expected IMAGE, received UNKNOWN"). header_param there names
    # one of the org's saved WhatsApp files (see send_whatsapp_file) so the
    # model doesn't need a real hosted URL of its own; a raw https:// URL
    # also works if the model already has one.
    header_type = (resolved.header_type or "").upper()
    is_media_header = header_type in {"IMAGE", "VIDEO", "DOCUMENT"}
    if is_media_header and not header_param:
        return {"status": "error", "reason": "header_media_required", "header_type": header_type}

    header_value = header_param
    if is_media_header and header_param and not header_param.lower().startswith("http"):
        asset = await resolve_asset(db, org_id, header_param)
        if asset is None:
            return {"status": "error", "reason": "no_matching_header_file", "requested": header_param}
        if isinstance(asset, list):
            return {"status": "error", "reason": "ambiguous_header_file_name", "matches": asset}
        header_value = asset_public_url(asset)

    button_params = (
        [{"index": b.get("index", 0), "type": _button_type_at(resolved, b.get("index", 0)), "value": b.get("value")}
         for b in button_values]
        if button_values
        else None
    )

    try:
        sent_tpl = await wa_client.send_template(
            meta_creds.access_token,
            normalized,
            resolved.name,
            language_code=resolved.language,
            body_params=body_params,
            header_params=[header_value] if header_value else None,
            header_type=resolved.header_type,
            button_params=button_params,
            phone_number_id=phone_number_id,
        )
        await record_whatsapp_sent(org_id, source="send_whatsapp_template_tool", response=sent_tpl)
        await record_outbound_template(
            org_id, normalized, resolved.name, body_params, [header_value] if header_value else None
        )
    except httpx.HTTPError as exc:
        logger.warning(
            "send_whatsapp_template_tool_failed",
            phone=normalized,
            template=resolved.name,
            error=str(exc),
        )
        return {"status": "error", "reason": "whatsapp_send_failed"}

    logger.info(
        "send_whatsapp_template_tool_ok",
        phone=normalized,
        org_id=str(org_id),
        template=resolved.name,
    )
    return {"status": "ok", "phone": normalized, "template": resolved.name}


def _button_type_at(template: WhatsAppTemplate, index: int) -> str:
    """Meta's send-time button sub_type ('url' or 'copy_code') for the
    template's button at this position — falls back to 'url' if out of
    range/unrecognized so a malformed model call still gets a sane attempt."""
    buttons = template.buttons or []
    if 0 <= index < len(buttons):
        btype = buttons[index].get("type")
        if btype == "COPY_CODE":
            return "copy_code"
    return "url"


# Deterministic backstop for a recurring misfire: gpt-4o-mini sometimes reads
# "connect me to a human/agent/team member" as a request to be *called*, and
# picks this tool instead of transfer_to_human — which would actually ring
# the lead's own phone instead of just WhatsApp-notifying the org's team.
# Prompt wording alone (see WHATSAPP_APPEND) wasn't reliable enough, so this
# checks the current turn's raw text and refuses to place the call outright
# whenever it names a human rather than asking for the AI back on voice.
_HUMAN_HANDOFF_KEYWORDS = re.compile(
    r"\b(human|agent|representative|real\s+person|team\s*member|"
    r"someone\s+from\s+(?:your|the)\s+team)\b",
    re.IGNORECASE,
)


async def initiate_ai_call(
    db: AsyncSession,
    phone: str | None = None,
    reason: str | None = None,
    user_id: UUID | None = None,
    org_id: UUID | None = None,
    channel: str | None = None,
    raw_message: str | None = None,
    **_: Any,
) -> dict[str, Any]:
    """Place an outbound AI voice call to the caller.

    From WhatsApp: defaults to the chatting contact's own number if none is
    given. From an active voice call: places a SECOND, independent call to
    an explicitly-given different number, alongside (not instead of) the
    one in progress — that call keeps running untouched; this just starts
    another one, same as the campaign dialer or the WhatsApp path do,
    reusing the same Plivo/Twilio failover ``routers/admin.py``'s
    ``outbound_call`` endpoint uses, dialing from the org's own number when
    it has one.
    """
    if raw_message and _HUMAN_HANDOFF_KEYWORDS.search(raw_message):
        logger.info(
            "initiate_ai_call_blocked_human_request",
            org_id=str(org_id) if org_id else None,
        )
        return {
            "status": "error",
            "reason": "this_is_a_human_handoff_request_call_transfer_to_human_instead",
        }

    org_id = org_id or _default_org_id()

    caller = await db.get(User, user_id) if user_id is not None else None

    target_phone = phone
    if not target_phone and caller is not None:
        target_phone = caller.phone

    if not target_phone:
        return {"status": "error", "reason": "no_phone_number_available"}

    org = await db.get(Org, org_id)
    normalized = normalize_phone(target_phone, org.default_country_code if org else None)
    if phone:  # a number the caller dictated: reject a mis-heard one so the agent asks again instead of texting a stranger
        bad = phone_problem(normalized, org.default_country_code if org else None)
        if bad:
            return bad

    if (
        channel == "voice"
        and caller is not None
        and caller.phone
        and _same_phone(normalized, caller.phone)
    ):
        # "Call me on this number" on a live call means the caller's OWN
        # number — they want a call after this one ends. Ringing it right now
        # would hit their busy line, so dial it a little later, once they've
        # hung up. (WhatsApp never hit this: no call is in progress there.)
        task = asyncio.create_task(_dial_self_after_hangup(org_id, normalized))
        _background_calls.add(task)
        task.add_done_callback(_background_calls.discard)
        logger.info("initiate_ai_call_deferred_to_caller_number", phone=normalized)
        return {
            "status": "ok",
            "phone": normalized,
            "scheduled": True,
            "note": "Will ring this same number in under a minute, after this call ends.",
        }

    return await _place_ai_call(db, org, org_id, normalized)


_background_calls: set[asyncio.Task[None]] = set()

# How long to wait for the caller to hang up before ringing them back, and how
# many times to retry when the line is still busy.
_SELF_CALLBACK_DELAYS_S = (35, 30, 45)


async def _place_ai_call(
    db: AsyncSession, org: Org | None, org_id: UUID, normalized: str
) -> dict[str, Any]:
    """Dial ``normalized`` from the org's own number (Plivo/Twilio failover)."""
    plivo_creds = resolve_plivo_credentials(org)
    twilio_creds = resolve_twilio_credentials(org)

    if not voice_failover.is_configured(plivo_creds, twilio_creds):
        return {"status": "error", "reason": "calling_not_configured"}

    plivo_from, twilio_from = (
        await get_rotating_numbers(db, get_redis_pool(), org_id) if org else (None, None)
    )

    answer_url = f"{settings.public_base_url.rstrip('/')}/voice/answer?org_id={org_id}"
    try:
        _result, provider = await voice_failover.initiate_call(
            plivo_creds,
            twilio_creds,
            normalized,
            answer_url,
            plivo_from_number=plivo_from,
            twilio_from_number=twilio_from,
            preferred_provider=org.preferred_voice_provider if org else None,
        )
    except (httpx.HTTPError, RuntimeError) as exc:
        logger.warning(
            "initiate_ai_call_tool_failed",
            phone=normalized,
            error=str(exc),
        )
        return {"status": "error", "reason": "call_failed"}

    logger.info(
        "initiate_ai_call_tool_ok", phone=normalized, org_id=str(org_id), provider=provider
    )
    return {"status": "ok", "phone": normalized, "provider": provider}


async def _dial_self_after_hangup(org_id: UUID, normalized: str) -> None:
    """Background: ring the caller back once their current call has ended."""
    from apps.api.db.session import AsyncSessionLocal

    for delay in _SELF_CALLBACK_DELAYS_S:
        await asyncio.sleep(delay)
        try:
            async with AsyncSessionLocal() as db:
                org = await db.get(Org, org_id)
                result = await _place_ai_call(db, org, org_id, normalized)
        except Exception:  # noqa: BLE001
            logger.warning("self_callback_attempt_failed", phone=normalized, exc_info=True)
            continue
        if result.get("status") == "ok":
            return
        if result.get("reason") == "calling_not_configured":
            return
    logger.warning("self_callback_gave_up", phone=normalized, org_id=str(org_id))


# ---------------------------------------------------------------------------
# Dispatch table — looked up by the agent loop. Handlers expect ``db`` first
# and accept ``user_id`` as an optional kwarg the agent may inject.
# ---------------------------------------------------------------------------


ToolHandler = Callable[..., Awaitable[dict[str, Any]]]

DISPATCH_TABLE: dict[str, ToolHandler] = {
    "capture_lead": capture_lead,
    "book_appointment": book_appointment,
    "request_callback": request_callback,
    "transfer_to_human": transfer_to_human,
    "qualify_lead": qualify_lead,
    "mark_not_interested": mark_not_interested,
    "lookup_customer": lookup_customer,
    "send_whatsapp_message": send_whatsapp_message,
    "send_whatsapp_file": send_whatsapp_file,
    "send_whatsapp_template": send_whatsapp_template,
    "send_whatsapp_details": send_whatsapp_details,
    "initiate_ai_call": initiate_ai_call,
}
