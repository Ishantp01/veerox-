from __future__ import annotations

import asyncio
import csv
import io
import json
import re
import secrets
from collections.abc import Iterable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import openpyxl
import structlog
from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    UploadFile,
)
from fastapi.responses import Response as RawResponse
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ValidationError
from sqlalchemy import String, case, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from apps.api import pilot
from apps.api.channels.voice import elevenlabs_client
from apps.api.channels.voice import compliance as voice_compliance
from apps.api.channels.voice import greeting as voice_greeting
from apps.api.channels.voice import voice_preview
from apps.api.channels.voice import voice_profile as voice_profile_mod
from apps.api.channels.voice import failover as voice_failover
from apps.api.channels.voice import capacity as voice_capacity
from apps.api.channels.voice import plivo_client as voice_plivo
from apps.api.channels.voice.org_numbers import (
    get_default_numbers,
    get_default_whatsapp_number_id,
    get_rotating_numbers,
    replace_org_phone_numbers,
)
from apps.api.channels.voice.plivo_provisioning import fire_and_forget_register_org_plivo_numbers
from apps.api.channels.whatsapp.webhook_registration import fire_and_forget_register_org_webhook
from apps.api.channels.voice.realtime_bridge import start_precall_connect
from apps.api.channels.whatsapp import client as wa_client
from apps.api.config import settings
from apps.api.core.plan_limits import enforce_plan_limit
from apps.api.core.crypto import decrypt_secret, encrypt_secret, mask_secret
from apps.api.core.llm import chat_completion
from apps.api.core.phone import normalize_phone, phone_problem
from apps.api.core.template_scope import ensure_template_matches_number
from apps.api.core.org_credentials import (
    resolve_meta_credentials,
    resolve_plivo_credentials,
    resolve_twilio_credentials,
)
from apps.api.core.prompts import OUTBOUND_CALL_PROMPT, WHATSAPP_APPEND, render_voice_append
from apps.api.core.tools import (
    TOOL_DEFINITIONS,
    _get_or_create_user_by_phone,
    _normalize_phone,
    get_or_create_lead_for_user,
)
from apps.api.core.usage import deterministic_event_id, record_usage, record_whatsapp_sent
from apps.api.core.whatsapp_assets import (
    MAX_ASSET_BYTES,
    asset_public_url,
    media_type_for_mime,
    resolve_asset,
)
from apps.api.db.models import (
    AccountUser,
    CallCampaign,
    CampaignTarget,
    Contact,
    Conversation,
    FollowUpTask,
    Lead,
    LeadStatusPreset,
    Message,
    Org,
    QualificationCriteriaPreset,
    Script,
    User,
    WhatsAppAsset,
    WhatsAppTemplate,
)
from apps.api.db.models.org_membership import OrgMembership
from apps.api.db.models.org_phone_number import OrgPhoneNumber
from apps.api.deps import (
    AnalyticsScopeDep,
    CurrentOrg,
    CurrentOrgDep,
    CurrentUserDep,
    DbDep,
    MemberScopeDep,
    RedisDep,
    RequestAccountUserDep,
    RequestOrgDep,
    SessionPayloadDep,
    is_org_feature_enabled,
    owned_lead_user_ids,
    require_feature,
    verify_admin_or_session,
    verify_platform_admin,
)
from apps.api.core.chat_threads import (
    get_or_create_whatsapp_conversation,
    unified_whatsapp_enabled,
)
from apps.api.core.user_lookup import find_user_by_phone
from apps.api.core.whatsapp_render import render_template_message
from apps.api.rate_limit import limiter
from apps.api.redis_client import ERROR_COUNTER_KEY_FMT
from apps.api.schemas.admin import (
    CallingSettingsIn,
    VoicePreviewIn,
    VoiceProfileSettingsIn,
    VoiceProfileSettingsOut,
    VoiceComplianceSettingsIn,
    VoiceComplianceSettingsOut,
    VoiceGreetingSettingsIn,
    VoiceGreetingSettingsOut,
    CallingSettingsOut,
    CountryCodeSettingsIn,
    CountryCodeSettingsOut,
    KillSwitchIn,
    KillSwitchOut,
    MetaCredentialsSettingsIn,
    MetaCredentialsSettingsOut,
    OutboundCallIn,
    OutboundCallOut,
    OpenAIKeySettingsIn,
    OpenAIKeySettingsOut,
    OrgNumbersIn,
    OrgNumbersOut,
    OutboundWhatsappIn,
    OutboundWhatsappOut,
    TemplateButtonSendParam,
    PlivoCredentialsSettingsIn,
    PlivoCredentialsSettingsOut,
    PromptsOut,
    ScriptIn,
    ScriptOut,
    TwilioCredentialsSettingsIn,
    TwilioCredentialsSettingsOut,
    WhatsAppSettingsIn,
    WhatsAppSettingsOut,
)
from apps.api.schemas.org_numbers import OrgPhoneNumberOut
from apps.api.schemas.qualification_criteria_preset import (
    QualificationCriteriaPresetCreateIn,
    QualificationCriteriaPresetOut,
    QualificationCriteriaPresetUpdateIn,
)
from apps.api.schemas.script import ScriptCreateIn, ScriptUpdateIn
from apps.api.schemas.script import ScriptOut as ScriptLibraryOut
from apps.api.schemas.whatsapp_asset import WhatsAppAssetOut, WhatsAppAssetUpdateIn
from apps.api.schemas.campaign import (
    CampaignCounts,
    CampaignCreateResult,
    CampaignDetailOut,
    CampaignOut,
    CampaignScheduleIn,
    CampaignStatusUpdateOut,
    CampaignTargetOut,
    CampaignUpdateIn,
)
from apps.api.schemas.conversation import (
    ConversationOut,
    ConversationSummaryOut,
    ConversationUpdateIn,
    MessageOut,
)
from apps.api.schemas.lead import (
    LEAD_QUALIFICATION_STATUSES,
    LEAD_STATUSES,
    LeadBulkImportIn,
    LeadDetailOut,
    LeadImportRow,
    LeadOut,
    LeadUpdateIn,
)
from apps.api.schemas.lead_status_preset import LeadStatusPresetCreateIn, LeadStatusPresetOut
from apps.api.schemas.reports import ReportsCampaignRow, ReportsTimeseriesPoint

logger = structlog.get_logger(__name__)

router = APIRouter(
    prefix="/admin", tags=["admin"], dependencies=[Depends(verify_admin_or_session)]
)

# Redis keys / channels used by the control plane.
KILL_SWITCH_KEY = "veerox:kill_switch"
HUMAN_HANDOFF_QUEUE = "human_handoff_queue"


# Cost constants used by usd_spend_today. These mirror the planned values from
# implementation-plan.md §5.6 and intentionally live here rather than in
# apps/api/core/costs.py because that file is owned by worker 1 and may not
# exist yet. Once core/costs.py lands these can be re-imported from there.
_INPUT_USD_PER_TOKEN = 2.50 / 1_000_000  # $2.50 / 1M input tokens
_OUTPUT_USD_PER_TOKEN = 10.00 / 1_000_000  # $10.00 / 1M output tokens
_REALTIME_AUDIO_USD_PER_SECOND = 0.30 / 60.0  # $0.30 / minute of realtime audio


def _today_start_utc() -> datetime:
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


@router.get("/stats")
async def get_stats(
    db: DbDep,
    redis: RedisDep,
    scope_org_id: AnalyticsScopeDep,
    x_admin_token: str | None = Header(None),
) -> dict:
    """Today's activity counters. Scoped to the caller's own org for a
    normal customer, platform-wide only for the platform admin — see
    `resolve_analytics_scope_org_id`, where `scope_org_id is None` is what
    "count every org" means.

    NOT cached, deliberately: the dashboard explicitly invalidates and
    refetches this query right after actions like placing a call or sending
    WhatsApp (useOutbound.ts) specifically to show the just-updated count —
    a server-side cache here would silently defeat that invalidation and
    make the dashboard look broken ("I did the thing but the number didn't
    change") for the length of the cache window. A round trip is worth
    paying for correctness here.
    """
    today_start = _today_start_utc()

    def scoped(stmt, model):  # noqa: ANN001, ANN202 — SQLAlchemy Select generics
        return stmt if scope_org_id is None else stmt.where(model.org_id == scope_org_id)

    def _count_if(condition):  # noqa: ANN001, ANN202 — SQLAlchemy boolean expr
        return func.sum(case((condition, 1), else_=0))

    def _scalar(stmt, model):  # noqa: ANN001, ANN202 — SQLAlchemy Select generics
        return scoped(stmt, model).scalar_subquery()

    # All 9 counters folded into ONE round trip via scalar subqueries, rather
    # than 4 separate awaited queries (one per table) — DB is a remote Neon
    # instance (see .env), so every extra round trip is real latency on a
    # page loaded on every dashboard visit. Postgres plans/executes these
    # subqueries together; only the network round trip is what we're saving.
    combined_stmt = select(
        _scalar(
            select(func.count()).select_from(User).where(User.created_at >= today_start), User
        ).label("users_today"),
        _scalar(
            select(func.count())
            .select_from(Conversation)
            .where(Conversation.channel == "voice", Conversation.started_at >= today_start),
            Conversation,
        ).label("calls_today"),
        _scalar(
            select(func.coalesce(_count_if(Message.channel == "whatsapp"), 0)).where(
                Message.created_at >= today_start
            ),
            Message,
        ).label("whatsapp_messages_today"),
        _scalar(
            select(func.coalesce(func.sum(Message.tokens_in), 0)).where(
                Message.created_at >= today_start
            ),
            Message,
        ).label("tokens_in_sum"),
        _scalar(
            select(func.coalesce(func.sum(Message.tokens_out), 0)).where(
                Message.created_at >= today_start
            ),
            Message,
        ).label("tokens_out_sum"),
        _scalar(
            select(func.coalesce(func.sum(Message.audio_secs), 0.0)).where(
                Message.created_at >= today_start
            ),
            Message,
        ).label("audio_secs_sum"),
        _scalar(
            select(func.count()).select_from(Lead).where(Lead.created_at >= today_start), Lead
        ).label("leads_today"),
        _scalar(
            select(func.coalesce(_count_if(Lead.channel == "voice"), 0)).where(
                Lead.created_at >= today_start
            ),
            Lead,
        ).label("leads_today_voice"),
        _scalar(
            select(func.coalesce(_count_if(Lead.channel == "whatsapp"), 0)).where(
                Lead.created_at >= today_start
            ),
            Lead,
        ).label("leads_today_whatsapp"),
    )

    # error_count_today — Redis counter keyed by today's UTC date. Written by
    # apps.api.redis_client.record_error(), called from each channel/worker's
    # top-level catch-all (whatsapp adapter, voice realtime bridge, campaign
    # dialer tick). It's a single platform-wide counter with no org
    # dimension, so it's only meaningful — and only reported — for the
    # platform admin; a customer org would otherwise see error counts driven
    # by other tenants' traffic. Runs concurrently with the DB round trip
    # above — separate connection, nothing shared to serialize on.
    async def _load_error_count() -> int:
        if scope_org_id is not None:
            return 0
        today_key = ERROR_COUNTER_KEY_FMT.format(date=datetime.now(UTC).date().isoformat())
        raw_err = await redis.get(today_key)
        try:
            return int(raw_err) if raw_err is not None else 0
        except (TypeError, ValueError):
            return 0

    combined_result, error_count_today = await asyncio.gather(
        db.execute(combined_stmt), _load_error_count()
    )
    (
        users_today,
        calls_today,
        whatsapp_messages_today,
        tokens_in_sum,
        tokens_out_sum,
        audio_secs_sum,
        leads_today,
        leads_today_voice,
        leads_today_whatsapp,
    ) = combined_result.one()

    usd_spend_today = (
        float(tokens_in_sum) * _INPUT_USD_PER_TOKEN
        + float(tokens_out_sum) * _OUTPUT_USD_PER_TOKEN
        + float(audio_secs_sum) * _REALTIME_AUDIO_USD_PER_SECOND
    )

    return {
        "users_today": users_today,
        "calls_today": calls_today,
        "whatsapp_messages_today": whatsapp_messages_today,
        "leads_today": leads_today,
        "leads_today_voice": leads_today_voice,
        "leads_today_whatsapp": leads_today_whatsapp,
        "p50_turn_latency_ms": None,
        "usd_spend_today": round(usd_spend_today, 6),
        "error_count_today": error_count_today,
    }


@router.get(
    "/reports/timeseries",
    response_model=list[ReportsTimeseriesPoint],
    dependencies=[Depends(require_feature("reports"))],
)
async def get_reports_timeseries(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    x_admin_token: str | None = Header(None),
    days: int = Query(30, ge=1, le=365),
) -> list[ReportsTimeseriesPoint]:
    """Daily trend data for the sales reports page — the historical
    counterpart to GET /admin/stats, which only ever covers "today". Carries
    the same org scoping: a customer sees only their own org's trend, the
    platform admin sees every org's combined.

    Buckets by ``func.date(...)`` rather than ``date_trunc`` so the same
    query works against both Postgres (production) and SQLite (tests).
    """
    since = datetime.now(UTC) - timedelta(days=days)

    def scoped(stmt, model):  # noqa: ANN001, ANN202 — SQLAlchemy Select generics
        return stmt if scope_org_id is None else stmt.where(model.org_id == scope_org_id)

    # Keys are cast to str immediately — func.date(...) returns a raw
    # `datetime.date` on Postgres, but `all_days`/the lookups below are
    # strings, so leaving these as date-object keys means every .get(day)
    # below silently misses and falls back to 0 (calls/whatsapp_messages
    # always reading 0 on the reports chart even with real activity).
    calls_by_day = {
        str(day_val): count_val
        for day_val, count_val in (
            await db.execute(
                scoped(
                    select(func.date(Conversation.started_at), func.count()).where(
                        Conversation.channel == "voice", Conversation.started_at >= since
                    ),
                    Conversation,
                ).group_by(func.date(Conversation.started_at))
            )
        ).all()
    }
    # One round trip per table instead of one per counter (conditional SUM in
    # place of a separate query for each breakdown) — DB is a remote Neon
    # instance (see .env), so every extra query here is real page-load
    # latency on the Reports page. NOTE: these 3 queries can't safely run
    # concurrently via asyncio.gather — they'd need to share this request's
    # single `db` session, which isn't safe for concurrent statements, and
    # opening separate AsyncSessionLocal() sessions here bypasses the test
    # suite's DB fixture override (broke test_reports_endpoints.py — reverted).
    def _count_if(condition):  # noqa: ANN001, ANN202 — SQLAlchemy boolean expr
        return func.sum(case((condition, 1), else_=0))

    message_rows = (
        await db.execute(
            scoped(
                select(
                    func.date(Message.created_at),
                    func.coalesce(_count_if(Message.channel == "whatsapp"), 0),
                    func.coalesce(func.sum(Message.tokens_in), 0),
                    func.coalesce(func.sum(Message.tokens_out), 0),
                    func.coalesce(func.sum(Message.audio_secs), 0.0),
                ).where(Message.created_at >= since),
                Message,
            ).group_by(func.date(Message.created_at))
        )
    ).all()
    whatsapp_by_day: dict[str, int] = {}
    usd_spend_by_day: dict[str, float] = {}
    for day_val, whatsapp_count, tokens_in_sum, tokens_out_sum, audio_secs_sum in message_rows:
        day = str(day_val)
        whatsapp_by_day[day] = whatsapp_count
        usd_spend_by_day[day] = (
            float(tokens_in_sum) * _INPUT_USD_PER_TOKEN
            + float(tokens_out_sum) * _OUTPUT_USD_PER_TOKEN
            + float(audio_secs_sum) * _REALTIME_AUDIO_USD_PER_SECOND
        )

    lead_rows = (
        await db.execute(
            scoped(
                select(
                    func.date(Lead.created_at),
                    Lead.channel,
                    func.count(),
                    func.coalesce(_count_if(Lead.status == "qualified"), 0),
                ).where(Lead.created_at >= since),
                Lead,
            ).group_by(func.date(Lead.created_at), Lead.channel)
        )
    ).all()
    leads_voice_by_day: dict[str, int] = {}
    leads_whatsapp_by_day: dict[str, int] = {}
    qualified_by_day: dict[str, int] = {}
    for day_val, channel_val, count_val, qualified_val in lead_rows:
        day = str(day_val)
        if channel_val in ("voice", "whatsapp"):
            target = leads_voice_by_day if channel_val == "voice" else leads_whatsapp_by_day
            target[day] = count_val
        qualified_by_day[day] = qualified_by_day.get(day, 0) + qualified_val

    all_days = sorted(
        {str(d) for d in calls_by_day}
        | {str(d) for d in whatsapp_by_day}
        | set(leads_voice_by_day)
        | set(leads_whatsapp_by_day)
        | set(qualified_by_day)
        | set(usd_spend_by_day)
    )
    return [
        ReportsTimeseriesPoint(
            date=day,
            calls=calls_by_day.get(day, 0),
            whatsapp_messages=whatsapp_by_day.get(day, 0),
            leads_voice=leads_voice_by_day.get(day, 0),
            leads_whatsapp=leads_whatsapp_by_day.get(day, 0),
            qualified_count=qualified_by_day.get(day, 0),
            usd_spend=round(usd_spend_by_day.get(day, 0.0), 6),
        )
        for day in all_days
    ]


@router.get(
    "/reports/campaigns",
    response_model=list[ReportsCampaignRow],
    dependencies=[Depends(require_feature("reports"))],
)
async def get_reports_campaigns(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> list[ReportsCampaignRow]:
    """Per-campaign conversion table for the reports page — reuses
    ``_campaign_counts`` (defined further down) so this stays consistent
    with the counts already shown on the campaigns list. Siloed the same
    way as ``list_campaigns``: a role=="member" caller only sees campaigns
    they created."""
    stmt = select(CallCampaign).order_by(CallCampaign.created_at.desc())
    if scope_org_id is not None:
        stmt = stmt.where(CallCampaign.org_id == scope_org_id)
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None:
        stmt = stmt.where(CallCampaign.created_by_account_user_id == member_scope)
    campaigns = (await db.execute(stmt)).scalars().all()
    counts_by_id = await _campaign_counts_bulk(db, [c.id for c in campaigns])

    rows: list[ReportsCampaignRow] = []
    for campaign in campaigns:
        counts = counts_by_id[campaign.id]
        qualification_rate = (
            counts.qualified / counts.completed if counts.completed else None
        )
        rows.append(
            ReportsCampaignRow(
                id=campaign.id,
                name=campaign.name,
                channel=campaign.channel,
                status=campaign.status,
                counts=counts,
                qualification_rate=qualification_rate,
            )
        )
    return rows


@router.get("/reports/export.xlsx", dependencies=[Depends(require_feature("reports"))])
async def export_reports_xlsx(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
    days: int = Query(30, ge=1, le=365),
) -> StreamingResponse:
    """The Reports page's "Download report" button — a workbook with the
    same two tables the page shows (daily trend, campaign conversion),
    scoped to the same `days` window, as a sales-ops-friendly alternative to
    reading the dashboard on screen. Reuses the JSON endpoints' own query
    logic directly rather than duplicating it."""
    timeseries = await get_reports_timeseries(db, scope_org_id, x_admin_token, days)
    campaign_rows = await get_reports_campaigns(db, scope_org_id, org, payload, x_admin_token)

    workbook = openpyxl.Workbook()
    trend_sheet = workbook.active
    trend_sheet.title = "Daily trend"
    trend_sheet.append(["Date", "Calls", "WhatsApp", "Interested"])
    for point in timeseries:
        trend_sheet.append(
            [point.date, point.calls, point.whatsapp_messages, point.qualified_count]
        )

    campaign_sheet = workbook.create_sheet("Campaign conversion")
    campaign_sheet.append(
        ["Name", "Channel", "Status", "Pending", "Calling", "Completed", "Failed", "Interested", "Interest rate"]
    )
    for row in campaign_rows:
        campaign_sheet.append(
            [
                row.name,
                row.channel,
                row.status,
                row.counts.pending,
                row.counts.calling,
                row.counts.completed,
                row.counts.failed,
                row.counts.qualified,
                row.qualification_rate if row.qualification_rate is not None else "",
            ]
        )

    buf = io.BytesIO()
    workbook.save(buf)
    buf.seek(0)

    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="report-{stamp}.xlsx"'},
    )


@router.get("/conversations")
async def list_conversations(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    account_user_id: RequestAccountUserDep,
    x_admin_token: str | None = Header(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
    phone: str | None = Query(
        None, description="Exact User.phone match — used to find a contact's conversation"
        " from a context (e.g. a campaign target row) that only has their phone number."
    ),
    search: str | None = Query(
        None, description="Substring match against the contact's name/phone or this"
        " conversation's tags — the dashboard's unified conversation search box."
    ),
    sort: str = Query("newest", pattern="^(newest|oldest|name_asc|name_desc|most_messages)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[dict]:
    # Correlated per-row COUNT instead of a table-wide GROUP BY join — the
    # previous version aggregated every row in `messages` across every org
    # before this query's org/channel filter and LIMIT/OFFSET ever applied,
    # so every page load paid for scanning the whole table regardless of
    # page size. This way Postgres filters + orders + limits Conversation
    # first (using the org_id/started_at indexes) and only counts messages
    # for the handful of rows actually returned.
    message_count = (
        select(func.count())
        .where(Message.conversation_id == Conversation.id)
        .correlate(Conversation)
        .scalar_subquery()
    )

    stmt = (
        select(Conversation, message_count, User.phone, User.name, AccountUser.full_name)
        .join(User, User.id == Conversation.user_id)
        .outerjoin(
            Lead,
            (Lead.user_id == Conversation.user_id) & (Lead.org_id == Conversation.org_id),
        )
        .outerjoin(AccountUser, AccountUser.id == Lead.claimed_by_account_user_id)
    )
    if scope_org_id is not None:
        stmt = stmt.where(Conversation.org_id == scope_org_id)
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None:
        stmt = stmt.where(Conversation.user_id.in_(owned_lead_user_ids(member_scope)))
    if channel:
        stmt = stmt.where(Conversation.channel == channel)
    if phone:
        # WhatsApp/voice adapters store User.phone without the leading "+"
        # while campaign targets/CRM keep it — match either form.
        phone_digits = re.sub(r"\D", "", phone)
        stmt = stmt.where(User.phone.in_([phone_digits, f"+{phone_digits}"]))
    if search:
        stmt = stmt.where(
            or_(
                User.name.ilike(f"%{search}%"),
                User.phone.ilike(f"%{search}%"),
                cast(Conversation.tags, String).ilike(f"%{search}%"),
            )
        )
    convo_order = {
        "newest": (Conversation.started_at.desc(),),
        "oldest": (Conversation.started_at.asc(),),
        "name_asc": (func.lower(func.coalesce(User.name, User.phone)).asc(), Conversation.started_at.desc()),
        "name_desc": (func.lower(func.coalesce(User.name, User.phone)).desc(), Conversation.started_at.desc()),
        "most_messages": (message_count.desc(), Conversation.started_at.desc()),
    }[sort]
    stmt = stmt.order_by(*convo_order, Conversation.id).limit(limit).offset(offset)

    rows = (await db.execute(stmt)).all()

    # A number that came in without a name shows the lead's name, else the name
    # of the caller's own saved CRM contact (contacts are private to their creator).
    lead_names: dict[UUID, str] = {}
    contact_names: dict[str, str] = {}
    unnamed = [conv for conv, _, _, uname, _ in rows if not uname]
    if unnamed:
        lead_names = {
            uid: lname
            for uid, lname in (
                await db.execute(
                    select(Lead.user_id, Lead.name).where(
                        Lead.user_id.in_({c.user_id for c in unnamed}), Lead.name.is_not(None)
                    )
                )
            ).all()
        }
        digits = {re.sub(r"\D", "", ph) for _, _, ph, uname, _ in rows if not uname}
        contact_names = {
            re.sub(r"\D", "", ph): nm
            for ph, nm in (
                await db.execute(
                    select(Contact.phone, Contact.name).where(
                        Contact.created_by_account_user_id == account_user_id,
                        Contact.name.is_not(None),
                        Contact.phone.in_([f for d in digits for f in (d, f"+{d}")]),
                    )
                )
            ).all()
        }
    return [
        {
            **ConversationOut.model_validate(conv).model_dump(mode="json"),
            "message_count": int(count),
            "user_phone": phone,
            "user_name": name
            or lead_names.get(conv.user_id)
            or contact_names.get(re.sub(r"\D", "", phone or "")),
            "staff_name": staff_name,
        }
        for conv, count, phone, name, staff_name in rows
    ]


@router.patch("/conversations/{conversation_id}", response_model=ConversationOut)
async def update_conversation(
    conversation_id: UUID,
    payload: ConversationUpdateIn,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    session_payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> ConversationOut:
    """Tag a conversation — the only editable field on one from the dashboard."""
    conversation = await _guard_conversation_access(
        db, await db.get(Conversation, conversation_id), scope_org_id, org, session_payload
    )
    for field, value in payload.model_dump(exclude_unset=True).items():
        setattr(conversation, field, value)
    await db.commit()
    await db.refresh(conversation)

    user = await db.get(User, conversation.user_id)
    return ConversationOut(
        **ConversationOut.model_validate(conversation).model_dump(exclude={"user_phone", "user_name"}),
        user_phone=user.phone if user else None,
        user_name=user.name if user else None,
    )


@router.get("/conversations/{conversation_id}/messages")
async def get_conversation_messages(
    conversation_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> list[MessageOut]:
    await _guard_conversation_access(
        db, await db.get(Conversation, conversation_id), scope_org_id, org, payload
    )
    stmt = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
    )
    messages = (await db.execute(stmt)).scalars().all()
    return [MessageOut.model_validate(m) for m in messages]


_SUMMARY_SYSTEM_PROMPT = (
    "Summarize this customer conversation in 2-3 sentences for a sales rep "
    "reviewing it later. Cover what the customer wanted, anything promised or "
    "decided, and any next step. Plain prose, no headers or bullet points."
)


@router.post("/conversations/{conversation_id}/summarize", response_model=ConversationOut)
async def summarize_conversation(
    conversation_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> ConversationOut:
    """Generate (or regenerate) an AI summary of a conversation's transcript,
    on demand — not automatic, since not every conversation needs one."""
    conversation = await _guard_conversation_access(
        db, await db.get(Conversation, conversation_id), scope_org_id, org, payload
    )

    stmt = (
        select(Message)
        .where(Message.conversation_id == conversation_id)
        .order_by(Message.created_at.asc())
    )
    messages = (await db.execute(stmt)).scalars().all()
    transcript = "\n".join(f"{m.role}: {m.content}" for m in messages if m.content)
    if not transcript:
        raise HTTPException(status_code=400, detail="Conversation has no messages to summarize")

    result = await chat_completion(
        messages=[
            {"role": "system", "content": _SUMMARY_SYSTEM_PROMPT},
            {"role": "user", "content": transcript},
        ],
    )
    conversation.summary = (result.content or "").strip() or None
    await db.commit()
    await db.refresh(conversation)

    user = await db.get(User, conversation.user_id)
    return ConversationOut(
        **ConversationOut.model_validate(conversation).model_dump(exclude={"user_phone", "user_name"}),
        user_phone=user.phone if user else None,
        user_name=user.name if user else None,
    )


_LEAD_QUALIFICATION_STATUS_PATTERN = f"^({'|'.join(LEAD_QUALIFICATION_STATUSES)})$"


def _lead_tag_clause(tag: str):
    """Match a tag inside `Lead.tags` (a JSON string array) by casting to
    text and checking for the quoted value — portable across SQLite (tests)
    and Postgres (prod) without needing JSONB containment operators.
    """
    return cast(Lead.tags, String).ilike(f'%"{tag}"%')


def _lead_search_clause(search: str):
    """Unified search box (UI) — matches leads whose name, phone, intent,
    status, qualification status, tags, or claiming staff member's name/email
    contain the search text.
    """
    like = f"%{search}%"
    return or_(
        Lead.name.ilike(like),
        Lead.phone.ilike(like),
        Lead.intent.ilike(like),
        Lead.status.ilike(like),
        Lead.qualification_status.ilike(like),
        cast(Lead.tags, String).ilike(like),
        Lead.claimed_by_account_user_id.in_(
            select(AccountUser.id).where(
                or_(AccountUser.full_name.ilike(like), AccountUser.email.ilike(like))
            )
        ),
    )


def _lead_status_clause(status: str):
    """`status=qualified` also matches leads qualified via the separate
    qualification_status review workflow (db/models/lead.py) — a lead a rep
    marked qualified there commonly still sits at pipeline status
    "new"/"contacted". The leads-list filter (leads-view.tsx) offers a
    single "Qualified" option covering both rather than two near-duplicate
    ones, so this is the one status value where the filter means "either
    field says qualified" instead of an exact pipeline-status match.
    """
    if status == "qualified":
        return or_(Lead.status == "qualified", Lead.qualification_status == "qualified")
    return Lead.status == status


def _member_lead_scope(
    scope_org_id: UUID | None, org: CurrentOrg, payload: dict[str, str] | None
) -> UUID | None:
    """Which account_user a role=="member" caller is restricted to.

    Despite the name this is generic ownership scoping — also used to limit a
    member to campaigns they created (CallCampaign.created_by_account_user_id),
    not just leads.

    Returns None for an admin, a platform superuser, or the shared
    X-Admin-Token (scope_org_id already None in that case) — those see every
    lead in scope. Returns the caller's own account_user id for a
    role=="member" caller, who should only see/act on leads assigned to them
    via `Lead.claimed_by_account_user_id` (see the field's docstring on the
    model — general assignment, not just the Human Support claim flow).

    Reads the id straight off the session payload rather than depending on
    `CurrentUserDep` — that dependency's X-Admin-Token branch requires a
    seeded `DEFAULT_OWNER_ID` AccountUser row to exist, which isn't
    guaranteed for every admin-token caller. Unnecessary here anyway: this
    branch never runs for an X-Admin-Token caller since `scope_org_id` is
    already None for them.
    """
    if scope_org_id is not None and org.role == "member" and payload is not None:
        return UUID(payload["account_user_id"])
    return None


async def _guard_conversation_access(
    db: AsyncSession,
    conversation: Conversation | None,
    scope_org_id: UUID | None,
    org: CurrentOrg,
    payload: dict[str, str] | None,
) -> Conversation:
    """404 unless this caller may see ``conversation``. A ``role=="member"``
    caller only sees a conversation whose customer (``Conversation.user_id``)
    is behind a Lead they've claimed — same ownership rule as leads. Always
    404 (never 403) so a member can't probe which conversation ids exist."""
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if scope_org_id is not None and conversation.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Conversation not found")
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None:
        owned = await db.execute(
            owned_lead_user_ids(member_scope).where(Lead.user_id == conversation.user_id).limit(1)
        )
        if owned.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    return conversation


async def _claim_customer_lead_for_member(
    db: AsyncSession,
    org_id: UUID,
    user: User,
    claimant_account_user_id: UUID,
    *,
    channel: str,
) -> None:
    """When someone places an outbound call/WhatsApp to ``user``, ensure they
    own a Lead for that customer — both so the conversation the channel
    pipeline creates afterwards shows up in a ``role=="member"`` caller's
    scoped Conversations list (see ``_guard_conversation_access`` /
    ``owned_lead_user_ids``), and so the Conversations table's Staff column
    attributes the touch to whoever actually made it, admin included.

    ``claimant_account_user_id`` should come from ``RequestAccountUserDep``,
    which already resolves to the caller's own id for a dashboard session (or
    ``DEFAULT_OWNER_ID`` for the shared ``X-Admin-Token`` with no session).
    Claims the customer's most recent lead if it's unclaimed; creates a
    minimal lead if they have none. A lead already claimed by someone else is
    left alone — that customer is another rep's.
    """
    lead = await get_or_create_lead_for_user(
        db, org_id, user.id, phone=user.phone, channel=channel, intent="outreach"
    )
    if lead.claimed_by_account_user_id is None:
        lead.claimed_by_account_user_id = claimant_account_user_id
        lead.claimed_at = func.now()


_CAMPAIGN_CHANNEL_FEATURE = {"voice": "campaigns_voice", "whatsapp": "campaigns_whatsapp"}


async def _require_campaign_channel_feature(db: DbDep, org_id: UUID, channel: str) -> None:
    """Gate a channel-locked campaign create/list call (the per-channel
    Voice/WhatsApp Campaigns pages always pass ``channel``) behind
    AVAILABLE_ORG_FEATURES' "campaigns_voice"/"campaigns_whatsapp" — mirrors
    routers/follow_ups.py's _require_channel_feature. A caller that omits
    ``channel`` (mixed-channel upload from the unified CRM leads page) isn't
    gated here since it may span both channels."""
    feature = _CAMPAIGN_CHANNEL_FEATURE[channel]
    if not await is_org_feature_enabled(db, org_id, feature):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "feature_disabled",
                "feature": feature,
                "message": "This feature is not enabled for your organization. Contact the platform admin.",
            },
        )


def _guard_campaign_access(
    campaign: CallCampaign | None,
    scope_org_id: UUID | None,
    org: CurrentOrg,
    payload: dict[str, str] | None,
) -> CallCampaign:
    """404 unless this caller may see/act on ``campaign``. A role=="member"
    caller is limited to campaigns they created
    (CallCampaign.created_by_account_user_id); everyone else sees the whole
    org. Always 404 (never 403) so a member can't even probe which campaign
    ids exist. Shared by every single-campaign endpoint."""
    if campaign is None:
        raise HTTPException(status_code=404, detail="Campaign not found")
    if scope_org_id is not None and campaign.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Campaign not found")
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None and campaign.created_by_account_user_id != member_scope:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return campaign


@router.get("/leads", dependencies=[Depends(require_feature("leads"))])
async def list_leads(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
    intent: str | None = Query(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
    # Not pattern-restricted to LEAD_STATUSES like qualification_status below
    # — orgs can filter by a custom status they've created (LeadStatusPreset),
    # which isn't known at compile time. An unrecognized value just matches
    # zero rows, same as any other filter with no matches.
    status: str | None = Query(None, max_length=20),
    qualification_status: str | None = Query(None, pattern=_LEAD_QUALIFICATION_STATUS_PATTERN),
    tag: str | None = Query(None, description="Filter by a single tag"),
    search: str | None = Query(
        None, description="Match against name, phone, intent, status, qualification status, or tags"
    ),
    sort: str = Query("recent", pattern="^(recent|oldest|name_asc|name_desc|created_new|created_old)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[LeadOut]:
    lead_order = {
        "recent": (Lead.last_activity_at.desc(),),
        "oldest": (Lead.last_activity_at.asc(),),
        "name_asc": (func.lower(func.coalesce(Lead.name, "")).asc(), Lead.last_activity_at.desc()),
        "name_desc": (func.lower(func.coalesce(Lead.name, "")).desc(), Lead.last_activity_at.desc()),
        "created_new": (Lead.created_at.desc(),),
        "created_old": (Lead.created_at.asc(),),
    }[sort]
    stmt = select(Lead).order_by(*lead_order, Lead.id).limit(limit).offset(offset)
    if scope_org_id is not None:
        stmt = stmt.where(Lead.org_id == scope_org_id)
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None:
        stmt = stmt.where(Lead.claimed_by_account_user_id == member_scope)
    if intent:
        stmt = stmt.where(Lead.intent.ilike(f"%{intent}%"))
    if channel:
        stmt = stmt.where(Lead.channel == channel)
    if status:
        stmt = stmt.where(_lead_status_clause(status))
    if qualification_status:
        stmt = stmt.where(Lead.qualification_status == qualification_status)
    if tag:
        stmt = stmt.where(_lead_tag_clause(tag))
    if search:
        stmt = stmt.where(_lead_search_clause(search))

    leads = (await db.execute(stmt)).scalars().all()
    claimant_names = await _claimant_names(db, leads)
    return [_lead_out_with_claimant(lead, claimant_names) for lead in leads]


# Phones are written WITHOUT a country code on purpose: the org's default country code
# (Org.default_country_code) is added on import — see core/phone.py::normalize_phone.
# Obvious placeholder numbers, so a sample file left unedited never messages a real person.
_SAMPLE_IMPORT_ROWS = [
    {"name": "Asha Verma", "phone": "9876543210", "call": "yes", "whatsapp": "no", "status": "new"},
    {"name": "Rohit Singh", "phone": "9876543211", "call": "no", "whatsapp": "yes", "status": "contacted"},
    {"name": "Priya Nair", "phone": "9876543212", "call": "yes", "whatsapp": "yes", "status": "qualified"},
]

SAMPLE_PHONE_NOTE = (
    "phone: type only the number, e.g. 9876543210 - the country code of your organization is added "
    "automatically. To contact someone in another country, start with + and their code, e.g. +14155550123. "
    "Do not add spaces or dashes. Delete these sample rows before uploading."
)


def add_sample_instructions_sheet(workbook: "openpyxl.Workbook") -> None:
    """Second sheet explaining the phone format. The importers only read the first
    (active) sheet, so this never becomes data."""
    sheet = workbook.create_sheet("Instructions")
    sheet.append(["How to fill this file"])
    sheet.append([SAMPLE_PHONE_NOTE])
    sheet.column_dimensions["A"].width = 110
    workbook.active = 0


def _sample_columns(channel: str | None, extra: list[str] | None = None) -> list[str]:
    """Header row for a sample import file. When `channel` is locked
    (voice-only or whatsapp-only), the per-row call/whatsapp columns are
    dropped since the backend ignores them for locked-channel uploads —
    including them would just be dead, confusing input. Only the unified
    (channel=None) upload actually reads those columns to route each row."""
    base = ["name", "phone"] if channel else ["name", "phone", "call", "whatsapp"]
    return base + (extra or [])


def _sample_row_values(row: dict[str, str], channel: str | None, extra: list[str] | None = None) -> list[str]:
    base = [row["name"], row["phone"]] if channel else [row["name"], row["phone"], row["call"], row["whatsapp"]]
    return base + [row[key] for key in (extra or [])]


def _csv_streaming_response(csv_text: str, filename: str) -> StreamingResponse:
    """Wrap CSV text as a downloadable response with a UTF-8 BOM prefix.

    Without the BOM, Excel on Windows guesses the file's encoding from the
    system codepage instead of UTF-8 — any non-ASCII character (accented
    names, curly quotes, ...) renders as mojibake even though the bytes
    themselves are valid UTF-8. The BOM makes Excel detect UTF-8 correctly;
    other tools (Python's csv module, Google Sheets, ...) already ignore or
    strip a leading BOM, so this doesn't break anything else that reads it.
    """
    return StreamingResponse(
        iter(["﻿" + csv_text]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/leads/sample.csv", dependencies=[Depends(require_feature("leads"))])
async def sample_leads_csv(x_admin_token: str | None = Header(None)) -> StreamingResponse:
    """Blank-data template for POST /leads/import — same columns that
    endpoint reads (name, phone, call, whatsapp, status), so a unified-page
    upload can mix call-only, WhatsApp-only, and both-channel rows in one
    file. `status` is required here (unlike POST /admin/campaigns' sample,
    which has no such column) since this endpoint creates a Lead per row
    immediately — see import_leads_file's required_columns.
    Registered ahead of GET /leads/{lead_id} so its literal path isn't
    swallowed by that route's UUID path param.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["name", "phone", "call", "whatsapp", "status"])
    for row in _SAMPLE_IMPORT_ROWS:
        writer.writerow([row["name"], row["phone"], row["call"], row["whatsapp"], row["status"]])
    buf.seek(0)

    return _csv_streaming_response(buf.getvalue(), "leads-sample.csv")


@router.get("/leads/sample.xlsx", dependencies=[Depends(require_feature("leads"))])
async def sample_leads_xlsx(x_admin_token: str | None = Header(None)) -> StreamingResponse:
    """Same template as GET /leads/sample.csv, as an .xlsx workbook."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Leads"
    sheet.append(["name", "phone", "call", "whatsapp", "status"])
    for row in _SAMPLE_IMPORT_ROWS:
        sheet.append([row["name"], row["phone"], row["call"], row["whatsapp"], row["status"]])
    for cell in sheet["B"][1:]:
        cell.number_format = "@"
    add_sample_instructions_sheet(workbook)

    buf = io.BytesIO()
    workbook.save(buf)
    buf.seek(0)

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="leads-sample.xlsx"'},
    )


@router.get(
    "/leads/{lead_id}",
    response_model=LeadDetailOut,
    dependencies=[Depends(require_feature("leads"))],
)
async def get_lead(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> LeadDetailOut:
    """Lead detail — the captured fields plus that lead's conversation
    history (dashboard/CRM view). Conversations are joined via the shared
    ``user_id`` since Lead has no direct FK to Conversation.
    """
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    if scope_org_id is not None and lead.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Lead not found")
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None and lead.claimed_by_account_user_id != member_scope:
        raise HTTPException(status_code=404, detail="Lead not found")

    # Correlated per-row COUNT — see list_conversations above for why this
    # replaced a table-wide GROUP BY join.
    message_count = (
        select(func.count())
        .where(Message.conversation_id == Conversation.id)
        .correlate(Conversation)
        .scalar_subquery()
    )
    conv_stmt = (
        select(Conversation, message_count, User.phone, User.name)
        .join(User, User.id == Conversation.user_id)
        .where(Conversation.user_id == lead.user_id)
        .order_by(Conversation.started_at.desc())
    )
    conv_rows = (await db.execute(conv_stmt)).all()
    conversations = [
        ConversationSummaryOut(
            **ConversationOut.model_validate(conv).model_dump(exclude={"user_phone", "user_name"}),
            message_count=int(count),
            user_phone=phone,
            user_name=name,
        )
        for conv, count, phone, name in conv_rows
    ]

    claimant_names = await _claimant_names(db, [lead])
    lead_out = _lead_out_with_claimant(lead, claimant_names)
    return LeadDetailOut(**lead_out.model_dump(), conversations=conversations)


@router.patch(
    "/leads/{lead_id}",
    response_model=LeadOut,
    dependencies=[Depends(require_feature("leads"))],
)
async def update_lead(
    lead_id: UUID,
    payload: LeadUpdateIn,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    session_payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> LeadOut:
    """Update a lead's status and/or follow-up. Partial: only fields the
    caller actually sent are touched, so posting `{"status": "contacted"}`
    leaves follow_up_at/note untouched, while `{"follow_up_at": null}`
    explicitly clears it.
    """
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    if scope_org_id is not None and lead.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Lead not found")
    member_scope = _member_lead_scope(scope_org_id, org, session_payload)
    if member_scope is not None and lead.claimed_by_account_user_id != member_scope:
        raise HTTPException(status_code=404, detail="Lead not found")

    # Assignment is automatic-only — a Lead's claimed_by_account_user_id is
    # set once, by core/tools.py::transfer_to_human's round-robin at
    # creation time (or by the Human Support self-claim endpoint below).
    # LeadUpdateIn has no such field, so there is no way to reassign a lead
    # through this endpoint.
    updates = payload.model_dump(exclude_unset=True)
    # "status" plus its two follow-up-2/3 siblings all draw from the same
    # vocabulary (LEAD_STATUSES ∪ this org's LeadStatusPreset rows).
    for status_field in ("status", "follow_up_2_status", "follow_up_3_status"):
        new_status = updates.get(status_field)
        if new_status is None or new_status in LEAD_STATUSES:
            continue
        preset = (
            await db.execute(
                select(LeadStatusPreset).where(
                    LeadStatusPreset.org_id == lead.org_id,
                    LeadStatusPreset.name == new_status,
                )
            )
        ).scalar_one_or_none()
        if preset is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown status '{new_status}' — create it first via "
                "POST /admin/lead-status-presets",
            )
    for field, value in updates.items():
        setattr(lead, field, value)

    # Stamp qualified_at the moment a lead first enters "qualified", so the
    # caller doesn't have to set it explicitly on every qualification update.
    if updates.get("qualification_status") == "qualified" and lead.qualified_at is None:
        lead.qualified_at = datetime.now(UTC)

    # A manual "Not Interested" (the dashboard's Stop control) must cancel
    # queued follow-ups the same way core/tools.py::mark_not_interested
    # already does for the AI-triggered path — otherwise a lead marked lost
    # here still gets chased by an already-materialized FollowUpTask.
    if updates.get("status") == "lost":
        await db.execute(
            update(FollowUpTask)
            .where(FollowUpTask.lead_id == lead.id, FollowUpTask.status == "pending")
            .values(status="cancelled")
        )

    await db.commit()
    await db.refresh(lead)
    return LeadOut.model_validate(lead)


@router.delete("/leads/{lead_id}", dependencies=[Depends(require_feature("leads"))])
async def delete_lead(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> dict:
    """Delete a lead. Its FollowUpTask rows cascade-delete (lead_id is NOT
    NULL, ondelete=CASCADE); any Appointment referencing it just loses the
    link (ondelete=SET NULL) — same trade-off as crm.py's delete_contact."""
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    if scope_org_id is not None and lead.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Lead not found")
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None and lead.claimed_by_account_user_id != member_scope:
        raise HTTPException(status_code=404, detail="Lead not found")
    await db.delete(lead)
    await db.commit()
    return {"ok": True}


@router.post(
    "/leads/{lead_id}/contact",
    response_model=LeadOut,
    dependencies=[Depends(require_feature("leads"))],
)
async def add_lead_to_contacts(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    account_user_id: RequestAccountUserDep,
    x_admin_token: str | None = Header(None),
) -> LeadOut:
    """Turn a lead with no linked Contact into one, in a single click (the
    Leads page's "Add to contacts" row action). Creates a Contact from the
    lead's name/phone and links it — or, if this caller already has a
    contact for that phone number, reuses it instead of erroring (Contact
    is siloed per creator, see db/models/contact.py's
    uq_contacts_org_phone_creator). A no-op if the lead already has one."""
    lead = (await db.execute(select(Lead).where(Lead.id == lead_id))).scalar_one_or_none()
    if lead is None:
        raise HTTPException(status_code=404, detail="Lead not found")
    if scope_org_id is not None and lead.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Lead not found")
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None and lead.claimed_by_account_user_id != member_scope:
        raise HTTPException(status_code=404, detail="Lead not found")

    if lead.contact_id is not None:
        return LeadOut.model_validate(lead)
    if not lead.phone:
        raise HTTPException(status_code=422, detail="Lead has no phone number to save as a contact")

    contact = Contact(
        org_id=lead.org_id,
        name=lead.name,
        phone=lead.phone,
        created_by_account_user_id=account_user_id,
    )
    db.add(contact)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        contact = (
            await db.execute(
                select(Contact).where(
                    Contact.org_id == lead.org_id,
                    Contact.phone == lead.phone,
                    Contact.created_by_account_user_id == account_user_id,
                )
            )
        ).scalar_one_or_none()
        if contact is None:
            raise
        lead = await db.get(Lead, lead_id)  # re-fetch — rollback expired the earlier instance

    lead.contact_id = contact.id
    await db.commit()
    await db.refresh(lead)
    return LeadOut.model_validate(lead)


def _leads_export_stmt(
    scope_org_id: UUID | None,
    member_scope: UUID | None,
    intent: str | None,
    channel: str | None,
    status: str | None,
    qualification_status: str | None,
    tag: str | None,
    search: str | None,
    limit: int,
    offset: int,
):
    stmt = select(Lead).order_by(Lead.last_activity_at.desc()).limit(limit).offset(offset)
    if scope_org_id is not None:
        stmt = stmt.where(Lead.org_id == scope_org_id)
    if member_scope is not None:
        stmt = stmt.where(Lead.claimed_by_account_user_id == member_scope)
    if intent:
        stmt = stmt.where(Lead.intent.ilike(f"%{intent}%"))
    if channel:
        stmt = stmt.where(Lead.channel == channel)
    if status:
        stmt = stmt.where(_lead_status_clause(status))
    if qualification_status:
        stmt = stmt.where(Lead.qualification_status == qualification_status)
    if tag:
        stmt = stmt.where(_lead_tag_clause(tag))
    if search:
        stmt = stmt.where(_lead_search_clause(search))
    return stmt


_LEADS_EXPORT_HEADER = [
    "id",
    "name",
    "phone",
    "intent",
    "tags",
    "channel",
    "status",
    "qualification_status",
    "qualification_score",
    "created_at",
    "staff",
]


def _lead_export_row(lead: Lead, claimant_names: dict[UUID, str]) -> list[str]:
    return [
        str(lead.id),
        lead.name or "",
        lead.phone or "",
        lead.intent or "",
        ",".join(lead.tags) if lead.tags else "",
        lead.channel or "",
        lead.status or "",
        lead.qualification_status or "",
        str(lead.qualification_score) if lead.qualification_score is not None else "",
        lead.created_at.isoformat() if lead.created_at else "",
        claimant_names.get(lead.claimed_by_account_user_id, "") if lead.claimed_by_account_user_id else "",
    ]


@router.get("/leads.csv", dependencies=[Depends(require_feature("leads"))])
async def export_leads_csv(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
    intent: str | None = Query(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
    # Not pattern-restricted to LEAD_STATUSES like qualification_status below
    # — orgs can filter by a custom status they've created (LeadStatusPreset),
    # which isn't known at compile time. An unrecognized value just matches
    # zero rows, same as any other filter with no matches.
    status: str | None = Query(None, max_length=20),
    qualification_status: str | None = Query(None, pattern=_LEAD_QUALIFICATION_STATUS_PATTERN),
    tag: str | None = Query(None, description="Filter by a single tag"),
    search: str | None = Query(
        None, description="Match against name, phone, intent, status, qualification status, or tags"
    ),
    limit: int = Query(1000, ge=1, le=10000),
    offset: int = Query(0, ge=0),
) -> StreamingResponse:
    """Same data as GET /admin/leads but rendered as CSV for download —
    including the same org and per-member scoping, so an export can't pull
    rows the list view wouldn't show."""
    stmt = _leads_export_stmt(
        scope_org_id,
        _member_lead_scope(scope_org_id, org, payload),
        intent,
        channel,
        status,
        qualification_status,
        tag,
        search,
        limit,
        offset,
    )
    leads = (await db.execute(stmt)).scalars().all()
    claimant_names = await _claimant_names(db, leads)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_LEADS_EXPORT_HEADER)
    for lead in leads:
        writer.writerow(_lead_export_row(lead, claimant_names))
    buf.seek(0)

    return _csv_streaming_response(buf.getvalue(), "leads.csv")


@router.get("/leads.xlsx", dependencies=[Depends(require_feature("leads"))])
async def export_leads_xlsx(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
    intent: str | None = Query(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
    # Not pattern-restricted to LEAD_STATUSES like qualification_status below
    # — orgs can filter by a custom status they've created (LeadStatusPreset),
    # which isn't known at compile time. An unrecognized value just matches
    # zero rows, same as any other filter with no matches.
    status: str | None = Query(None, max_length=20),
    qualification_status: str | None = Query(None, pattern=_LEAD_QUALIFICATION_STATUS_PATTERN),
    tag: str | None = Query(None, description="Filter by a single tag"),
    search: str | None = Query(
        None, description="Match against name, phone, intent, status, qualification status, or tags"
    ),
    limit: int = Query(1000, ge=1, le=10000),
    offset: int = Query(0, ge=0),
) -> StreamingResponse:
    """Same data/filters as GET /admin/leads.csv, as an .xlsx workbook —
    e.g. `?qualification_status=qualified` for the Reports page's "Export
    interested leads" button."""
    stmt = _leads_export_stmt(
        scope_org_id,
        _member_lead_scope(scope_org_id, org, payload),
        intent,
        channel,
        status,
        qualification_status,
        tag,
        search,
        limit,
        offset,
    )
    leads = (await db.execute(stmt)).scalars().all()
    claimant_names = await _claimant_names(db, leads)

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Leads"
    sheet.append(_LEADS_EXPORT_HEADER)
    for lead in leads:
        sheet.append(_lead_export_row(lead, claimant_names))
    for cell in sheet["C"][1:]:  # phone column — keep leading "+"/zeros as text
        cell.number_format = "@"

    buf = io.BytesIO()
    workbook.save(buf)
    buf.seek(0)

    filename = "interested-leads.xlsx" if qualification_status == "qualified" else "leads.xlsx"
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _normalize_import_row(raw_row: dict[str, object]) -> dict[str, str]:
    return {
        (k or "").strip().lower(): (str(v).strip() if v is not None else "")
        for k, v in raw_row.items()
    }


def _parse_bool_cell(value: str) -> bool:
    return value.strip().lower() in {"1", "y", "yes", "true"}


def _resolve_row_channels(row: dict[str, str]) -> list[str] | None:
    """Per-row channel resolution for unified (multi-channel) uploads.

    Priority: the new 'call'/'whatsapp' boolean-ish columns (a row may
    resolve to one, both, or neither); else the legacy single 'channel' text
    column (voice XOR whatsapp), kept for backward compatibility.

    Returns ``None`` when the row gives no usable signal at all — the caller
    must treat this as a visible per-row error, NOT default to voice (that
    silent default was the root cause of "WhatsApp list uploaded but nothing
    sent").
    """
    if "call" in row or "whatsapp" in row:
        channels = []
        if row.get("call") and _parse_bool_cell(row["call"]):
            channels.append("voice")
        if row.get("whatsapp") and _parse_bool_cell(row["whatsapp"]):
            channels.append("whatsapp")
        return channels or None
    if "channel" in row:
        value = row["channel"].strip().lower()
        return [value] if value in ("voice", "whatsapp") else None
    return None


def _parse_template_params_form(raw: str | None) -> list[str] | None:
    """Decode the JSON-encoded ``template_params`` Form field (a list of
    per-placeholder tokens/literals — see CallCampaign.template_params) sent
    by the Campaigns-page upload form. ``None``/blank means no template
    params configured, distinct from an (invalid) empty JSON array."""
    error_detail = "template_params must be a JSON array of strings"
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=error_detail) from exc
    if not isinstance(parsed, list) or not all(isinstance(v, str) for v in parsed):
        raise HTTPException(status_code=400, detail=error_detail)
    return parsed


def _parse_template_button_params_form(raw: str | None) -> list[dict] | None:
    """Decode the JSON-encoded ``template_button_params`` Form field (a list
    of ``{"index", "type", "value"}`` objects — see
    ``CallCampaign.template_button_params``), same convention as
    ``_parse_template_params_form`` above."""
    error_detail = "template_button_params must be a JSON array of {index, type, value} objects"
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(status_code=400, detail=error_detail) from exc
    if not isinstance(parsed, list):
        raise HTTPException(status_code=400, detail=error_detail)
    try:
        return [TemplateButtonSendParam.model_validate(item).model_dump() for item in parsed]
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=error_detail) from exc


def _decode_csv_bytes(raw: bytes) -> str:
    """Best-effort decode of an uploaded CSV's raw bytes.

    UTF-8 (with or without a BOM) is tried first since it's the correct,
    unambiguous case. Falls back to cp1252 — what Excel on Windows saves as
    by default, and the single most common reason a real user's CSV isn't
    valid UTF-8 (curly quotes, accented names, the Euro sign, ...) — before
    giving up with a clear error instead of the raw UnicodeDecodeError
    previously leaking out of this as an unhandled 500.
    """
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Could not read this CSV's text encoding. Please save/export it as "
                    "UTF-8 CSV and try again."
                ),
            ) from exc


def _missing_columns_detail(missing: set[str]) -> str:
    cols = sorted(missing)
    if len(cols) == 1:
        return f"File must include a '{cols[0]}' column"
    quoted = ", ".join(f"'{c}'" for c in cols)
    return f"File must include the following columns: {quoted}"


def _iter_csv_rows(
    raw: bytes, required_columns: frozenset[str] = frozenset({"phone"})
) -> Iterator[tuple[int, dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(_decode_csv_bytes(raw)))
    headers = {(f or "").strip().lower() for f in (reader.fieldnames or [])}
    missing = required_columns - headers
    if missing:
        raise HTTPException(status_code=400, detail=_missing_columns_detail(missing))
    for row_num, raw_row in enumerate(reader, start=2):  # header occupies row 1
        yield row_num, _normalize_import_row(raw_row)


def _iter_xlsx_rows(
    raw: bytes, required_columns: frozenset[str] = frozenset({"phone"})
) -> Iterator[tuple[int, dict[str, str]]]:
    try:
        workbook = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Could not read .xlsx file") from exc

    sheet_rows = workbook.active.iter_rows(values_only=True)
    header = next(sheet_rows, None) or ()
    headers = [(str(h).strip().lower() if h is not None else "") for h in header]
    missing = required_columns - set(headers)
    if missing:
        raise HTTPException(status_code=400, detail=_missing_columns_detail(missing))

    for row_num, values in enumerate(sheet_rows, start=2):  # header occupies row 1
        yield row_num, _normalize_import_row(dict(zip(headers, values, strict=False)))


def _default_campaign_name() -> str:
    return f"Bulk import {datetime.now(UTC):%Y-%m-%d %H:%M}"


# Default qualification bar for campaigns auto-created from a plain lead
# import, when the caller doesn't supply their own ``criteria``.
_DEFAULT_IMPORT_CRITERIA = (
    "Prospect confirms genuine interest in our product/service and provides "
    "valid contact details for follow-up."
)


@router.post(
    "/leads/import",
    response_model=CampaignCreateResult,
    dependencies=[Depends(require_feature("leads"))],
)
async def import_leads_file(
    db: DbDep,
    org: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
    file: UploadFile = File(...),
    x_admin_token: str | None = Header(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
    campaign_name: str | None = Form(None),
    criteria: str | None = Form(None),
    start_mode: str = Form("draft", pattern="^(draft|now|scheduled)$"),
    scheduled_start_at: datetime | None = Form(None),
    template_name: str | None = Form(None),
    template_language: str | None = Form(None),
    template_params: str | None = Form(None),
    custom_message: str | None = Form(None),
) -> CampaignCreateResult:
    """Bulk-import leads from an uploaded CSV or Excel (.xlsx) file.

    Imported contacts are staged as an auto-generated campaign
    (``CallCampaign`` + ``CampaignTarget`` rows), same as ``POST
    /admin/campaigns`` — the background dialer/dispatcher still reaches out
    to each one. Unlike that endpoint, though, this one ALSO writes a
    ``Lead`` row immediately for every contact (``auto_qualify=True``, see
    ``_create_campaign_from_rows``) rather than waiting for the AI's
    ``qualify_lead`` tool call, and it fills in a default campaign
    name/criteria when the caller doesn't supply one. For programmatic
    (non-file) bulk import, see ``POST /admin/leads/bulk``.

    ``channel`` is optional: per-channel pages (e.g. /calling/leads,
    /whatsapp/leads) pass it explicitly, forcing every row into that one
    channel. The unified CRM leads page omits it, since a single upload may
    mix call and WhatsApp rows — in that case each row's own ``call``/
    ``whatsapp`` columns (or legacy ``channel`` column) pick its
    destination(s) and the file is split into one campaign per channel found.

    The file must also include a ``status`` column (one of "new",
    "contacted", "qualified", "converted", "lost") — required, with no
    default, since it becomes each row's immediately-created Lead's status.
    A blank or invalid cell is a per-row import error, same as a bad phone
    number. This is the pipeline status only — it doesn't touch
    ``qualification_status`` (the separate rep-review workflow), which stays
    at its default and is edited per-lead afterward from the Leads page.

    ``start_mode`` controls whether the resulting campaign(s) begin outreach
    immediately ("now"), sit inert until manually started ("draft", the
    default — uploading a list never starts calling/messaging on its own),
    or begin at a future ``scheduled_start_at`` ("scheduled").
    """
    if channel is not None:
        await _require_campaign_channel_feature(db, org, channel)
    if start_mode == "scheduled" and (
        scheduled_start_at is None or scheduled_start_at <= datetime.now(UTC)
    ):
        raise HTTPException(status_code=400, detail="scheduled_start_at must be in the future")
    parsed_template_params = _parse_template_params_form(template_params)

    filename = (file.filename or "").lower()
    raw = await file.read()

    # A Lead is created immediately for every row here (auto_qualify=True
    # below) with that row's own status, so — unlike POST /admin/campaigns,
    # which never touches Lead.status — the file must supply one per row
    # rather than defaulting silently to "qualified".
    required_columns = frozenset({"phone", "status"})
    if filename.endswith(".csv"):
        rows = list(_iter_csv_rows(raw, required_columns))
    elif filename.endswith(".xlsx"):
        rows = list(_iter_xlsx_rows(raw, required_columns))
    else:
        raise HTTPException(status_code=400, detail="Only .csv or .xlsx files are supported")

    org_id = org
    name = campaign_name or _default_campaign_name()
    crit = criteria or _DEFAULT_IMPORT_CRITERIA
    resolved_status = {"draft": "draft", "now": "running", "scheduled": "scheduled"}[start_mode]

    return await _create_campaigns_from_rows(
        db,
        org_id=org_id,
        name=name,
        criteria=crit,
        forced_channel=channel,
        rows=rows,
        auto_qualify=True,
        status=resolved_status,
        scheduled_start_at=scheduled_start_at if start_mode == "scheduled" else None,
        template_name=template_name,
        template_language=template_language,
        template_params=parsed_template_params,
        custom_message=custom_message,
        created_by_account_user_id=account_user_id,
    )


@router.post(
    "/leads/bulk",
    response_model=CampaignCreateResult,
    dependencies=[Depends(require_feature("leads"))],
)
async def import_leads_bulk(
    payload: LeadBulkImportIn,
    db: DbDep,
    org: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
    x_admin_token: str | None = Header(None),
) -> CampaignCreateResult:
    """Bulk-import leads from a JSON array — the programmatic counterpart to
    the CSV/Excel upload above, for callers integrating directly against the
    API rather than uploading a file. Same auto-campaign behavior as
    ``POST /admin/leads/import``.

    ``channel``, when set, forces every row into that one channel (unchanged
    behavior for existing integrations). When omitted, rows may instead set
    their own ``call``/``whatsapp`` flags for per-row routing — but only if
    at least one row actually uses them; if none do, this still defaults to
    "voice" exactly as before, so existing callers see no behavior change.
    """
    if payload.start_mode == "scheduled" and (
        payload.scheduled_start_at is None or payload.scheduled_start_at <= datetime.now(UTC)
    ):
        raise HTTPException(status_code=400, detail="scheduled_start_at must be in the future")

    org_id = org
    any_row_channel_set = any(
        row.call is not None or row.whatsapp is not None for row in payload.leads
    )
    if payload.channel:
        forced_channel: str | None = payload.channel
    elif any_row_channel_set:
        forced_channel = None
    else:
        forced_channel = "voice"

    def _row_dict(row: LeadImportRow) -> dict[str, str]:
        d = {"phone": row.phone, "name": row.name or ""}
        if row.call is not None:
            d["call"] = "yes" if row.call else "no"
        if row.whatsapp is not None:
            d["whatsapp"] = "yes" if row.whatsapp else "no"
        return d

    rows = [(row_num, _row_dict(row)) for row_num, row in enumerate(payload.leads, start=1)]
    resolved_status = {"draft": "draft", "now": "running", "scheduled": "scheduled"}[
        payload.start_mode
    ]

    return await _create_campaigns_from_rows(
        db,
        org_id=org_id,
        name=payload.campaign_name or _default_campaign_name(),
        criteria=payload.criteria or _DEFAULT_IMPORT_CRITERIA,
        forced_channel=forced_channel,
        auto_qualify=True,
        rows=rows,
        status=resolved_status,
        scheduled_start_at=payload.scheduled_start_at if payload.start_mode == "scheduled" else None,
        template_name=payload.template_name,
        template_language=payload.template_language,
        template_params=payload.template_params,
        custom_message=payload.custom_message,
        created_by_account_user_id=account_user_id,
    )


# ---------------------------------------------------------------------------
# Campaigns — bulk-upload a lead list, auto-reach each one by voice or
# WhatsApp, and let the AI qualify them (core/tools.qualify_lead) against
# per-campaign criteria. Only qualified targets ever produce a Lead row.
# Every bulk-import entry point (this section's /campaigns, plus
# /leads/import and /leads/bulk above) funnels through
# _create_campaign_from_rows so none of them can bypass qualification.
# ---------------------------------------------------------------------------

# Plivo dials whatever's in `to` verbatim — a bare 10-digit number without a
# country code won't ring (mirrors the Dial page's zod regex, apps/web's
# calling/dial/page.tsx), so campaign uploads are validated the same way.
_E164_PATTERN = re.compile(r"^\+\d{8,15}$")


async def _campaign_counts(db: DbDep, campaign_id: UUID) -> CampaignCounts:
    counts = await _campaign_counts_bulk(db, [campaign_id])
    return counts.get(campaign_id, CampaignCounts(pending=0, calling=0, completed=0, failed=0, qualified=0))


async def _campaign_counts_bulk(
    db: DbDep, campaign_ids: Sequence[UUID]
) -> dict[UUID, CampaignCounts]:
    """Batched counts for multiple campaigns in 1 round trip total instead of
    one query per campaign (or even 2 for all of them) — used by list/report
    endpoints that render a row per campaign. Status tallies and the
    qualified count both come off the same ``campaign_targets`` rows, so a
    single grouped query with conditional SUMs gets both instead of two
    separate round trips to the same table (DB is a remote Neon instance —
    see ``get_stats`` above for the same pattern)."""
    if not campaign_ids:
        return {}

    def _count_if(condition):  # noqa: ANN001, ANN202 — SQLAlchemy boolean expr
        return func.coalesce(func.sum(case((condition, 1), else_=0)), 0)

    combined_stmt = (
        select(
            CampaignTarget.campaign_id,
            _count_if(CampaignTarget.status == "pending"),
            _count_if(CampaignTarget.status == "calling"),
            _count_if(CampaignTarget.status == "completed"),
            _count_if(CampaignTarget.status == "failed"),
            _count_if(CampaignTarget.qualified.is_(True)),
        )
        .where(CampaignTarget.campaign_id.in_(campaign_ids))
        .group_by(CampaignTarget.campaign_id)
    )
    counts_by_id = {
        cid: CampaignCounts(pending=0, calling=0, completed=0, failed=0, qualified=0)
        for cid in campaign_ids
    }
    for cid, pending, calling, completed, failed, qualified in (
        await db.execute(combined_stmt)
    ).all():
        counts_by_id[cid] = CampaignCounts(
            pending=pending,
            calling=calling,
            completed=completed,
            failed=failed,
            qualified=qualified,
        )
    return counts_by_id


def _campaign_out(
    campaign: CallCampaign, counts: CampaignCounts, created_by_name: str | None = None
) -> CampaignOut:
    return CampaignOut(
        id=campaign.id,
        org_id=campaign.org_id,
        name=campaign.name,
        criteria=campaign.criteria,
        channel=campaign.channel,
        status=campaign.status,
        scheduled_start_at=campaign.scheduled_start_at,
        template_name=campaign.template_name,
        template_language=campaign.template_language,
        template_params=campaign.template_params,
        template_header_params=campaign.template_header_params,
        custom_message=campaign.custom_message,
        script_id=campaign.script_id,
        phone_number_id=campaign.phone_number_id,
        whatsapp_script_id=campaign.whatsapp_script_id,
        whatsapp_number_id=campaign.whatsapp_number_id,
        max_attempts=campaign.max_attempts,
        created_by_account_user_id=campaign.created_by_account_user_id,
        created_by_name=created_by_name,
        created_at=campaign.created_at,
        counts=counts,
    )


async def _org_country_code(db: AsyncSession, org_id: UUID) -> str | None:
    """The org's default dialing prefix (Org.default_country_code), for
    core/phone.py::normalize_phone."""
    org_row = await db.get(Org, org_id)
    return org_row.default_country_code if org_row else None


async def _create_campaign_from_rows(
    db: DbDep,
    *,
    org_id: UUID,
    name: str,
    criteria: str,
    rows: Iterable[tuple[int, dict[str, str], str]],
    auto_qualify: bool = False,
    status: str = "draft",
    scheduled_start_at: datetime | None = None,
    template_name: str | None = None,
    template_language: str | None = None,
    template_params: list[str] | None = None,
    template_header_params: list[str] | None = None,
    template_button_params: list[dict] | None = None,
    custom_message: str | None = None,
    script_id: UUID | None = None,
    phone_number_id: UUID | None = None,
    whatsapp_script_id: UUID | None = None,
    whatsapp_number_id: UUID | None = None,
    max_attempts: int = 3,
    created_by_account_user_id: UUID | None = None,
) -> CampaignCreateResult:
    """Shared core for every campaign-creation entry point (CSV/xlsx upload,
    JSON bulk import). Creates exactly ONE ``CallCampaign`` regardless of how
    many distinct channels appear across ``rows`` — a row already resolved to
    both call and whatsapp appears twice in ``rows`` (once per channel) and
    produces two ``CampaignTarget`` rows under this single campaign, one per
    channel. ``CallCampaign.channel`` is set once at the end from the
    distinct channels actually inserted ("voice", "whatsapp", or "mixed") —
    it's a display summary only; routing is per-target (CampaignTarget.channel).

    By default (``auto_qualify=False``, the Campaigns page's ``POST
    /admin/campaigns``) contacts are staged as ``CampaignTarget`` rows only —
    the background dialer/dispatcher calls or messages each one and the AI's
    ``qualify_lead`` tool call is what promotes a target into the CRM leads
    table, and only when interested. Campaign behavior itself is unchanged
    either way.

    ``auto_qualify=True`` (the leads-page entry points, ``POST
    /admin/leads/import`` and ``POST /admin/leads/bulk``) additionally
    creates a ``Lead`` row immediately for every successfully staged
    contact — an org uploading a list of contacts they already trust
    shouldn't have to wait for the AI to call each one before seeing them on
    the Leads page. The org can change that status afterward like any other
    lead. A row resolved to both channels still produces one Lead per
    channel, matching its two outreach attempts.

    That Lead's status comes from the row's own ``status`` column when one
    was supplied (required for the CSV/xlsx upload — see
    ``import_leads_file``'s ``required_columns``; an invalid value is a
    per-row error, same as a bad phone number). ``POST /admin/leads/bulk``'s
    JSON rows have no such column and keep the old default of "qualified".
    """
    campaign = CallCampaign(
        org_id=org_id,
        name=name,
        criteria=criteria,
        channel="voice",  # placeholder — corrected below once targets are known
        status=status,
        scheduled_start_at=scheduled_start_at,
        template_name=template_name,
        template_language=template_language,
        template_params=template_params,
        template_header_params=template_header_params,
        template_button_params=template_button_params,
        custom_message=custom_message,
        script_id=script_id,
        phone_number_id=phone_number_id,
        whatsapp_script_id=whatsapp_script_id,
        whatsapp_number_id=whatsapp_number_id,
        max_attempts=max_attempts,
        created_by_account_user_id=created_by_account_user_id,
        created_at=datetime.now(UTC),
    )
    db.add(campaign)
    await db.flush()

    imported = 0
    errors: list[dict[str, str | int]] = []
    seen_channels: set[str] = set()
    # De-dupe within a single upload: the same number appearing twice in the
    # file would otherwise become two CampaignTargets, each with its own
    # `max_attempts` call budget — so one person could be dialed 2x (or more)
    # the chosen number of times. Keyed by (phone, channel) so a contact can
    # still be both a voice and a WhatsApp target.
    seen_targets: set[tuple[str, str]] = set()
    country_code = await _org_country_code(db, org_id)
    for row_num, row, channel in rows:
        phone = row.get("phone", "")
        if not phone:
            errors.append({"row": row_num, "reason": "missing phone"})
            continue
        # A number without an international prefix gets the org's default
        # country code (set at org creation) instead of being rejected.
        normalized = normalize_phone(phone, country_code)
        if not _E164_PATTERN.match(normalized):
            errors.append(
                {
                    "row": row_num,
                    "reason": (
                        f"phone '{phone}' is not a valid phone number "
                        f"(numbers without a country code get {country_code or '+91'} added)"
                    ),
                }
            )
            continue
        target_key = (normalized, channel)
        if target_key in seen_targets:
            errors.append(
                {
                    "row": row_num,
                    "reason": f"duplicate — {normalized} is already in this upload for {channel}",
                }
            )
            continue
        seen_targets.add(target_key)
        row_name = row.get("name") or None
        # "status" is only present at all for file-based rows (import_leads_file
        # requires the column via _iter_csv_rows/_iter_xlsx_rows's
        # required_columns); JSON bulk-import rows (_row_dict) never set the
        # key, so they keep the old default of "qualified" untouched. This is
        # the pipeline status only — qualification_status (the separate
        # rep-review workflow) isn't settable from the import file; it stays
        # at its default ("unqualified") and is edited per-lead afterward.
        row_status = "qualified"
        if auto_qualify and "status" in row:
            candidate = row.get("status", "").strip().lower()
            if candidate not in LEAD_STATUSES:
                errors.append(
                    {
                        "row": row_num,
                        "reason": f"status must be one of: {', '.join(LEAD_STATUSES)}",
                    }
                )
                continue
            row_status = candidate
        # Optional "tags" column — comma-separated, same free-form convention
        # as Lead.tags. Carried onto the Lead a qualified target becomes,
        # either here (auto_qualify) or later via core/tools.py::qualify_lead.
        row_tags = [t.strip() for t in row.get("tags", "").split(",") if t.strip()] or None
        db.add(
            CampaignTarget(
                campaign_id=campaign.id,
                org_id=org_id,
                name=row_name,
                phone=normalized,
                channel=channel,
                tags=row_tags,
            )
        )
        if auto_qualify:
            user = await _get_or_create_user_by_phone(db, org_id, normalized, row_name)
            lead = await get_or_create_lead_for_user(
                db,
                org_id,
                user.id,
                name=row_name,
                phone=normalized,
                channel=channel,
                intent="imported",
            )
            # An import explicitly sets status/tags regardless of what a
            # prior lead for this user already had, same override pattern as
            # core/tools.py's handlers (e.g. qualify_lead).
            lead.status = row_status
            lead.tags = row_tags
        seen_channels.add(channel)
        imported += 1

    campaign.channel = seen_channels.pop() if len(seen_channels) == 1 else (
        "mixed" if len(seen_channels) > 1 else "voice"
    )

    await db.commit()

    logger.info(
        "admin_campaign_created",
        campaign_id=str(campaign.id),
        channel=campaign.channel,
        imported=imported,
        skipped=len(errors),
    )

    counts = await _campaign_counts(db, campaign.id)
    campaign_out = _campaign_out(campaign, counts)
    return CampaignCreateResult(
        campaign=campaign_out,
        campaigns=[campaign_out],
        imported=imported,
        skipped=len(errors),
        errors=errors,
    )


async def _create_campaigns_from_rows(
    db: DbDep,
    *,
    org_id: UUID,
    name: str,
    criteria: str,
    forced_channel: str | None,
    rows: list[tuple[int, dict[str, str]]],
    auto_qualify: bool = False,
    status: str = "draft",
    scheduled_start_at: datetime | None = None,
    template_name: str | None = None,
    template_language: str | None = None,
    template_params: list[str] | None = None,
    template_header_params: list[str] | None = None,
    template_button_params: list[dict] | None = None,
    custom_message: str | None = None,
    script_id: UUID | None = None,
    phone_number_id: UUID | None = None,
    whatsapp_script_id: UUID | None = None,
    whatsapp_number_id: UUID | None = None,
    max_attempts: int = 3,
    created_by_account_user_id: UUID | None = None,
) -> CampaignCreateResult:
    """Multi-channel orchestrator on top of ``_create_campaign_from_rows``.
    Always creates exactly ONE campaign, regardless of how many distinct
    channels the upload's rows resolve to.

    When ``forced_channel`` is given (an explicit per-channel page, or a
    caller that already knows its channel), every row goes to that one
    channel unchanged — row-level call/whatsapp/channel columns are ignored.

    When ``forced_channel`` is ``None``, each row is resolved independently
    via ``_resolve_row_channels`` and may resolve to BOTH voice and
    whatsapp — that row is expanded into two ``(row_num, row, channel)``
    entries, producing two ``CampaignTarget`` rows under the same campaign.
    Rows that resolve to neither channel are recorded as a visible per-row
    error instead of silently defaulting to voice.
    """
    expanded: list[tuple[int, dict[str, str], str]] = []
    row_errors: list[dict[str, str | int]] = []
    for row_num, row in rows:
        if forced_channel:
            expanded.append((row_num, row, forced_channel))
            continue
        channels = _resolve_row_channels(row)
        if not channels:
            row_errors.append(
                {
                    "row": row_num,
                    "reason": (
                        "row must mark 'call' and/or 'whatsapp' as yes, or set a "
                        "'channel' column to 'voice'/'whatsapp' — this row was not "
                        "sent on any channel"
                    ),
                }
            )
            continue
        for ch in channels:
            expanded.append((row_num, row, ch))

    if not expanded:
        raise HTTPException(
            status_code=400,
            detail=(
                "No row could be routed to a channel — add 'call'/'whatsapp' "
                "columns (yes/no) or a 'channel' column (voice/whatsapp)."
            ),
        )

    result = await _create_campaign_from_rows(
        db,
        org_id=org_id,
        name=name,
        criteria=criteria,
        rows=expanded,
        auto_qualify=auto_qualify,
        status=status,
        scheduled_start_at=scheduled_start_at,
        template_name=template_name,
        template_language=template_language,
        template_params=template_params,
        template_header_params=template_header_params,
        template_button_params=template_button_params,
        custom_message=custom_message,
        script_id=script_id,
        phone_number_id=phone_number_id,
        whatsapp_script_id=whatsapp_script_id,
        whatsapp_number_id=whatsapp_number_id,
        max_attempts=max_attempts,
        created_by_account_user_id=created_by_account_user_id,
    )
    result.errors = row_errors + result.errors
    result.skipped += len(row_errors)
    return result


@router.post("/campaigns", response_model=CampaignCreateResult)
async def create_campaign(
    db: DbDep,
    org: RequestOrgDep,
    account_user_id: RequestAccountUserDep,
    name: str = Form(...),
    criteria: str = Form(...),
    file: UploadFile = File(...),
    channel: str | None = Form(None, pattern="^(voice|whatsapp)$"),
    start_mode: str = Form("draft", pattern="^(draft|now|scheduled)$"),
    scheduled_start_at: datetime | None = Form(None),
    template_name: str | None = Form(None),
    template_language: str | None = Form(None),
    template_params: str | None = Form(None),
    template_header_params: str | None = Form(None),
    template_button_params: str | None = Form(None),
    custom_message: str | None = Form(None),
    script_id: UUID | None = Form(None),
    phone_number_id: UUID | None = Form(None),
    whatsapp_script_id: UUID | None = Form(None),
    whatsapp_number_id: UUID | None = Form(None),
    max_attempts: int = Form(3),
    x_admin_token: str | None = Header(None),
) -> CampaignCreateResult:
    """Create a campaign from an uploaded CSV/Excel contact list.

    ``channel``, when given, forces every row into that one worker: the
    voice dialer (apps/api/workers/campaign_dialer.py) or the WhatsApp
    dispatcher (apps/api/workers/whatsapp_dispatcher.py). When omitted (the
    web app's Campaigns page never sends it), each row's own ``call``/
    ``whatsapp`` columns decide its channel(s) instead — see
    ``_create_campaigns_from_rows``.

    ``start_mode`` controls whether the resulting campaign(s) begin outreach
    immediately, sit as a draft until manually started (the default), or
    begin at a future ``scheduled_start_at``.

    ``script_id``/``phone_number_id`` are voice-only, optional overrides —
    left unset, calls use the org's default script and auto-rotate across
    its numbers, same as before either field existed.
    ``whatsapp_script_id``/``whatsapp_number_id`` are their WhatsApp-only
    siblings — left unset, WhatsApp sends use the org's default WhatsApp
    script and its default WhatsApp number.

    ``max_attempts`` (voice-only, any integer >= 1, default 3) is the absolute
    cap on how many calls the dialer will ever place to one target — enforced
    in the claim query, not just the retry branches (see
    workers/campaign_dialer.py). A target that never connects is re-tried up
    to this many times; a target that connects is marked done after that one
    call.
    """
    if channel is not None:
        await _require_campaign_channel_feature(db, org, channel)
    # Plan limit: a channel-locked upload creates that channel's campaign; an
    # unlocked one may create either, so both must have room.
    for limited in (channel,) if channel else ("voice", "whatsapp"):
        await enforce_plan_limit(db, org, f"{limited}_campaigns")
    if start_mode == "scheduled" and (
        scheduled_start_at is None or scheduled_start_at <= datetime.now(UTC)
    ):
        raise HTTPException(status_code=400, detail="scheduled_start_at must be in the future")
    if max_attempts < 1:
        raise HTTPException(status_code=400, detail="max_attempts must be at least 1")
    parsed_template_params = _parse_template_params_form(template_params)
    parsed_header_params = _parse_template_params_form(template_header_params)
    parsed_button_params = _parse_template_button_params_form(template_button_params)

    filename = (file.filename or "").lower()
    raw = await file.read()
    if filename.endswith(".csv"):
        rows = list(_iter_csv_rows(raw))
    elif filename.endswith(".xlsx"):
        rows = list(_iter_xlsx_rows(raw))
    else:
        raise HTTPException(status_code=400, detail="Only .csv or .xlsx files are supported")

    org_id = org

    if script_id is not None:
        script = await db.get(Script, script_id)
        if script is None or script.org_id != org_id:
            raise HTTPException(status_code=400, detail="script_id does not belong to this org")
    if phone_number_id is not None:
        number = await db.get(OrgPhoneNumber, phone_number_id)
        if number is None or number.org_id != org_id:
            raise HTTPException(status_code=400, detail="phone_number_id does not belong to this org")
    if whatsapp_script_id is not None:
        wa_script = await db.get(Script, whatsapp_script_id)
        if wa_script is None or wa_script.org_id != org_id or wa_script.channel != "whatsapp":
            raise HTTPException(
                status_code=400, detail="whatsapp_script_id does not belong to this org"
            )
    if whatsapp_number_id is not None:
        wa_number = await db.get(OrgPhoneNumber, whatsapp_number_id)
        if wa_number is None or wa_number.org_id != org_id or wa_number.provider != "whatsapp":
            raise HTTPException(
                status_code=400, detail="whatsapp_number_id does not belong to this org"
            )
        await ensure_template_matches_number(db, org_id, wa_number, template_name)

    # A media (IMAGE/VIDEO/DOCUMENT) header is itself the header parameter —
    # resolve a saved-file name to its public URL once, here, rather than on
    # every dispatcher tick. Same convention as the single-send outbound
    # WhatsApp route (POST /admin/outbound/whatsapp) — a non-"http" value
    # names a file already saved under WhatsApp Files.
    if template_name and parsed_header_params and parsed_header_params[0]:
        template_row = (
            await db.execute(
                select(WhatsAppTemplate).where(
                    WhatsAppTemplate.org_id == org_id, WhatsAppTemplate.name == template_name
                )
            )
        ).scalars().first()
        header_type = (template_row.header_type if template_row else None) or ""
        if header_type.upper() in {"IMAGE", "VIDEO", "DOCUMENT"} and not parsed_header_params[
            0
        ].lower().startswith("http"):
            asset = await resolve_asset(db, org_id, parsed_header_params[0])
            if isinstance(asset, WhatsAppAsset):
                parsed_header_params = [asset_public_url(asset)]

    resolved_status = {"draft": "draft", "now": "running", "scheduled": "scheduled"}[start_mode]
    return await _create_campaigns_from_rows(
        db,
        org_id=org_id,
        name=name,
        criteria=criteria,
        forced_channel=channel,
        rows=rows,
        status=resolved_status,
        scheduled_start_at=scheduled_start_at if start_mode == "scheduled" else None,
        template_name=template_name,
        template_language=template_language,
        template_params=parsed_template_params,
        template_header_params=parsed_header_params,
        template_button_params=parsed_button_params,
        custom_message=custom_message,
        script_id=script_id,
        phone_number_id=phone_number_id,
        whatsapp_script_id=whatsapp_script_id,
        whatsapp_number_id=whatsapp_number_id,
        max_attempts=max_attempts,
        created_by_account_user_id=account_user_id,
    )


@router.get("/campaigns", response_model=list[CampaignOut])
async def list_campaigns(
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
) -> list[CampaignOut]:
    """List campaigns with their target-status counts in a single round
    trip — the counts come along as correlated subqueries on the same
    SELECT instead of a separate query afterward (DB is a remote Neon
    instance; see ``get_stats`` above for the same pattern applied to the
    dashboard stats tile).

    Siloed for a role=="member" caller: they only see campaigns they
    created (CallCampaign.created_by_account_user_id). Admins, platform
    superusers, and the shared X-Admin-Token see every campaign in scope —
    same rule as leads (see ``_member_lead_scope``)."""

    def _target_count(condition):  # noqa: ANN001, ANN202 — SQLAlchemy boolean expr
        return (
            select(func.coalesce(func.sum(case((condition, 1), else_=0)), 0))
            .where(CampaignTarget.campaign_id == CallCampaign.id)
            .correlate(CallCampaign)
            .scalar_subquery()
        )

    if channel is not None and scope_org_id is not None:
        await _require_campaign_channel_feature(db, scope_org_id, channel)

    stmt = (
        select(
            CallCampaign,
            _target_count(CampaignTarget.status == "pending"),
            _target_count(CampaignTarget.status == "calling"),
            _target_count(CampaignTarget.status == "completed"),
            _target_count(CampaignTarget.status == "failed"),
            _target_count(CampaignTarget.qualified.is_(True)),
        )
        .order_by(CallCampaign.created_at.desc())
    )
    if scope_org_id is not None:
        stmt = stmt.where(CallCampaign.org_id == scope_org_id)
    member_scope = _member_lead_scope(scope_org_id, org, payload)
    if member_scope is not None:
        stmt = stmt.where(CallCampaign.created_by_account_user_id == member_scope)
    if channel:
        # CallCampaign.channel is a display-only summary ("voice"/"whatsapp"/
        # "mixed") — filtering on it directly would wrongly exclude "mixed"
        # campaigns that do contain a target of the requested channel.
        stmt = stmt.where(
            select(CampaignTarget.id)
            .where(CampaignTarget.campaign_id == CallCampaign.id, CampaignTarget.channel == channel)
            .exists()
        )

    rows = (await db.execute(stmt)).all()

    # One extra round trip for the "Created by" column (admins only — a
    # member's list is all their own campaigns). Mirrors how the counts above
    # are batched rather than looked up per row.
    creator_ids = {c.created_by_account_user_id for c, *_ in rows if c.created_by_account_user_id}
    names_by_id: dict[UUID, str | None] = {}
    if creator_ids:
        names_by_id = {
            uid: (full_name or email)
            for uid, full_name, email in (
                await db.execute(
                    select(AccountUser.id, AccountUser.full_name, AccountUser.email).where(
                        AccountUser.id.in_(creator_ids)
                    )
                )
            ).all()
        }

    return [
        _campaign_out(
            campaign,
            CampaignCounts(pending=pending, calling=calling, completed=completed, failed=failed, qualified=qualified),
            names_by_id.get(campaign.created_by_account_user_id),
        )
        for campaign, pending, calling, completed, failed, qualified in rows
    ]


_SAMPLE_CAMPAIGN_ROWS = _SAMPLE_IMPORT_ROWS


@router.get("/campaigns/sample.csv")
async def sample_campaign_csv(
    x_admin_token: str | None = Header(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
) -> StreamingResponse:
    """Blank-data template for POST /campaigns' contact-list upload. When
    `channel` is passed (the Voice/WhatsApp Campaigns pages always pass it —
    there's no unified campaign-creation page today), every uploaded row
    goes out on that one locked channel regardless of any call/whatsapp
    columns, so they're omitted here. Without `channel`, each row would pick
    its own channel(s) via those columns, letting one list mix call-only,
    WhatsApp-only, and both-channel contacts. Registered ahead of GET
    /campaigns/{campaign_id} so its literal path isn't swallowed by that
    route's UUID path param.
    """
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_sample_columns(channel))
    for row in _SAMPLE_CAMPAIGN_ROWS:
        writer.writerow(_sample_row_values(row, channel))
    buf.seek(0)

    return _csv_streaming_response(buf.getvalue(), "campaign-contacts-sample.csv")


@router.get("/campaigns/sample.xlsx")
async def sample_campaign_xlsx(
    x_admin_token: str | None = Header(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
) -> StreamingResponse:
    """Same template as GET /campaigns/sample.csv, as an .xlsx workbook."""
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Contacts"
    sheet.append(_sample_columns(channel))
    for row in _SAMPLE_CAMPAIGN_ROWS:
        sheet.append(_sample_row_values(row, channel))
    for cell in sheet["B"][1:]:
        cell.number_format = "@"
    add_sample_instructions_sheet(workbook)

    buf = io.BytesIO()
    workbook.save(buf)
    buf.seek(0)

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="campaign-contacts-sample.xlsx"'},
    )


@router.get("/campaigns/{campaign_id}", response_model=CampaignDetailOut)
async def get_campaign(
    campaign_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> CampaignDetailOut:
    campaign = _guard_campaign_access(
        await db.get(CallCampaign, campaign_id), scope_org_id, org, payload
    )

    stmt = (
        select(CampaignTarget)
        .where(CampaignTarget.campaign_id == campaign_id)
        .order_by(CampaignTarget.created_at)
    )
    targets = (await db.execute(stmt)).scalars().all()
    counts = await _campaign_counts(db, campaign_id)

    base = _campaign_out(campaign, counts)
    return CampaignDetailOut(
        **base.model_dump(),
        targets=[CampaignTargetOut.model_validate(t) for t in targets],
    )


@router.patch("/campaigns/{campaign_id}", response_model=CampaignOut)
async def update_campaign(
    campaign_id: UUID,
    body: CampaignUpdateIn,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> CampaignOut:
    """Change a campaign's voice/WhatsApp overrides after creation.

    ``script_id``/``phone_number_id``/``whatsapp_script_id``/
    ``whatsapp_number_id``/``max_attempts`` are otherwise fixed forever once
    a campaign is created — editing (or replacing) a script in the library
    does NOT retroactively reach a campaign that already pinned a specific
    ``script_id``/``whatsapp_script_id`` at creation time (see
    channels/voice/realtime_bridge.py's ``_system_instructions`` for voice,
    core/agent.py's ``_system_prompt_for`` for WhatsApp — both resolve the
    campaign's own pinned script ahead of the org default). This is how you
    point an already-running/paused campaign at a different or newly edited
    script without recreating it. Pass a field as ``null`` to clear it back
    to the org-default fallback.
    """
    campaign = _guard_campaign_access(
        await db.get(CallCampaign, campaign_id), scope_org_id, org, payload
    )

    fields = body.model_dump(exclude_unset=True)
    if "script_id" in fields:
        if fields["script_id"] is not None:
            script = await db.get(Script, fields["script_id"])
            if script is None or script.org_id != campaign.org_id:
                raise HTTPException(status_code=400, detail="script_id does not belong to this org")
        campaign.script_id = fields["script_id"]
    if "phone_number_id" in fields:
        if fields["phone_number_id"] is not None:
            number = await db.get(OrgPhoneNumber, fields["phone_number_id"])
            if number is None or number.org_id != campaign.org_id:
                raise HTTPException(status_code=400, detail="phone_number_id does not belong to this org")
        campaign.phone_number_id = fields["phone_number_id"]
    if "whatsapp_script_id" in fields:
        if fields["whatsapp_script_id"] is not None:
            wa_script = await db.get(Script, fields["whatsapp_script_id"])
            if wa_script is None or wa_script.org_id != campaign.org_id or wa_script.channel != "whatsapp":
                raise HTTPException(
                    status_code=400, detail="whatsapp_script_id does not belong to this org"
                )
        campaign.whatsapp_script_id = fields["whatsapp_script_id"]
    if "whatsapp_number_id" in fields:
        if fields["whatsapp_number_id"] is not None:
            wa_number = await db.get(OrgPhoneNumber, fields["whatsapp_number_id"])
            if wa_number is None or wa_number.org_id != campaign.org_id or wa_number.provider != "whatsapp":
                raise HTTPException(
                    status_code=400, detail="whatsapp_number_id does not belong to this org"
                )
            await ensure_template_matches_number(
                db, campaign.org_id, wa_number, fields.get("template_name", campaign.template_name)
            )
        campaign.whatsapp_number_id = fields["whatsapp_number_id"]
    if "max_attempts" in fields:
        if fields["max_attempts"] is None or fields["max_attempts"] < 1:
            raise HTTPException(status_code=400, detail="max_attempts must be at least 1")
        campaign.max_attempts = fields["max_attempts"]

    await db.commit()
    await db.refresh(campaign)
    counts = await _campaign_counts(db, campaign.id)
    return _campaign_out(campaign, counts)


@router.post("/campaigns/{campaign_id}/pause", response_model=CampaignStatusUpdateOut)
async def pause_campaign(
    campaign_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> CampaignStatusUpdateOut:
    campaign = _guard_campaign_access(
        await db.get(CallCampaign, campaign_id), scope_org_id, org, payload
    )
    campaign.status = "paused"
    await db.commit()
    return CampaignStatusUpdateOut(id=campaign.id, status=campaign.status)


@router.post("/campaigns/{campaign_id}/resume", response_model=CampaignStatusUpdateOut)
async def resume_campaign(
    campaign_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> CampaignStatusUpdateOut:
    """Starts a campaign now — covers draft, scheduled, and paused campaigns
    alike, since "resume" just means "the dialer/dispatcher may act on this
    campaign starting now"."""
    campaign = _guard_campaign_access(
        await db.get(CallCampaign, campaign_id), scope_org_id, org, payload
    )
    campaign.status = "running"
    # Manually starting a scheduled campaign early shouldn't leave a stale
    # future timestamp displayed once it's already running.
    campaign.scheduled_start_at = None
    await db.commit()
    return CampaignStatusUpdateOut(id=campaign.id, status=campaign.status)


@router.post("/campaigns/{campaign_id}/schedule", response_model=CampaignStatusUpdateOut)
async def schedule_campaign(
    campaign_id: UUID,
    body: CampaignScheduleIn,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> CampaignStatusUpdateOut:
    campaign = _guard_campaign_access(
        await db.get(CallCampaign, campaign_id), scope_org_id, org, payload
    )
    if body.scheduled_start_at <= datetime.now(UTC):
        raise HTTPException(status_code=400, detail="scheduled_start_at must be in the future")
    campaign.status = "scheduled"
    campaign.scheduled_start_at = body.scheduled_start_at
    await db.commit()
    return CampaignStatusUpdateOut(id=campaign.id, status=campaign.status)


@router.post(
    "/campaigns/{campaign_id}/targets/{target_id}/retry",
    response_model=CampaignTargetOut,
)
async def retry_campaign_target(
    campaign_id: UUID,
    target_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> CampaignTargetOut:
    """Re-queue a single failed target for another attempt.

    Resets it back to ``pending`` with a fresh ``attempt_count`` so it isn't
    immediately skipped by the dialer/dispatcher's ``attempt_count <
    max_attempts`` claim filter (see workers/campaign_dialer.py and
    workers/whatsapp_dispatcher.py). Also flips a 'completed'/'paused'
    campaign back to 'running' — both claim loops only ever pick up targets
    of a running campaign, so a fully-finished campaign would otherwise sit
    forever without retrying this one target.
    """
    campaign = _guard_campaign_access(
        await db.get(CallCampaign, campaign_id), scope_org_id, org, payload
    )
    target = await db.get(CampaignTarget, target_id)
    if target is None or target.campaign_id != campaign.id:
        raise HTTPException(status_code=404, detail="target not found")
    if target.status != "failed":
        raise HTTPException(status_code=400, detail="only a failed target can be retried")

    target.status = "pending"
    target.attempt_count = 0
    target.disposition_reason = None
    if campaign.status in ("completed", "paused"):
        campaign.status = "running"
        campaign.scheduled_start_at = None

    await db.commit()
    await db.refresh(target)
    return CampaignTargetOut.model_validate(target)


@router.get("/settings")
async def get_settings(
    x_admin_token: str | None = Header(None),
) -> dict:
    return {
        "environment": settings.environment,
        "default_org_id": str(settings.default_org_id),
        "log_level": settings.log_level,
    }


def _whatsapp_settings_out(
    org_record: Org | None, phone_number_id: str | None = None
) -> WhatsAppSettingsOut:
    """This ORG's own Meta channel status — no platform-wide fallback, see
    core/org_credentials.py::resolve_meta_credentials — plus the one
    editable DB-backed field: the org's handoff-notification template
    choice. ``graph_api_version``/``webhook_url`` stay platform-wide (not
    secrets, not per-org). ``phone_number_id`` is this org's default
    dedicated WhatsApp number (see channels/voice/org_numbers.py::
    get_default_whatsapp_number_id) — the caller resolves it, since this
    helper stays sync/DB-free."""
    creds = resolve_meta_credentials(org_record)
    return WhatsAppSettingsOut(
        configured=creds is not None,
        app_id_configured=bool(org_record and org_record.meta_app_id),
        app_secret_configured=bool(org_record and org_record.meta_app_secret_encrypted),
        verify_token_configured=bool(org_record and org_record.meta_verify_token_encrypted),
        access_token_configured=bool(org_record and org_record.meta_access_token_encrypted),
        phone_number_id=phone_number_id,
        whatsapp_business_account_id=org_record.meta_whatsapp_business_account_id if org_record else None,
        graph_api_version=settings.meta_graph_api_version,
        webhook_url=f"{settings.public_base_url.rstrip('/')}/webhook/whatsapp",
        agent_connect_template_name=(
            org_record.agent_connect_template_name if org_record else None
        ),
        appointment_confirmation_template_name=(
            org_record.appointment_confirmation_template_name if org_record else None
        ),
        appointment_reminder_template_name=(
            org_record.appointment_reminder_template_name if org_record else None
        ),
    )


@router.get("/settings/whatsapp", response_model=WhatsAppSettingsOut)
async def get_whatsapp_settings(
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> WhatsAppSettingsOut:
    """WhatsApp/Meta channel config status for the /whatsapp/settings page."""
    phone_number_id = await get_default_whatsapp_number_id(db, org)
    return _whatsapp_settings_out(await db.get(Org, org), phone_number_id)


@router.put("/settings/whatsapp", response_model=WhatsAppSettingsOut)
async def update_whatsapp_settings(
    body: WhatsAppSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> WhatsAppSettingsOut:
    """Set (or, with null, clear back to the built-in default) whichever of
    the template fields are present in the request body — see
    core/tools.py::transfer_to_human, send_appointment_confirmation,
    schedule_appointment_reminders. Fields omitted from the body are left
    untouched (``exclude_unset``), so each picker on the WhatsApp settings
    page can PUT just its own field without clobbering the other two."""
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    updates = body.model_dump(exclude_unset=True)
    for field in (
        "agent_connect_template_name",
        "appointment_confirmation_template_name",
        "appointment_reminder_template_name",
    ):
        if field in updates:
            name = (updates[field] or "").strip()
            setattr(record, field, name or None)
    await db.commit()
    phone_number_id = await get_default_whatsapp_number_id(db, org)
    return _whatsapp_settings_out(record, phone_number_id)


@router.get("/settings/calling", response_model=CallingSettingsOut)
async def get_calling_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> CallingSettingsOut:
    """Status of the Plivo voice channel config for the /calling/settings
    page, plus the calling org's own `preferred_provider` override — see
    get_whatsapp_settings for why the credential-status fields stay
    view-only; `preferred_provider` is the one editable field here (see
    `update_calling_settings` below).

    Provider preference is centralized with the org admin: a `role=="member"`
    caller (`member_scope` non-null — see `MemberScopeDep`) is refused
    outright rather than shown a read-only value, so the setting stays fully
    invisible to them, not just non-editable.
    """
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view calling provider settings")
    record = await db.get(Org, org)
    plivo_creds = resolve_plivo_credentials(record)
    plivo_default, _twilio_default = await get_default_numbers(db, org)
    return CallingSettingsOut(
        configured=voice_plivo.is_configured(plivo_creds),
        auth_id_configured=bool(record and record.plivo_auth_id),
        auth_token_configured=bool(record and record.plivo_auth_token_encrypted),
        phone_number=plivo_default,
        answer_webhook_url=f"{settings.public_base_url.rstrip('/')}/voice/answer",
        preferred_provider=record.preferred_voice_provider if record else None,
    )


@router.put("/settings/calling", response_model=CallingSettingsOut)
async def update_calling_settings(
    body: CallingSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> CallingSettingsOut:
    """Set (or, with `preferred_provider: null`, clear back to automatic)
    this org's preferred voice provider — applied at every outbound-calling
    entry point via `initiate_call`'s `preferred_provider` kwarg (single
    admin call, AI callback, campaign dialer, follow-up dispatcher).

    Org-admin-only, same as `get_calling_settings` above — a `role=="member"`
    caller is refused rather than allowed to change the org's default."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change calling provider settings")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.preferred_voice_provider = body.preferred_provider
    await db.commit()
    plivo_creds = resolve_plivo_credentials(record)
    plivo_default, _twilio_default = await get_default_numbers(db, org)
    return CallingSettingsOut(
        configured=voice_plivo.is_configured(plivo_creds),
        auth_id_configured=bool(record.plivo_auth_id),
        auth_token_configured=bool(record.plivo_auth_token_encrypted),
        phone_number=plivo_default,
        answer_webhook_url=f"{settings.public_base_url.rstrip('/')}/voice/answer",
        preferred_provider=record.preferred_voice_provider,
    )


def _voice_greeting_out(record: Org | None) -> VoiceGreetingSettingsOut:
    return VoiceGreetingSettingsOut(
        greeting=record.voice_greeting if record else None,
        brand_name=voice_greeting.effective_brand(record),
        ai_disclosure_required=settings.voice_greeting_ai_disclosure,
        max_chars=voice_greeting.MAX_GREETING_CHARS,
    )


@router.get("/settings/voice-greeting", response_model=VoiceGreetingSettingsOut)
async def get_voice_greeting_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceGreetingSettingsOut:
    """This org's custom opening line for voice calls (None = the default
    greeting). Org-admin-only, like the calling-provider setting."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view voice greeting settings")
    return _voice_greeting_out(await db.get(Org, org))


@router.put("/settings/voice-greeting", response_model=VoiceGreetingSettingsOut)
async def update_voice_greeting_settings(
    body: VoiceGreetingSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceGreetingSettingsOut:
    """Set (or, with a null/blank greeting, clear) this org's opening line.
    Takes effect on the org's next call; calls already in progress are
    untouched. Rejected with 422 if it is too long or doesn't identify the
    agent as an AI (see channels/voice/greeting.py::validate_greeting)."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change voice greeting settings")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    try:
        record.voice_greeting = voice_greeting.validate_greeting(body.greeting)
    except voice_greeting.GreetingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await db.commit()
    return _voice_greeting_out(record)


def _voice_profile_out(record: Org | None) -> VoiceProfileSettingsOut:
    stored = record.voice_profile if record else None
    resolved = voice_profile_mod.resolve_profile(stored)
    if resolved is None:
        # No profile: show exactly what a call sends (the platform voice/model the call resolves, and the same
        # default settings it builds, style 0.15 included on the models that take it).
        model_id = voice_profile_mod.platform_model_id()
        effective: dict = {
            "voice_id": voice_profile_mod.platform_voice_id(),
            "model_id": model_id,
            "voice_settings": voice_profile_mod.default_voice_settings(model_id),
            "normalize_speech": False,
            "speaking_style": False,
            "natural_hinglish": False,
            "tone": None,
            "chunk_schedule": None,
            "pronunciations": {},
            "preferred_language": None,
            "natural_speech": False,
            "hindi_script": None,
            "phrase_flush": None,
            "phrase_min_chars": None,
            "phrase_soft_chars": None,
            "phrase_max_hold_chars": None,
            "phrase_max_hold_ms": None,
        }
    else:
        effective = {
            "voice_id": resolved.voice_id,
            "model_id": resolved.model_id,
            "voice_settings": dict(resolved.voice_settings),
            "normalize_speech": resolved.normalize,
            "speaking_style": resolved.speaking_style,
            "natural_hinglish": resolved.natural_hinglish,
            "tone": resolved.tone,
            "chunk_schedule": list(resolved.chunk_schedule) if resolved.chunk_schedule else None,
            "pronunciations": dict(resolved.pronunciations),
            "preferred_language": resolved.language,
            "natural_speech": resolved.natural_speech,
            "hindi_script": resolved.hindi_script,
            "phrase_flush": resolved.phrase_flush,
            "phrase_min_chars": resolved.phrase_min_chars,
            "phrase_soft_chars": resolved.phrase_soft_chars,
            "phrase_max_hold_chars": resolved.phrase_max_hold_chars,
            "phrase_max_hold_ms": resolved.phrase_max_hold_ms,
        }
    return VoiceProfileSettingsOut(
        profile=stored,
        effective=effective,
        allowed_models=dict(voice_profile_mod.ALLOWED_MODELS),
        style_models=sorted(voice_profile_mod.STYLE_MODELS),
        speed_range=voice_profile_mod.SPEED_RANGE,
    )


@router.get("/settings/voice-profile", response_model=VoiceProfileSettingsOut)
async def get_voice_profile_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceProfileSettingsOut:
    """This org's voice profile (None = the platform voice, unchanged) and
    what a call would use. Org-admin-only."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view voice profile settings")
    return _voice_profile_out(await db.get(Org, org))


@router.put("/settings/voice-profile", response_model=VoiceProfileSettingsOut)
async def update_voice_profile_settings(
    body: VoiceProfileSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceProfileSettingsOut:
    """Save (or, with a null profile, clear) this org's voice profile. Applies
    from the org's next call. Unknown fields, out-of-range values, unknown
    models and malformed voice ids are rejected with 422."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change voice profile settings")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    stored: dict | None = None
    if body.profile is not None:
        try:
            body.profile.check_cross_fields()
        except voice_profile_mod.VoiceProfileError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        stored = body.profile.model_dump(exclude_unset=True, exclude_none=True) or None
    record.voice_profile = stored
    await db.commit()
    return _voice_profile_out(record)


@router.get("/settings/voice-profile/phrases")
async def list_voice_preview_phrases(
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> dict:
    """The representative phrase set shared by preview and scripts/voice_compare.py."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can use voice preview")
    return {"phrases": voice_preview.load_phrases(), "max_chars": settings.voice_preview_max_chars}


@router.post("/settings/voice-profile/preview")
async def preview_voice_profile(
    body: VoicePreviewIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> RawResponse:
    """Synthesize one short phrase with this org's saved profile (or the
    candidate ``profile`` in the body) and return it as a WAV. Never saves
    anything. Org-admin-only, length-capped and rate-limited per org."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can use voice preview")
    text = body.text
    if body.phrase_id:
        text = voice_preview.phrase_text(body.phrase_id)
        if text is None:
            raise HTTPException(status_code=422, detail=f"Unknown phrase_id {body.phrase_id!r}")
    text = " ".join((text or "").split())
    if not text:
        raise HTTPException(status_code=422, detail="Provide text or a phrase_id")
    if len(text) > settings.voice_preview_max_chars:
        raise HTTPException(
            status_code=422,
            detail=f"Preview text is too long ({len(text)} > {settings.voice_preview_max_chars} characters)",
        )
    if body.profile is not None:
        try:
            body.profile.check_cross_fields()
        except voice_profile_mod.VoiceProfileError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        raw = body.profile.model_dump(exclude_unset=True, exclude_none=True)
    else:
        record = await db.get(Org, org)
        raw = record.voice_profile if record else None
    voice = voice_profile_mod.resolve_profile(raw)
    if not elevenlabs_client.is_configured():
        raise HTTPException(
            status_code=503, detail="Voice preview needs ElevenLabs, which is not configured on this server"
        )
    if not voice_preview.preview_limiter.allow(org, settings.voice_preview_per_minute):
        raise HTTPException(status_code=429, detail="Too many previews; try again in a minute")
    try:
        result = await voice_preview.synthesize(text, voice)
    except voice_preview.PreviewUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except voice_preview.PreviewFailed as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if settings.voice_metering_v2:
        # Previews cost real TTS characters; measured = what was sent to the provider.
        try:
            await record_usage(
                db,
                organization_id=org,
                event_id=deterministic_event_id("voice_preview", uuid4().hex),
                service="ai",
                usage_type="tts_characters",
                quantity=len(text),
                unit="characters",
                provider="elevenlabs",
                source="voice_preview",
                metadata={"basis": "measured", "model": voice.model_id if voice else settings.elevenlabs_model_id},
            )
            await db.commit()
        except Exception:  # noqa: BLE001 - metering must not fail a preview
            logger.warning("voice_preview_metering_failed", exc_info=True)
    return RawResponse(
        content=voice_preview.ulaw_wav(result.audio),
        media_type="audio/wav",
        headers={"X-Voice-First-Audio-Ms": str(result.first_audio_ms)},
    )


def _voice_compliance_out(record: Org | None) -> VoiceComplianceSettingsOut:
    stored = record.voice_compliance if record else None
    policy = voice_compliance.resolve_recording_policy(stored, None)
    return VoiceComplianceSettingsOut(
        compliance=stored or None,
        is_default=not stored,
        default_recording_mode=policy.mode,
    )


@router.get("/settings/voice-compliance", response_model=VoiceComplianceSettingsOut)
async def get_voice_compliance_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceComplianceSettingsOut:
    """This org's call-recording notice / consent / retention policy. Not set (the default for every
    existing org) means the long-standing behaviour: every call is recorded, with no spoken notice."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view voice compliance settings")
    return _voice_compliance_out(await db.get(Org, org))


@router.put("/settings/voice-compliance", response_model=VoiceComplianceSettingsOut)
async def update_voice_compliance_settings(
    body: VoiceComplianceSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceComplianceSettingsOut:
    """Set (or, with ``compliance: null``, clear back to the default) the recording policy. Takes
    effect on the org's next call. Whether a given mode is lawful where the org calls is the org's
    decision; this only validates the shape."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change voice compliance settings")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    if body.compliance is None:
        record.voice_compliance = None
    else:
        try:
            parsed = voice_compliance.validate(body.compliance)
        except ValidationError as exc:
            raise HTTPException(
                status_code=422,
                detail="; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()),
            ) from exc
        record.voice_compliance = parsed.model_dump(mode="json", exclude_none=True)
    await db.commit()
    return _voice_compliance_out(record)


@router.get("/settings/country-code", response_model=CountryCodeSettingsOut)
async def get_country_code_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> CountryCodeSettingsOut:
    """This org's default dialing prefix (set at org creation, editable here
    by the org admin) — see core/phone.py. Org-admin-only, like the calling
    provider setting: a `role=="member"` caller is refused."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view the country code")
    record = await db.get(Org, org)
    return CountryCodeSettingsOut(
        default_country_code=record.default_country_code if record else "+91"
    )


@router.put("/settings/country-code", response_model=CountryCodeSettingsOut)
async def update_country_code_settings(
    body: CountryCodeSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> CountryCodeSettingsOut:
    """Change the prefix added to numbers entered without one. Only affects
    numbers entered from now on — already-stored numbers are left untouched."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the country code")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.default_country_code = body.default_country_code
    await db.commit()
    return CountryCodeSettingsOut(default_country_code=record.default_country_code)


@router.get("/settings/openai-key", response_model=OpenAIKeySettingsOut)
async def get_openai_key_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> OpenAIKeySettingsOut:
    """Status of this org's own OpenAI key. The real value is never returned
    once saved — only whether one is configured, same pattern as
    `get_calling_settings` above. Org-admin-only: a `role=="member"` caller
    is refused outright rather than shown even the masked status."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view the OpenAI key setting")
    record = await db.get(Org, org)
    if record is None or not record.openai_api_key_encrypted:
        return OpenAIKeySettingsOut(configured=False, key_preview=None)
    decrypted = decrypt_secret(record.openai_api_key_encrypted)
    return OpenAIKeySettingsOut(
        configured=decrypted is not None,
        key_preview=mask_secret(decrypted) if decrypted else None,
    )


@router.put("/settings/openai-key", response_model=OpenAIKeySettingsOut)
async def update_openai_key_settings(
    body: OpenAIKeySettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> OpenAIKeySettingsOut:
    """Set this org's own OpenAI key, encrypted at rest (core/crypto.py) —
    every OpenAI call for this org (chat, transcription, voice Realtime)
    then uses it instead of the platform's shared key, via
    core/org_openai_key.py::resolve_openai_api_key. Org-admin-only, same as
    `get_openai_key_settings` above."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the OpenAI key setting")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    api_key = body.api_key.strip()
    record.openai_api_key_encrypted = encrypt_secret(api_key)
    await db.commit()
    return OpenAIKeySettingsOut(configured=True, key_preview=mask_secret(api_key))


@router.delete("/settings/openai-key", response_model=OpenAIKeySettingsOut)
async def delete_openai_key_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> OpenAIKeySettingsOut:
    """Clear this org's own OpenAI key, falling back to the platform key on
    every subsequent call. Org-admin-only, same as the endpoints above."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the OpenAI key setting")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.openai_api_key_encrypted = None
    await db.commit()
    return OpenAIKeySettingsOut(configured=False, key_preview=None)


def _plivo_credentials_settings_out(record: Org | None) -> PlivoCredentialsSettingsOut:
    if record is None or not record.plivo_auth_id or not record.plivo_auth_token_encrypted:
        return PlivoCredentialsSettingsOut(configured=False, auth_id=None, auth_token_preview=None)
    decrypted = decrypt_secret(record.plivo_auth_token_encrypted)
    return PlivoCredentialsSettingsOut(
        configured=decrypted is not None,
        auth_id=record.plivo_auth_id,
        auth_token_preview=mask_secret(decrypted) if decrypted else None,
    )


@router.get("/settings/plivo-credentials", response_model=PlivoCredentialsSettingsOut)
async def get_plivo_credentials_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> PlivoCredentialsSettingsOut:
    """Status of this org's own Plivo account — no platform-wide fallback,
    see core/org_credentials.py::resolve_plivo_credentials. Org-admin-only,
    same as get_openai_key_settings above."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view the Plivo credentials")
    return _plivo_credentials_settings_out(await db.get(Org, org))


@router.put("/settings/plivo-credentials", response_model=PlivoCredentialsSettingsOut)
async def update_plivo_credentials_settings(
    body: PlivoCredentialsSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> PlivoCredentialsSettingsOut:
    """Set this org's own Plivo account — auth_id in plaintext (not a
    secret), auth_token encrypted at rest (core/crypto.py). Fires a
    best-effort background task to register the inbound Answer URL for any
    dedicated Plivo numbers this org already has (see
    channels/voice/plivo_provisioning.py) — no redeploy needed."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the Plivo credentials")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.plivo_auth_id = body.auth_id.strip()
    record.plivo_auth_token_encrypted = encrypt_secret(body.auth_token.strip())
    await db.commit()
    fire_and_forget_register_org_plivo_numbers(org)
    return _plivo_credentials_settings_out(record)


@router.delete("/settings/plivo-credentials", response_model=PlivoCredentialsSettingsOut)
async def delete_plivo_credentials_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> PlivoCredentialsSettingsOut:
    """Clear this org's own Plivo account. There is no platform-wide
    fallback — Plivo becomes unavailable for this org until re-configured."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the Plivo credentials")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.plivo_auth_id = None
    record.plivo_auth_token_encrypted = None
    await db.commit()
    return PlivoCredentialsSettingsOut(configured=False, auth_id=None, auth_token_preview=None)


def _twilio_credentials_settings_out(record: Org | None) -> TwilioCredentialsSettingsOut:
    if record is None or not record.twilio_account_sid or not record.twilio_auth_token_encrypted:
        return TwilioCredentialsSettingsOut(configured=False, account_sid=None, auth_token_preview=None)
    decrypted = decrypt_secret(record.twilio_auth_token_encrypted)
    return TwilioCredentialsSettingsOut(
        configured=decrypted is not None,
        account_sid=record.twilio_account_sid,
        auth_token_preview=mask_secret(decrypted) if decrypted else None,
    )


@router.get("/settings/twilio-credentials", response_model=TwilioCredentialsSettingsOut)
async def get_twilio_credentials_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> TwilioCredentialsSettingsOut:
    """Status of this org's own Twilio account — no platform-wide fallback,
    see core/org_credentials.py::resolve_twilio_credentials. Org-admin-only,
    same as get_openai_key_settings above."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view the Twilio credentials")
    return _twilio_credentials_settings_out(await db.get(Org, org))


@router.put("/settings/twilio-credentials", response_model=TwilioCredentialsSettingsOut)
async def update_twilio_credentials_settings(
    body: TwilioCredentialsSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> TwilioCredentialsSettingsOut:
    """Set this org's own Twilio account — account_sid in plaintext (not a
    secret), auth_token encrypted at rest (core/crypto.py)."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the Twilio credentials")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.twilio_account_sid = body.account_sid.strip()
    record.twilio_auth_token_encrypted = encrypt_secret(body.auth_token.strip())
    await db.commit()
    return _twilio_credentials_settings_out(record)


@router.delete("/settings/twilio-credentials", response_model=TwilioCredentialsSettingsOut)
async def delete_twilio_credentials_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> TwilioCredentialsSettingsOut:
    """Clear this org's own Twilio account. There is no platform-wide
    fallback — Twilio becomes unavailable for this org until re-configured."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the Twilio credentials")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.twilio_account_sid = None
    record.twilio_auth_token_encrypted = None
    await db.commit()
    return TwilioCredentialsSettingsOut(configured=False, account_sid=None, auth_token_preview=None)


def _meta_credentials_settings_out(record: Org | None) -> MetaCredentialsSettingsOut:
    if record is None:
        return MetaCredentialsSettingsOut(configured=False)
    creds = resolve_meta_credentials(record)
    app_secret = decrypt_secret(record.meta_app_secret_encrypted) if record.meta_app_secret_encrypted else None
    access_token = (
        decrypt_secret(record.meta_access_token_encrypted) if record.meta_access_token_encrypted else None
    )
    verify_token = (
        decrypt_secret(record.meta_verify_token_encrypted) if record.meta_verify_token_encrypted else None
    )
    return MetaCredentialsSettingsOut(
        configured=creds is not None,
        app_id=record.meta_app_id,
        app_secret_configured=app_secret is not None,
        app_secret_preview=mask_secret(app_secret) if app_secret else None,
        access_token_configured=access_token is not None,
        access_token_preview=mask_secret(access_token) if access_token else None,
        business_account_id=record.meta_whatsapp_business_account_id,
        verify_token_configured=verify_token is not None,
        verify_token_preview=mask_secret(verify_token) if verify_token else None,
    )


@router.get("/settings/meta-credentials", response_model=MetaCredentialsSettingsOut)
async def get_meta_credentials_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> MetaCredentialsSettingsOut:
    """Status of this org's own Meta WhatsApp App — no platform-wide
    fallback, see core/org_credentials.py::resolve_meta_credentials.
    Org-admin-only, same as get_openai_key_settings above."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can view the Meta credentials")
    return _meta_credentials_settings_out(await db.get(Org, org))


@router.put("/settings/meta-credentials", response_model=MetaCredentialsSettingsOut)
async def update_meta_credentials_settings(
    body: MetaCredentialsSettingsIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> MetaCredentialsSettingsOut:
    """Set this org's own Meta WhatsApp App — app_id/business_account_id in
    plaintext (not secrets), app_secret/access_token/verify_token encrypted
    at rest (core/crypto.py). On success, best-effort registers this org's
    webhook subscription with Meta via the Graph API (callback URL + verify
    token on the App, and the App-to-WABA subscription) instead of leaving
    that as a manual App-dashboard step — see
    channels/whatsapp/webhook_registration.py."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the Meta credentials")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.meta_app_id = body.app_id.strip()
    record.meta_app_secret_encrypted = encrypt_secret(body.app_secret.strip())
    record.meta_access_token_encrypted = encrypt_secret(body.access_token.strip())
    record.meta_whatsapp_business_account_id = (
        body.business_account_id.strip() if body.business_account_id else None
    )
    record.meta_verify_token_encrypted = (
        encrypt_secret(body.verify_token.strip()) if body.verify_token else None
    )
    await db.commit()
    fire_and_forget_register_org_webhook(org)
    return _meta_credentials_settings_out(record)


@router.delete("/settings/meta-credentials", response_model=MetaCredentialsSettingsOut)
async def delete_meta_credentials_settings(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> MetaCredentialsSettingsOut:
    """Clear this org's own Meta WhatsApp App. There is no platform-wide
    fallback — WhatsApp becomes unavailable for this org until
    re-configured."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change the Meta credentials")
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.meta_app_id = None
    record.meta_app_secret_encrypted = None
    record.meta_access_token_encrypted = None
    record.meta_whatsapp_business_account_id = None
    record.meta_verify_token_encrypted = None
    await db.commit()
    return MetaCredentialsSettingsOut(configured=False)


# ---------------------------------------------------------------------------
# §2.6 — Day 1 control-plane endpoints
# ---------------------------------------------------------------------------


@router.get("/prompts", response_model=PromptsOut)
async def get_prompts(
    x_admin_token: str | None = Header(None),
) -> PromptsOut:
    """Read-only view of the active system prompts."""
    return PromptsOut(
        base=OUTBOUND_CALL_PROMPT,
        voice_append=render_voice_append(
            settings.voice_brand_name, ai_disclosure=settings.voice_greeting_ai_disclosure
        ),
        whatsapp_append=WHATSAPP_APPEND,
    )


@router.get("/tools")
async def get_tools(
    x_admin_token: str | None = Header(None),
) -> list[dict]:
    """Read-only view of the registered tool schemas."""
    return TOOL_DEFINITIONS


@router.get("/script", response_model=ScriptOut)
async def get_script(
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> ScriptOut:
    """The calling org's active script — its own override if set, else the
    platform default (`OUTBOUND_CALL_PROMPT`)."""
    record = await db.get(Org, org)
    if record is not None and record.script:
        return ScriptOut(script=record.script, is_default=False)
    return ScriptOut(script=OUTBOUND_CALL_PROMPT.strip(), is_default=True)


@router.put("/script", response_model=ScriptOut)
async def update_script(
    body: ScriptIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> ScriptOut:
    """Set (or, with an empty body, clear) the calling org's script override.
    Both the WhatsApp and voice channels pick this up on their next turn/call
    (see `core/agent.py::_system_prompt_for` and
    `channels/voice/realtime_bridge.py::_system_instructions`)."""
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.script = body.script.strip() if body.script and body.script.strip() else None
    await db.commit()
    if record.script:
        return ScriptOut(script=record.script, is_default=False)
    return ScriptOut(script=OUTBOUND_CALL_PROMPT.strip(), is_default=True)


@router.get("/scripts", response_model=list[ScriptLibraryOut])
async def list_scripts(
    db: DbDep,
    org: RequestOrgDep,
    channel: str = Query("voice", pattern="^(voice|whatsapp)$"),
    x_admin_token: str | None = Header(None),
) -> list[ScriptLibraryOut]:
    """This org's script library for one channel — see db/models/script.py.
    Pick one per campaign (POST /admin/campaigns' script_id/
    whatsapp_script_id) or leave the org's is_default one (for that channel)
    as the fallback every campaign without its own pick uses. Defaults to
    "voice" so existing callers that never sent `channel` keep working."""
    result = await db.execute(
        select(Script)
        .where(Script.org_id == org, Script.channel == channel)
        .order_by(Script.created_at)
    )
    return [ScriptLibraryOut.model_validate(s) for s in result.scalars().all()]


@router.post("/scripts", response_model=ScriptLibraryOut, status_code=201)
async def create_script(
    body: ScriptCreateIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> ScriptLibraryOut:
    """Add a script to this org's library, under `body.channel` (default
    "voice"). An org's very first script on that channel always becomes its
    default regardless of `is_default` — an org is never left with zero
    default scripts for a channel once it has at least one there.
    Otherwise, marking this one default unsets whichever script on the same
    channel previously held it."""
    # As for voice-profile settings: a role=member session may not change what the agent says.
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change scripts")
    has_any = (
        await db.execute(
            select(Script.id).where(Script.org_id == org, Script.channel == body.channel).limit(1)
        )
    ).first() is not None
    make_default = body.is_default or not has_any
    if make_default:
        await db.execute(
            update(Script)
            .where(Script.org_id == org, Script.channel == body.channel, Script.is_default.is_(True))
            .values(is_default=False)
        )
    if body.phone_number_id is not None:
        number = await db.get(OrgPhoneNumber, body.phone_number_id)
        if number is None or number.org_id != org or number.provider != "whatsapp":
            raise HTTPException(status_code=400, detail="phone_number_id does not belong to this org")
    script = Script(
        org_id=org,
        name=body.name.strip(),
        content=body.content,
        channel=body.channel,
        is_default=make_default,
        phone_number_id=body.phone_number_id,
    )
    db.add(script)
    await db.commit()
    await db.refresh(script)
    return ScriptLibraryOut.model_validate(script)


@router.patch("/scripts/{script_id}", response_model=ScriptLibraryOut)
async def update_script_library_item(
    script_id: UUID,
    body: ScriptUpdateIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> ScriptLibraryOut:
    """Rename and/or edit a script's content. Use POST
    /admin/scripts/{id}/set-default to change which script is the default."""
    # As for voice-profile settings: a role=member session may not change what the agent says.
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change scripts")
    script = await db.get(Script, script_id)
    if script is None or script.org_id != org:
        raise HTTPException(status_code=404, detail="Script not found")
    fields = body.model_dump(exclude_unset=True)
    if "name" in fields:
        script.name = fields["name"].strip()
    if "content" in fields:
        script.content = fields["content"]
    if "phone_number_id" in fields:
        if fields["phone_number_id"] is not None:
            number = await db.get(OrgPhoneNumber, fields["phone_number_id"])
            if number is None or number.org_id != org or number.provider != "whatsapp":
                raise HTTPException(
                    status_code=400, detail="phone_number_id does not belong to this org"
                )
        script.phone_number_id = fields["phone_number_id"]
    await db.commit()
    await db.refresh(script)
    return ScriptLibraryOut.model_validate(script)


@router.post("/scripts/{script_id}/set-default", response_model=ScriptLibraryOut)
async def set_default_script(
    script_id: UUID,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> ScriptLibraryOut:
    """Make this the org's default script for its channel, atomically
    unsetting whichever one previously held that flag on the same channel."""
    # As for voice-profile settings: a role=member session may not change what the agent says.
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change scripts")
    script = await db.get(Script, script_id)
    if script is None or script.org_id != org:
        raise HTTPException(status_code=404, detail="Script not found")
    await db.execute(
        update(Script)
        .where(Script.org_id == org, Script.channel == script.channel, Script.is_default.is_(True))
        .values(is_default=False)
    )
    script.is_default = True
    await db.commit()
    await db.refresh(script)
    return ScriptLibraryOut.model_validate(script)


@router.delete("/scripts/{script_id}")
async def delete_script(
    script_id: UUID,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> dict[str, bool]:
    """Remove a script from the library. Deleting the current default
    doesn't promote another one — campaigns/calls just fall back further
    (to the platform default) until a new default is set. Any campaign that
    referenced this script keeps working: its script_id is cleared (ON
    DELETE SET NULL), falling back to the org default at call time."""
    # As for voice-profile settings: a role=member session may not change what the agent says.
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can change scripts")
    script = await db.get(Script, script_id)
    if script is None or script.org_id != org:
        raise HTTPException(status_code=404, detail="Script not found")
    await db.delete(script)
    await db.commit()
    return {"ok": True}


@router.get("/qualification-criteria-presets", response_model=list[QualificationCriteriaPresetOut])
async def list_qualification_criteria_presets(
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> list[QualificationCriteriaPresetOut]:
    """This org's saved qualification-criteria presets — picked from a
    dropdown when creating a campaign (POST /admin/campaigns' ``criteria``)
    instead of retyping the bar every time."""
    result = await db.execute(
        select(QualificationCriteriaPreset)
        .where(QualificationCriteriaPreset.org_id == org)
        .order_by(QualificationCriteriaPreset.created_at)
    )
    return [QualificationCriteriaPresetOut.model_validate(p) for p in result.scalars().all()]


@router.post(
    "/qualification-criteria-presets", response_model=QualificationCriteriaPresetOut, status_code=201
)
async def create_qualification_criteria_preset(
    body: QualificationCriteriaPresetCreateIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> QualificationCriteriaPresetOut:
    """Add a preset to this org's qualification-criteria library."""
    preset = QualificationCriteriaPreset(
        org_id=org, name=body.name.strip(), criteria_text=body.criteria_text.strip()
    )
    db.add(preset)
    await db.commit()
    await db.refresh(preset)
    return QualificationCriteriaPresetOut.model_validate(preset)


@router.patch(
    "/qualification-criteria-presets/{preset_id}", response_model=QualificationCriteriaPresetOut
)
async def update_qualification_criteria_preset(
    preset_id: UUID,
    body: QualificationCriteriaPresetUpdateIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> QualificationCriteriaPresetOut:
    """Rename and/or edit a preset's criteria text. Campaigns already created
    from this preset keep their own copy of the text (CallCampaign.criteria)
    and are unaffected."""
    preset = await db.get(QualificationCriteriaPreset, preset_id)
    if preset is None or preset.org_id != org:
        raise HTTPException(status_code=404, detail="Qualification criteria preset not found")
    fields = body.model_dump(exclude_unset=True)
    if "name" in fields:
        preset.name = fields["name"].strip()
    if "criteria_text" in fields:
        preset.criteria_text = fields["criteria_text"].strip()
    await db.commit()
    await db.refresh(preset)
    return QualificationCriteriaPresetOut.model_validate(preset)


@router.delete("/qualification-criteria-presets/{preset_id}")
async def delete_qualification_criteria_preset(
    preset_id: UUID,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> dict[str, bool]:
    """Remove a preset from the library. Campaigns already created from it
    keep their own copy of the criteria text and are unaffected."""
    preset = await db.get(QualificationCriteriaPreset, preset_id)
    if preset is None or preset.org_id != org:
        raise HTTPException(status_code=404, detail="Qualification criteria preset not found")
    await db.delete(preset)
    await db.commit()
    return {"ok": True}


@router.get("/lead-status-presets", response_model=list[LeadStatusPresetOut])
async def list_lead_status_presets(
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> list[LeadStatusPresetOut]:
    """This org's custom pipeline stages, on top of the built-in
    new/contacted/qualified/converted/lost (LEAD_STATUSES) — offered
    alongside them in the lead status dropdown."""
    result = await db.execute(
        select(LeadStatusPreset)
        .where(LeadStatusPreset.org_id == org)
        .order_by(LeadStatusPreset.created_at)
    )
    return [LeadStatusPresetOut.model_validate(p) for p in result.scalars().all()]


@router.post("/lead-status-presets", response_model=LeadStatusPresetOut, status_code=201)
async def create_lead_status_preset(
    body: LeadStatusPresetCreateIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> LeadStatusPresetOut:
    """Add a custom status to this org's lead pipeline."""
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Status name can't be blank")
    if name in LEAD_STATUSES:
        raise HTTPException(status_code=409, detail=f"'{name}' is already a built-in status")
    existing = (
        await db.execute(
            select(LeadStatusPreset).where(
                LeadStatusPreset.org_id == org, LeadStatusPreset.name == name
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return LeadStatusPresetOut.model_validate(existing)
    preset = LeadStatusPreset(org_id=org, name=name)
    db.add(preset)
    await db.commit()
    await db.refresh(preset)
    return LeadStatusPresetOut.model_validate(preset)


@router.delete("/lead-status-presets/{preset_id}")
async def delete_lead_status_preset(
    preset_id: UUID,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> dict[str, bool]:
    """Remove a custom status from the dropdown. Leads already set to it keep
    that status string — it just stops being offered for new picks."""
    preset = await db.get(LeadStatusPreset, preset_id)
    if preset is None or preset.org_id != org:
        raise HTTPException(status_code=404, detail="Lead status preset not found")
    await db.delete(preset)
    await db.commit()
    return {"ok": True}


@router.get(
    "/whatsapp-assets",
    response_model=list[WhatsAppAssetOut],
    dependencies=[Depends(require_feature("whatsapp_media"))],
)
async def list_whatsapp_assets(
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> list[WhatsAppAssetOut]:
    """This org's WhatsApp media library — files the AI agent can send to a
    contact who asks for that information (see core/tools.py's
    send_whatsapp_file). Metadata only; the bytes are served from the public
    /media/wa-asset route."""
    result = await db.execute(
        select(WhatsAppAsset)
        .where(WhatsAppAsset.org_id == org)
        .order_by(WhatsAppAsset.created_at)
    )
    return [WhatsAppAssetOut.model_validate(a) for a in result.scalars().all()]


@router.post(
    "/whatsapp-assets",
    response_model=WhatsAppAssetOut,
    status_code=201,
    dependencies=[Depends(require_feature("whatsapp_media"))],
)
async def create_whatsapp_asset(
    db: DbDep,
    org: RequestOrgDep,
    name: str = Form(...),
    description: str | None = Form(None),
    file: UploadFile = File(...),
    x_admin_token: str | None = Header(None),
) -> WhatsAppAssetOut:
    """Upload a file (PDF/document, image, or video) into this org's WhatsApp
    media library. ``media_type`` is inferred from the file's content type.
    Capped at 16 MB (see MAX_ASSET_BYTES / Meta's own media limits)."""
    label = name.strip()
    if not label:
        raise HTTPException(status_code=422, detail="A name is required.")

    raw = await file.read()
    if not raw:
        raise HTTPException(status_code=422, detail="The uploaded file is empty.")
    if len(raw) > MAX_ASSET_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"File is too large — the limit is {MAX_ASSET_BYTES // (1024 * 1024)} MB.",
        )

    mime = file.content_type or "application/octet-stream"
    asset = WhatsAppAsset(
        org_id=org,
        name=label,
        description=(description.strip() or None) if description else None,
        media_type=media_type_for_mime(mime),
        filename=(file.filename or label)[:255],
        mime_type=mime[:128],
        size_bytes=len(raw),
        data=raw,
        access_key=secrets.token_urlsafe(32),
    )
    db.add(asset)
    await db.commit()
    await db.refresh(asset)

    # Usage metering (req §6's WhatsApp media-processing / storage bullet):
    # bytes added to this org's media library, keyed to the asset's own id
    # (each upload creates a new row, so this is inherently one-shot — no
    # retry path reuses an existing asset id). Recorded as a proxy for
    # storage_gb_month rather than a true point-in-time GB-month measure,
    # since assets live as DB blobs with no separate storage lifecycle to
    # sample periodically.
    try:
        await record_usage(
            db,
            organization_id=org,
            event_id=deterministic_event_id("whatsapp_asset_uploaded", str(asset.id)),
            service="storage",
            usage_type="storage_gb_month",
            quantity=asset.size_bytes / (1024**3),
            unit="gb",
            source="whatsapp_asset_upload",
            metadata={"media_type": asset.media_type},
        )
        await db.commit()
    except Exception:  # noqa: BLE001
        # Matches every other try/commit/except pattern in this file (e.g.
        # the IntegrityError handlers above) — roll back a failed commit
        # rather than leave the request-scoped session pending.
        await db.rollback()
        logger.exception("usage_metering_failed", asset_id=str(asset.id))

    return WhatsAppAssetOut.model_validate(asset)


@router.patch(
    "/whatsapp-assets/{asset_id}",
    response_model=WhatsAppAssetOut,
    dependencies=[Depends(require_feature("whatsapp_media"))],
)
async def update_whatsapp_asset(
    asset_id: UUID,
    body: WhatsAppAssetUpdateIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> WhatsAppAssetOut:
    """Rename a library file or edit its description (what the agent reads to
    decide when to send it). Replacing the file itself = delete + re-upload."""
    asset = await db.get(WhatsAppAsset, asset_id)
    if asset is None or asset.org_id != org:
        raise HTTPException(status_code=404, detail="File not found")
    fields = body.model_dump(exclude_unset=True)
    if "name" in fields and fields["name"]:
        asset.name = fields["name"].strip()
    if "description" in fields:
        value = fields["description"]
        asset.description = value.strip() or None if value else None
    await db.commit()
    await db.refresh(asset)
    return WhatsAppAssetOut.model_validate(asset)


@router.delete(
    "/whatsapp-assets/{asset_id}",
    dependencies=[Depends(require_feature("whatsapp_media"))],
)
async def delete_whatsapp_asset(
    asset_id: UUID,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> dict[str, bool]:
    """Remove a file from the library. The agent's instructions stop listing
    it on its next turn."""
    asset = await db.get(WhatsAppAsset, asset_id)
    if asset is None or asset.org_id != org:
        raise HTTPException(status_code=404, detail="File not found")
    await db.delete(asset)
    await db.commit()
    return {"ok": True}


@router.get("/org-numbers", response_model=OrgNumbersOut)
async def get_org_numbers(
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> OrgNumbersOut:
    """The calling org's own WhatsApp/calling numbers — which inbound
    messages/calls on those numbers get attributed to this org instead of
    the platform default (see channels/whatsapp/adapter.py and
    channels/voice/webhook.py)."""
    result = await db.execute(
        select(Org).options(selectinload(Org.phone_numbers)).where(Org.id == org)
    )
    record = result.scalar_one_or_none()
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    return OrgNumbersOut(
        phone_numbers=[
            OrgPhoneNumberOut.model_validate(n, from_attributes=True) for n in record.phone_numbers
        ],
    )


@router.put("/org-numbers", response_model=OrgNumbersOut)
async def update_org_numbers(
    body: OrgNumbersIn,
    db: DbDep,
    org: RequestOrgDep,
    x_admin_token: str | None = Header(None),
) -> OrgNumbersOut:
    """Replace this org's full set of dedicated numbers — Plivo, Twilio, and
    WhatsApp alike (see channels/voice/org_numbers.py::
    replace_org_phone_numbers) — an org can have several per provider.
    `phone_numbers` omitted leaves the org's numbers untouched entirely;
    present (including `[]`) replaces the whole set in one shot, so the
    caller must resubmit every provider's numbers together, not just the
    ones it's changing.
    """
    record = await db.get(Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    if body.phone_numbers is not None:
        await replace_org_phone_numbers(db, record.id, body.phone_numbers)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409, detail="One of these numbers is already assigned to another org."
        )
    if body.phone_numbers is not None:
        fire_and_forget_register_org_plivo_numbers(org)
    result = await db.execute(
        select(Org).options(selectinload(Org.phone_numbers)).where(Org.id == org)
    )
    record = result.scalar_one()
    return OrgNumbersOut(
        phone_numbers=[
            OrgPhoneNumberOut.model_validate(n, from_attributes=True) for n in record.phone_numbers
        ],
    )


async def _claimant_names(db: DbDep, leads: Sequence[Lead]) -> dict[UUID, str]:
    """Batch-resolve claimed_by_account_user_id -> display name (full_name,
    falling back to email) for a set of leads, one query instead of N."""
    claimant_ids = {lead.claimed_by_account_user_id for lead in leads if lead.claimed_by_account_user_id}
    if not claimant_ids:
        return {}
    rows = (
        await db.execute(select(AccountUser).where(AccountUser.id.in_(claimant_ids)))
    ).scalars().all()
    return {row.id: row.full_name or row.email for row in rows}


def _lead_out_with_claimant(lead: Lead, claimant_names: dict[UUID, str]) -> LeadOut:
    out = LeadOut.model_validate(lead)
    if lead.claimed_by_account_user_id:
        out.claimed_by_name = claimant_names.get(lead.claimed_by_account_user_id)
    return out


@router.get("/human-support", dependencies=[Depends(require_feature("human_support"))])
async def get_human_support(
    db: DbDep,
    redis: RedisDep,
    scope_org_id: AnalyticsScopeDep,
    x_admin_token: str | None = Header(None),
    channel: str | None = Query(None, pattern="^(voice|whatsapp)$"),
) -> dict:
    """Return recent Human Support Lead rows plus the live human_handoff_queue,
    both scoped to the caller's own org unless they're the platform admin.
    The queue is a single Redis list with no per-org key, so it's filtered
    in Python on the `org_id` each entry carries (written by
    core/tools.py's transfer_to_human).
    """
    stmt = (
        select(Lead)
        .where(Lead.intent == "human_support")
        .order_by(Lead.created_at.desc())
        .limit(50)
    )
    if scope_org_id is not None:
        stmt = stmt.where(Lead.org_id == scope_org_id)
    if channel:
        stmt = stmt.where(Lead.channel == channel)
    lead_rows = (await db.execute(stmt)).scalars().all()
    claimant_names = await _claimant_names(db, lead_rows)
    recent_leads = [
        _lead_out_with_claimant(lead, claimant_names).model_dump(mode="json") for lead in lead_rows
    ]

    # LRANGE for inspection — non-destructive. Claiming (PATCH
    # /human-support/{lead_id}/claim, below) only applies to `recent_leads`
    # rows; a raw queue entry has no id to claim until transfer_to_human's
    # Lead write lands, which is the normal case since a Lead is written
    # whenever a user_id is available (see tools.py).
    raw_queue = await redis.lrange(HUMAN_HANDOFF_QUEUE, 0, -1)
    queue: list[object] = []
    for entry in raw_queue:
        # Entries are pushed as JSON by transfer_to_human; fall back to raw string
        # if a worker happens to push a plain string.
        try:
            parsed = json.loads(entry)
        except (TypeError, ValueError):
            parsed = entry
        if channel and isinstance(parsed, dict) and parsed.get("channel") != channel:
            continue
        if scope_org_id is not None:
            # A non-dict entry (plain-string fallback above) has no org to
            # check, so it can only be shown platform-wide.
            if not isinstance(parsed, dict) or parsed.get("org_id") != str(scope_org_id):
                continue
        queue.append(parsed)

    return {"recent_leads": recent_leads, "queue": queue}


@router.patch("/human-support/{lead_id}/claim", response_model=LeadOut, dependencies=[Depends(require_feature("human_support"))])
async def claim_human_support(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    current_user: CurrentUserDep,
    x_admin_token: str | None = Header(None),
) -> LeadOut:
    """A team member takes ownership of a Human Support request so others stop being
    alerted for it. First claim wins — a second attempt on an
    already-claimed lead is rejected (409) rather than silently
    reassigning it, so two people can't both think they own the handoff.
    """
    lead = await db.get(Lead, lead_id)
    if lead is None or lead.intent != "human_support":
        raise HTTPException(status_code=404, detail="Human Support request not found")
    if scope_org_id is not None and lead.org_id != scope_org_id:
        raise HTTPException(status_code=404, detail="Human Support request not found")

    if lead.claimed_by_account_user_id not in (None, current_user.id):
        claimant_names = await _claimant_names(db, [lead])
        claimant = claimant_names.get(lead.claimed_by_account_user_id, "another team member")
        raise HTTPException(status_code=409, detail=f"Already claimed by {claimant}")

    if lead.claimed_by_account_user_id is None:
        lead.claimed_by_account_user_id = current_user.id
        lead.claimed_at = datetime.now(UTC)
        await db.commit()
        await db.refresh(lead)

    return _lead_out_with_claimant(lead, {current_user.id: current_user.full_name or current_user.email})


async def _scoped_lead_or_404(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: UUID | None,
    org,
    session_payload,
) -> Lead:
    """Same visibility rules as update_lead: org-scoped, and a plain member
    only reaches leads they claimed."""
    lead = await db.get(Lead, lead_id)
    if lead is None or (scope_org_id is not None and lead.org_id != scope_org_id):
        raise HTTPException(status_code=404, detail="Lead not found")
    member_scope = _member_lead_scope(scope_org_id, org, session_payload)
    if member_scope is not None and lead.claimed_by_account_user_id != member_scope:
        raise HTTPException(status_code=404, detail="Lead not found")
    return lead


@router.get("/leads/{lead_id}/human-support", response_model=list[LeadOut], dependencies=[Depends(require_feature("human_support"))])
async def list_lead_human_support(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    session_payload: SessionPayloadDep,
    x_admin_token: str | None = Header(None),
) -> list[LeadOut]:
    """Every Human Support request raised for this lead's contact, newest
    first — the lead itself included when it is one. Since there's now only
    ever one Lead per (org_id, user_id) (see get_or_create_lead_for_user),
    this returns at most one row in practice — the lead itself if its
    intent is "human_support", otherwise empty. Kept as a query rather than
    just checking the lead in hand so a future contact-merge (matching by
    phone digits below) still surfaces it correctly."""
    lead = await _scoped_lead_or_404(lead_id, db, scope_org_id, org, session_payload)
    # One person can have several User rows ("+91…" vs "91…"), so match on the
    # phone's digits as well as the user_id.
    same_contact = [Lead.user_id == lead.user_id]
    digits = re.sub(r"\D", "", lead.phone or "")
    if digits:
        same_contact.append(func.replace(Lead.phone, "+", "") == digits)
    rows = (
        (
            await db.execute(
                select(Lead)
                .where(
                    Lead.org_id == lead.org_id,
                    Lead.intent == "human_support",
                    or_(*same_contact),
                )
                .order_by(Lead.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    claimant_names = await _claimant_names(db, rows)
    return [_lead_out_with_claimant(row, claimant_names) for row in rows]


@router.post("/leads/{lead_id}/human-support", response_model=LeadOut, dependencies=[Depends(require_feature("human_support"))])
async def request_human_support(
    lead_id: UUID,
    db: DbDep,
    scope_org_id: AnalyticsScopeDep,
    org: CurrentOrgDep,
    session_payload: SessionPayloadDep,
    current_user: CurrentUserDep,
    x_admin_token: str | None = Header(None),
) -> LeadOut:
    """Connect any lead to a human from the Lead page: flag it as Human
    Support and claim it for the caller (first claim wins, like
    claim_human_support). Lets a team member take over a lead the AI never
    escalated on its own."""
    lead = await _scoped_lead_or_404(lead_id, db, scope_org_id, org, session_payload)

    if lead.claimed_by_account_user_id not in (None, current_user.id):
        claimant_names = await _claimant_names(db, [lead])
        claimant = claimant_names.get(lead.claimed_by_account_user_id, "another team member")
        raise HTTPException(status_code=409, detail=f"Already claimed by {claimant}")

    lead.intent = "human_support"
    if lead.claimed_by_account_user_id is None:
        lead.claimed_by_account_user_id = current_user.id
        lead.claimed_at = datetime.now(UTC)
    await db.commit()
    await db.refresh(lead)
    return _lead_out_with_claimant(lead, {current_user.id: current_user.full_name or current_user.email})


# ---------------------------------------------------------------------------
# §3.6 — Day 2 control-plane endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/outbound/whatsapp",
    response_model=OutboundWhatsappOut,
    dependencies=[Depends(require_feature("whatsapp"))],
)
@limiter.limit("30/minute")
async def outbound_whatsapp(
    request: Request,
    payload: OutboundWhatsappIn,
    db: DbDep,
    org: RequestOrgDep,
    claimant_account_user_id: RequestAccountUserDep,
    x_admin_token: str | None = Header(None),
) -> OutboundWhatsappOut:
    """Send an outbound WhatsApp message and persist the assistant turn.

    Find-or-create the user + open conversation, persist a ``Message`` row,
    then (when ``meta_access_token`` is configured) hand the body to
    ``wa_client.send_text``. When the token is unset we keep the stub
    behaviour — useful for local development without Meta credentials.
    """
    org_id = org
    await enforce_plan_limit(db, org_id, "whatsapp_messages")
    payload.phone = normalize_phone(payload.phone, await _org_country_code(db, org_id))

    # Find or create the recipient user under the default org.
    user = await find_user_by_phone(db, org_id, payload.phone)
    if user is None:
        user = User(org_id=org_id, phone=payload.phone)
        db.add(user)
        await db.flush()

    # Whoever's messaging this customer takes ownership of their lead — shows
    # up in a member's scoped Conversations list, and attributes the touch to
    # them (admin included) in the Conversations table's Staff column.
    await _claim_customer_lead_for_member(
        db, org_id, user, claimant_account_user_id, channel="whatsapp"
    )

    # Find an open WhatsApp conversation for this user, otherwise open a new one.
    if unified_whatsapp_enabled():
        conversation = await get_or_create_whatsapp_conversation(db, org_id, user.id)
    else:
        conv_stmt = (
            select(Conversation)
            .where(
                Conversation.org_id == org_id,
                Conversation.user_id == user.id,
                Conversation.channel == "whatsapp",
                Conversation.ended_at.is_(None),
            )
            .order_by(Conversation.started_at.desc())
            .limit(1)
        )
        conversation = (await db.execute(conv_stmt)).scalar_one_or_none()
        if conversation is None:
            conversation = Conversation(org_id=org_id, user_id=user.id, channel="whatsapp")
            db.add(conversation)
            await db.flush()

    # What we record in history: the literal text, or a marker for templates.
    if payload.template_name:
        recorded_template = (
            await db.execute(
                select(WhatsAppTemplate).where(
                    WhatsAppTemplate.org_id == org_id,
                    WhatsAppTemplate.name == payload.template_name,
                )
            )
        ).scalars().first()
        body_for_record = render_template_message(
            recorded_template,
            payload.template_name,
            payload.template_params,
            payload.template_header_params,
        )
    else:
        body_for_record = payload.text or ""
    message = Message(
        org_id=org_id,
        conversation_id=conversation.id,
        user_id=user.id,
        role="assistant",
        content=body_for_record,
        channel="whatsapp",
    )
    db.add(message)
    await db.commit()

    # Stub response when this org hasn't configured its own Meta WhatsApp
    # App — no platform-wide fallback account to send through instead.
    org_record = await db.get(Org, org_id)
    meta_creds = resolve_meta_credentials(org_record)
    if meta_creds is None:
        logger.warning(
            "outbound_whatsapp_not_configured",
            phone=payload.phone,
            org_id=str(org_id),
            reason="skipping_real_send",
        )
        return OutboundWhatsappOut(status="queued", phone=payload.phone, text=body_for_record)

    # Real send. A template is the ONLY way to reach a user OUTSIDE the 24-hour
    # customer-service window (free-form text raises Meta error 131047); inside
    # the window, plain text is fine. The caller chooses by supplying
    # template_name (template) or text (free-form) — enforced by the schema.
    # Send from the caller's chosen dedicated WhatsApp number, else this
    # org's default one (see channels/voice/org_numbers.py::
    # get_default_whatsapp_number_id), else the platform default.
    phone_number_id = None
    if payload.phone_number_id:
        chosen_number = await db.get(OrgPhoneNumber, payload.phone_number_id)
        if (
            chosen_number is None
            or chosen_number.org_id != org_id
            or chosen_number.provider != "whatsapp"
        ):
            raise HTTPException(status_code=400, detail="Invalid WhatsApp number")
        phone_number_id = chosen_number.phone_number
    else:
        phone_number_id = await get_default_whatsapp_number_id(db, org_id)

    try:
        if payload.template_name:
            # Look up the local template row (if any) so we know its header
            # format — a media header (IMAGE/VIDEO/DOCUMENT) is itself the
            # parameter (no {{1}}), and Meta rejects the send outright
            # ("Format mismatch, expected IMAGE, received UNKNOWN") if it's
            # missing or sent as plain text.
            template_row = (
                await db.execute(
                    select(WhatsAppTemplate).where(
                        WhatsAppTemplate.org_id == org_id,
                        WhatsAppTemplate.name == payload.template_name,
                    )
                )
            ).scalars().first()
            header_type = template_row.header_type if template_row else None

            header_params = payload.template_header_params
            if (
                header_type
                and header_type.upper() in {"IMAGE", "VIDEO", "DOCUMENT"}
                and header_params
                and header_params[0]
                and not header_params[0].lower().startswith("http")
            ):
                # Treat a non-URL value as the name of a saved WhatsApp file,
                # same convention as the send_whatsapp_template agent tool.
                asset = await resolve_asset(db, org_id, header_params[0])
                if isinstance(asset, WhatsAppAsset):
                    header_params = [asset_public_url(asset)]

            graph_response = await wa_client.send_template(
                meta_creds.access_token,
                payload.phone,
                template_name=payload.template_name,
                language_code=payload.template_lang,
                body_params=payload.template_params,
                header_params=header_params,
                header_type=header_type,
                button_params=[b.model_dump() for b in payload.template_button_params]
                if payload.template_button_params
                else None,
                phone_number_id=phone_number_id,
            )
        else:
            # text is guaranteed non-None here by OutboundWhatsappIn's validator.
            graph_response = await wa_client.send_text(
                meta_creds.access_token, payload.phone, payload.text or "", phone_number_id=phone_number_id
            )
    except httpx.HTTPError as exc:
        meta_error = wa_client._meta_error_detail(exc)
        logger.exception(
            "outbound_whatsapp_send_failed",
            phone=payload.phone,
            error=str(exc),
            meta_error=meta_error,
        )
        # Surface Meta's actual reason (unapproved/renamed template, language
        # mismatch, expired token, 24h-window violation, ...) instead of a
        # bare "WhatsApp send failed" that gives the admin nothing to act on -
        # and translate it into something actionable, not just Meta's own
        # cryptic wording.
        detail = wa_client.friendly_error_message(meta_error)
        raise HTTPException(status_code=502, detail=detail) from exc

    await record_whatsapp_sent(org_id, source="outbound_whatsapp", response=graph_response)

    wa_message_id: str | None = None
    messages_block = graph_response.get("messages")
    if isinstance(messages_block, list) and messages_block:
        first = messages_block[0]
        if isinstance(first, dict):
            raw_id = first.get("id")
            if isinstance(raw_id, str):
                wa_message_id = raw_id

    logger.info(
        "outbound_whatsapp_sent",
        phone=payload.phone,
        wa_message_id=wa_message_id,
    )
    return OutboundWhatsappOut(
        status="sent",
        phone=payload.phone,
        text=body_for_record,
        wa_message_id=wa_message_id,
    )


# ---------------------------------------------------------------------------
# §4.7 — Day 3 control-plane endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/outbound/call",
    response_model=OutboundCallOut,
    dependencies=[Depends(require_feature("calling"))],
)
@limiter.limit("10/minute")
async def outbound_call(
    request: Request,
    payload: OutboundCallIn,
    db: DbDep,
    org: RequestOrgDep,
    redis: RedisDep,
    claimant_account_user_id: RequestAccountUserDep,
    x_admin_token: str | None = Header(None),
) -> OutboundCallOut:
    """Place an outbound voice call via Plivo.

    Local-dev fallback: when Plivo credentials + a from-number are not all
    configured, return a STUB response (same convention as
    ``outbound_whatsapp`` skipping the real send when ``meta_access_token`` is
    unset). The moment ``PLIVO_AUTH_ID`` / ``PLIVO_AUTH_TOKEN`` /
    ``PLIVO_PHONE_NUMBER`` are set, real calls go out automatically.

    When Plivo answers it fetches ``{PUBLIC_BASE_URL}/voice/answer`` — see
    ``channels/voice/webhook.py`` — which currently speaks a test message.
    """
    org_id = org
    await enforce_plan_limit(db, org_id, "call_minutes")
    payload.to_phone = normalize_phone(payload.to_phone, await _org_country_code(db, org_id))

    # Refused BEFORE anything is written: a number outside the allowlist must not even create a
    # lead, and a voice the provider rejects would connect a call in which the agent can never
    # speak.
    try:
        pilot.check_number_allowed(payload.to_phone, what="call")
    except pilot.PilotBlocked as exc:
        raise HTTPException(
            status_code=403, detail="That number is not on the allowlist; no call was placed."
        ) from exc
    if settings.voice_preflight_voice_check and settings.voice_tts_provider == "elevenlabs":
        org_for_voice = await db.get(Org, org_id)
        refusal = await elevenlabs_client.preflight_error(
            org_for_voice.voice_profile if org_for_voice else None
        )
        if refusal:
            raise HTTPException(status_code=503, detail=refusal)

    # Whoever's calling this customer takes ownership of their lead — shows up
    # in a member's scoped Conversations list, and attributes the call to them
    # (admin included) in the Conversations table's Staff column. The voice
    # conversation itself is created later by the realtime bridge, keyed on
    # the same org_id + phone.
    customer = await _get_or_create_user_by_phone(db, org_id, payload.to_phone)
    await _claim_customer_lead_for_member(
        db, org_id, customer, claimant_account_user_id, channel="voice"
    )
    await db.commit()

    org_record = await db.get(Org, org_id)
    plivo_creds = resolve_plivo_credentials(org_record)
    twilio_creds = resolve_twilio_credentials(org_record)

    if not voice_failover.is_configured(plivo_creds, twilio_creds):
        logger.warning(
            "outbound_call_not_configured",
            to=payload.to_phone,
            org_id=str(org_id),
            reason="skipping_real_call",
        )
        return OutboundCallOut(call_sid=f"STUB-{uuid4()}", status="stub")

    # Dial from this org's own dedicated numbers per provider, round-robining
    # across all of them when it has more than one (see
    # channels/voice/org_numbers.py::get_rotating_numbers). No platform
    # default — a provider this org has no number for is simply skipped.
    plivo_from, twilio_from = await get_rotating_numbers(db, redis, org_id)

    # org_id travels on the answer_url so the realtime bridge attributes this
    # call's usage to the org that actually placed it (see
    # channels/voice/webhook.py / realtime_bridge.py) rather than the
    # platform default — this is the one call site with no campaign context
    # to resolve org from instead.
    answer_url = f"{settings.public_base_url.rstrip('/')}/voice/answer?org_id={org_id}"
    # An explicit per-call choice on the dial form wins; otherwise fall back
    # to the org's persisted preference (PUT /admin/settings/calling), then
    # to failover.py's own automatic ordering if neither is set.
    preferred_provider = payload.provider or (org_record.preferred_voice_provider if org_record else None)

    # Phase 7 — route through provider factory.
    # ELEVENLABS_AGENTS_ENABLED=false (default) → identical behaviour to before.
    from apps.api.channels.voice.providers.factory import (  # noqa: PLC0415
        VoiceProviderNotConfigured,
        get_provider_for_org,
    )

    provider_impl = get_provider_for_org(
        org_record,
        plivo_creds,
        twilio_creds,
        plivo_from_number=plivo_from,
        twilio_from_number=twilio_from,
        preferred_provider=preferred_provider,
    )

    try:
        call_result = await provider_impl.initiate_call(
            to_e164=payload.to_phone,
            answer_url=answer_url,
            org_id=org_id,
            hangup_url=pilot.outbound_hangup_url(),
        )
    except httpx.HTTPError as exc:
        logger.exception("outbound_call_failed", to=payload.to_phone, error=str(exc))
        raise HTTPException(status_code=502, detail="Outbound call failed") from exc
    except voice_capacity.CapacityReached as exc:
        raise HTTPException(status_code=503, detail="The voice server is at its call limit; try again shortly") from exc
    except VoiceProviderNotConfigured as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        logger.warning("outbound_call_not_configured", to=payload.to_phone, error=str(exc))
        raise HTTPException(status_code=502, detail="Outbound call failed") from exc

    call_sid = call_result.call_id or str(uuid4())
    # Warm up OpenAI Realtime for the ring duration.
    # Skipped for ElevenLabs Agents — it owns the AI side.
    if call_result.provider == "openai_realtime" and call_result.call_id:
        start_precall_connect(call_result.call_id, None, org_id, remote_number=payload.to_phone)
    return OutboundCallOut(call_sid=call_sid, status="queued")


# ---------------------------------------------------------------------------
# §5.6 — Day 4 control-plane endpoints (kill switch)
# ---------------------------------------------------------------------------


@router.post("/kill-switch", response_model=KillSwitchOut)
async def set_kill_switch(
    payload: KillSwitchIn,
    redis: RedisDep,
    x_admin_token: str | None = Header(None),
) -> KillSwitchOut:
    """Engage or release the global kill switch."""
    if payload.enabled:
        await redis.set(KILL_SWITCH_KEY, "1")
    else:
        await redis.delete(KILL_SWITCH_KEY)
    return KillSwitchOut(enabled=payload.enabled)


@router.get("/kill-switch", response_model=KillSwitchOut)
async def get_kill_switch(
    redis: RedisDep,
    x_admin_token: str | None = Header(None),
) -> KillSwitchOut:
    """Return current kill-switch state for the frontend banner."""
    value = await redis.get(KILL_SWITCH_KEY)
    return KillSwitchOut(enabled=value is not None)


# ---------------------------------------------------------------------------
# Phase 6 — ElevenLabs Agents voice agent CRUD
# ELEVENLABS_AGENTS_ENABLED=false → these endpoints still work (read/write the
# DB rows) but initiate_call continues using the existing Plivo/Twilio pipeline.
# ---------------------------------------------------------------------------

class VoiceAgentOut(BaseModel):
    id: str
    name: str
    provider: str
    external_agent_id: str | None
    voice_id: str | None
    language: str
    first_message: str | None
    status: str
    sync_status: str
    last_synced_at: str | None
    script_id: str | None
    org_voice_provider: str  # Org.voice_agent_provider for this org


class VoiceAgentCreateIn(BaseModel):
    name: str
    voice_id: str | None = None
    language: str = "hi"
    first_message: str | None = None
    script_id: str | None = None


class VoiceAgentUpdateIn(BaseModel):
    name: str | None = None
    voice_id: str | None = None
    language: str | None = None
    first_message: str | None = None
    script_id: str | None = None
    status: str | None = None


class OrgVoiceProviderIn(BaseModel):
    voice_agent_provider: str  # "openai_realtime" | "elevenlabs_agents"


@router.get("/voice-agents", response_model=list[VoiceAgentOut])
async def list_voice_agents(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> list[VoiceAgentOut]:
    """List this org's ElevenLabs voice agents."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can manage voice agents")
    from sqlalchemy import select as _select

    from apps.api.db.models.org import Org as _Org

    org_record = await db.get(_Org, org)
    org_provider = org_record.voice_agent_provider if org_record else "openai_realtime"

    try:
        from apps.api.db.models.voice_agent import VoiceAgent  # added in Phase 2 migration

        rows = (
            await db.execute(_select(VoiceAgent).where(VoiceAgent.org_id == org).order_by(VoiceAgent.created_at))
        ).scalars().all()
        return [
            VoiceAgentOut(
                id=str(r.id),
                name=r.name,
                provider=r.provider,
                external_agent_id=r.external_agent_id,
                voice_id=r.voice_id,
                language=r.language,
                first_message=r.first_message,
                status=r.status,
                sync_status=r.sync_status,
                last_synced_at=r.last_synced_at.isoformat() if r.last_synced_at else None,
                script_id=str(r.script_id) if r.script_id else None,
                org_voice_provider=org_provider,
            )
            for r in rows
        ]
    except Exception:  # noqa: BLE001 — model may not exist yet if migration hasn't run
        return []


@router.post("/voice-agents", response_model=VoiceAgentOut)
async def create_voice_agent(
    body: VoiceAgentCreateIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceAgentOut:
    """Create a new ElevenLabs voice agent for this org."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can manage voice agents")
    from apps.api.db.models.voice_agent import VoiceAgent
    from apps.api.db.models.org import Org as _Org

    org_record = await db.get(_Org, org)
    org_provider = org_record.voice_agent_provider if org_record else "openai_realtime"

    agent = VoiceAgent(
        org_id=org,
        name=body.name,
        voice_id=body.voice_id,
        language=body.language,
        first_message=body.first_message,
        script_id=UUID(body.script_id) if body.script_id else None,
    )
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return VoiceAgentOut(
        id=str(agent.id),
        name=agent.name,
        provider=agent.provider,
        external_agent_id=agent.external_agent_id,
        voice_id=agent.voice_id,
        language=agent.language,
        first_message=agent.first_message,
        status=agent.status,
        sync_status=agent.sync_status,
        last_synced_at=agent.last_synced_at.isoformat() if agent.last_synced_at else None,
        script_id=str(agent.script_id) if agent.script_id else None,
        org_voice_provider=org_provider,
    )


@router.patch("/voice-agents/{agent_id}", response_model=VoiceAgentOut)
async def update_voice_agent(
    agent_id: str,
    body: VoiceAgentUpdateIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceAgentOut:
    """Update an existing voice agent's config."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can manage voice agents")
    from apps.api.db.models.voice_agent import VoiceAgent
    from apps.api.db.models.org import Org as _Org

    agent = await db.get(VoiceAgent, UUID(agent_id))
    if agent is None or agent.org_id != org:
        raise HTTPException(status_code=404, detail="Agent not found")

    if body.name is not None:
        agent.name = body.name
    if body.voice_id is not None:
        agent.voice_id = body.voice_id
    if body.language is not None:
        agent.language = body.language
    if body.first_message is not None:
        agent.first_message = body.first_message
    if body.script_id is not None:
        agent.script_id = UUID(body.script_id)
    if body.status is not None:
        agent.status = body.status

    agent.sync_status = "pending"  # mark as needing re-sync
    await db.commit()
    await db.refresh(agent)

    org_record = await db.get(_Org, org)
    org_provider = org_record.voice_agent_provider if org_record else "openai_realtime"

    return VoiceAgentOut(
        id=str(agent.id),
        name=agent.name,
        provider=agent.provider,
        external_agent_id=agent.external_agent_id,
        voice_id=agent.voice_id,
        language=agent.language,
        first_message=agent.first_message,
        status=agent.status,
        sync_status=agent.sync_status,
        last_synced_at=agent.last_synced_at.isoformat() if agent.last_synced_at else None,
        script_id=str(agent.script_id) if agent.script_id else None,
        org_voice_provider=org_provider,
    )


@router.post("/voice-agents/{agent_id}/sync", response_model=VoiceAgentOut)
async def sync_voice_agent(
    agent_id: str,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceAgentOut:
    """Push the latest config to ElevenLabs. Creates the remote agent if it doesn't exist yet."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can manage voice agents")
    from datetime import UTC, datetime

    from apps.api.channels.voice.providers.elevenlabs import client as el_client
    from apps.api.channels.voice.providers.elevenlabs.agent_manager import sync_agent
    from apps.api.channels.voice.providers.elevenlabs.tool_registry import (
        tool_token as elevenlabs_tool_token,
    )
    from apps.api.channels.voice.providers.elevenlabs.provider import (
        resolve_api_key as resolve_elevenlabs_api_key,
    )
    from apps.api.db.models.org import Org as _Org
    from apps.api.db.models.script import Script
    from apps.api.db.models.voice_agent import VoiceAgent

    agent = await db.get(VoiceAgent, UUID(agent_id))
    if agent is None or agent.org_id != org:
        raise HTTPException(status_code=404, detail="Agent not found")

    org_record = await db.get(_Org, org)
    if org_record is None:
        raise HTTPException(status_code=404, detail="Org not found")

    api_key = resolve_elevenlabs_api_key(org_record)
    if not api_key:
        raise HTTPException(status_code=503, detail="ElevenLabs API key not configured")
    if not settings.elevenlabs_agents_tool_secret:
        raise HTTPException(status_code=503, detail="ELEVENLABS_AGENTS_TOOL_SECRET not configured")

    # The agent's own script, else the org's default: the stored prompt is what a call
    # falls back to if it can't send its own instructions.
    from apps.api.channels.voice.providers.elevenlabs.onboarding import default_voice_script

    script = await db.get(Script, agent.script_id) if agent.script_id else None
    script = script or await default_voice_script(db, org)
    script_text = script.content if script else ""

    tool_webhook_base = f"{settings.public_base_url.rstrip('/')}/webhooks/elevenlabs/tools"

    try:
        external_id = await sync_agent(
            api_key=api_key,
            external_agent_id=agent.external_agent_id,
            name=agent.name,
            system_prompt=script_text,
            first_message=agent.first_message,
            voice_id=agent.voice_id,
            language=agent.language,
            tool_webhook_base_url=tool_webhook_base,
            tool_token=elevenlabs_tool_token(org_record.id),
            audio_format="ulaw_8000" if org_record.elevenlabs_telephony == "plivo_stream" else None,
        )
    except Exception as exc:  # noqa: BLE001
        agent.sync_status = "failed"
        await db.commit()
        raise HTTPException(status_code=502, detail=f"ElevenLabs sync failed: {exc}") from exc

    agent.external_agent_id = external_id
    agent.sync_status = "synced"
    agent.last_synced_at = datetime.now(UTC)

    # Keep Org.elevenlabs_agent_id up to date (shortcut for the provider).
    org_record.elevenlabs_agent_id = external_id

    await db.commit()
    await db.refresh(agent)

    # Point the org's ElevenLabs number at this agent so inbound calls reach it.
    # Best-effort: the sync itself already succeeded.
    if org_record.elevenlabs_phone_number_id:
        try:
            await el_client.assign_phone_number_agent(
                api_key, org_record.elevenlabs_phone_number_id, external_id
            )
        except httpx.HTTPError:
            logger.warning(
                "elevenlabs_phone_number_assign_failed",
                org_id=str(org),
                phone_number_id=org_record.elevenlabs_phone_number_id,
            )

    org_provider = org_record.voice_agent_provider
    return VoiceAgentOut(
        id=str(agent.id),
        name=agent.name,
        provider=agent.provider,
        external_agent_id=agent.external_agent_id,
        voice_id=agent.voice_id,
        language=agent.language,
        first_message=agent.first_message,
        status=agent.status,
        sync_status=agent.sync_status,
        last_synced_at=agent.last_synced_at.isoformat() if agent.last_synced_at else None,
        script_id=str(agent.script_id) if agent.script_id else None,
        org_voice_provider=org_provider,
    )


class VoiceAgentTestCallIn(BaseModel):
    to_phone: str


class VoiceAgentTestCallOut(BaseModel):
    status: str  # "queued"
    conversation_id: str | None  # ElevenLabs conversation_id — the post-call webhook's key
    call_sid: str | None


@router.post(
    "/voice-agents/{agent_id}/test-call",
    response_model=VoiceAgentTestCallOut,
    dependencies=[Depends(require_feature("calling"))],
)
@limiter.limit("5/minute")
async def test_call_voice_agent(
    request: Request,
    agent_id: str,
    payload: VoiceAgentTestCallIn,
    db: DbDep,
    org: RequestOrgDep,
    redis: RedisDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> VoiceAgentTestCallOut:
    """Place one call with THIS agent, before the org is switched to ElevenLabs.

    Uses the agent's own synced ElevenLabs agent (not necessarily the org
    default) and the org's calling number. Same guards as a normal outbound
    call (calling feature, plan minutes, pilot allowlist, rate limit); refused
    while the global ELEVENLABS_AGENTS_ENABLED kill switch is off. The
    transcript arrives through the post-call webhook like any other call.
    """
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can manage voice agents")
    if not settings.elevenlabs_agents_enabled:
        raise HTTPException(status_code=503, detail="ElevenLabs Agents is turned off (ELEVENLABS_AGENTS_ENABLED=false)")

    from apps.api.channels.voice.providers.elevenlabs.provider import ElevenLabsAgentsProvider
    from apps.api.db.models.voice_agent import VoiceAgent

    try:
        agent_uuid = UUID(agent_id)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Agent not found") from exc
    agent = await db.get(VoiceAgent, agent_uuid)
    if agent is None or agent.org_id != org:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent.external_agent_id or agent.sync_status != "synced":
        raise HTTPException(status_code=409, detail="Sync this agent to ElevenLabs before test-calling it")

    await enforce_plan_limit(db, org, "call_minutes")
    country_code = await _org_country_code(db, org)
    to_phone = normalize_phone(payload.to_phone, country_code)
    problem = phone_problem(to_phone, country_code)
    if problem:
        raise HTTPException(
            status_code=422,
            detail=f"That doesn't look like a valid phone number ({problem['digits_heard']} digits).",
        )
    try:
        pilot.check_number_allowed(to_phone, what="call")
    except pilot.PilotBlocked as exc:
        raise HTTPException(
            status_code=403, detail="That number is not on the allowlist; no call was placed."
        ) from exc

    org_record = await db.get(Org, org)
    if org_record.elevenlabs_telephony == "plivo_stream":
        return await _test_call_via_plivo_stream(db, redis, org, org_record, agent, to_phone)

    provider = ElevenLabsAgentsProvider(org=org_record, agent_id=agent.external_agent_id)
    missing = provider.missing_configuration()
    if missing:
        raise HTTPException(
            status_code=503, detail="ElevenLabs Agents is not set up: missing " + ", ".join(missing)
        )

    try:
        result = await provider.initiate_call(to_e164=to_phone, answer_url="", org_id=org)
    except httpx.HTTPError as exc:
        logger.warning("voice_agent_test_call_failed", org_id=str(org), error_type=type(exc).__name__)
        raise HTTPException(status_code=502, detail="ElevenLabs could not place the call") from exc
    except RuntimeError as exc:  # ElevenLabs answered success:false
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    logger.info(
        "voice_agent_test_call_placed",
        org_id=str(org),
        voice_agent_id=agent_id,
        conversation_id=result.call_id,
    )
    return VoiceAgentTestCallOut(
        status="queued",
        conversation_id=result.call_id or None,
        call_sid=(result.raw or {}).get("call_sid"),
    )


async def _test_call_via_plivo_stream(
    db: AsyncSession, redis: RedisDep, org: UUID, org_record: Org, agent: object, to_phone: str
) -> VoiceAgentTestCallOut:
    """Test call for Plivo-via-Veerox: dial with Plivo; the answer URL names this
    agent, so /voice/answer streams the call to the ElevenLabs bridge even
    while the org itself is still on OpenAI."""
    from apps.api.channels.voice.providers.elevenlabs import stream_bridge  # noqa: PLC0415

    missing = []
    plivo_creds = resolve_plivo_credentials(org_record)
    if not voice_failover.is_configured(plivo_creds, None):
        missing.append("Plivo credentials")
    if not settings.elevenlabs_agents_tool_secret:
        missing.append("ELEVENLABS_AGENTS_TOOL_SECRET")
    plivo_from, _ = await get_rotating_numbers(db, redis, org)
    if not plivo_from:
        missing.append("Plivo number")
    if missing:
        raise HTTPException(
            status_code=503, detail="ElevenLabs Agents is not set up: missing " + ", ".join(missing)
        )
    try:
        result, _provider = await voice_failover.initiate_call(
            plivo_creds,
            None,
            to_phone,
            stream_bridge.answer_url(org, test_agent=agent.external_agent_id),
            plivo_from_number=plivo_from,
            preferred_provider="plivo",
        )
    except httpx.HTTPError as exc:
        logger.warning("voice_agent_test_call_failed", org_id=str(org), error_type=type(exc).__name__)
        raise HTTPException(status_code=502, detail="Plivo could not place the call") from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    call_id = result.get("request_uuid") or ""
    if isinstance(call_id, list):
        call_id = call_id[0] if call_id else ""
    logger.info("voice_agent_test_call_placed", org_id=str(org), telephony="plivo_stream", call_id=call_id)
    return VoiceAgentTestCallOut(status="queued", conversation_id=None, call_sid=str(call_id) or None)


@router.put(
    "/settings/voice-provider",
    response_model=dict,
    # Pilot rule: only the platform operator switches an org's voice engine.
    dependencies=[Depends(verify_platform_admin)],
)
async def set_voice_provider(
    body: OrgVoiceProviderIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> dict:
    """Switch this org between openai_realtime and elevenlabs_agents (platform admin only)."""
    from apps.api.db.models.org import Org as _Org

    allowed = {"openai_realtime", "elevenlabs_agents"}
    if body.voice_agent_provider not in allowed:
        raise HTTPException(status_code=422, detail=f"voice_agent_provider must be one of {allowed}")

    record = await db.get(_Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    record.voice_agent_provider = body.voice_agent_provider
    await db.commit()
    return {"voice_agent_provider": body.voice_agent_provider}


class ElevenLabsPhoneNumberOut(BaseModel):
    phone_number_id: str
    phone_number: str
    label: str
    provider: str  # "twilio" | "sip_trunk" | "exotel"
    assigned_agent_id: str | None
    selected: bool


class ElevenLabsNumberSettingsOut(BaseModel):
    configured: bool  # an ElevenLabs API key is available for this org
    phone_number_id: str | None  # the org's own selection (NULL = platform default, if any)
    telephony: str | None
    platform_default_phone_number_id: str | None
    numbers: list[ElevenLabsPhoneNumberOut]
    error: str | None = None


class ElevenLabsNumberIn(BaseModel):
    phone_number_id: str | None = None  # None clears the org's selection
    # "plivo_stream": use the org's own Plivo numbers through Veerox (no ElevenLabs number).
    telephony: str | None = None


# Telephony types ElevenLabs can place outbound agent calls through.
_ELEVENLABS_OUTBOUND_TELEPHONY = {"twilio", "sip_trunk"}


def _elevenlabs_error_message(exc: httpx.HTTPError, status: int | None) -> str:
    """Actionable text for the dashboard instead of a bare 'could not load'."""
    if status in (401, 403):
        return (
            f"ElevenLabs rejected the API key (HTTP {status}). Check ELEVENLABS_AGENTS_API_KEY on the "
            "server: it must be a valid key with ElevenLabs Agents access, without quotes or spaces."
        )
    if status is not None:
        return f"ElevenLabs returned HTTP {status} while loading numbers{_elevenlabs_reason(exc)}."
    return f"Could not reach ElevenLabs ({type(exc).__name__})."


def _elevenlabs_reason(exc: httpx.HTTPError) -> str:
    """ElevenLabs' own error text (``{"detail": {"message": ...}}`` or ``{"detail": "..."}``), short."""
    response = getattr(exc, "response", None)
    if response is None:
        return ""
    try:
        detail = response.json().get("detail")
    except Exception:  # noqa: BLE001
        return ""
    if isinstance(detail, dict):
        detail = detail.get("message") or detail.get("status")
    elif isinstance(detail, list) and detail:
        detail = (detail[0] or {}).get("msg") if isinstance(detail[0], dict) else detail[0]
    text = str(detail or "").strip()
    return f": {text[:200]}" if text else ""


async def _elevenlabs_number_settings(db: AsyncSession, org: UUID) -> ElevenLabsNumberSettingsOut:
    from apps.api.channels.voice.providers.elevenlabs import client as el_client
    from apps.api.channels.voice.providers.elevenlabs.provider import (
        resolve_api_key as resolve_elevenlabs_api_key,
    )
    from apps.api.db.models.org import Org as _Org

    record = await db.get(_Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")
    selected_id = record.elevenlabs_phone_number_id
    out = ElevenLabsNumberSettingsOut(
        configured=False,
        phone_number_id=selected_id,
        telephony=record.elevenlabs_telephony,
        platform_default_phone_number_id=settings.elevenlabs_agents_phone_number_id,
        numbers=[],
    )
    api_key = resolve_elevenlabs_api_key(record)
    if not api_key:
        return out
    out.configured = True
    try:
        numbers = await el_client.list_phone_numbers(api_key)
    except httpx.HTTPError as exc:
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        logger.warning(
            "elevenlabs_list_phone_numbers_failed",
            org_id=str(org),
            error_type=type(exc).__name__,
            status=status,
        )
        out.error = _elevenlabs_error_message(exc, status)
        return out
    effective_id = None if record.elevenlabs_telephony == "plivo_stream" else (
        selected_id or settings.elevenlabs_agents_phone_number_id
    )
    out.numbers = [
        ElevenLabsPhoneNumberOut(**n, selected=n["phone_number_id"] == effective_id) for n in numbers
    ]
    return out


@router.get("/settings/elevenlabs-number", response_model=ElevenLabsNumberSettingsOut)
async def get_elevenlabs_number(
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> ElevenLabsNumberSettingsOut:
    """The org's ElevenLabs number plus every number imported in the ElevenLabs workspace."""
    if member_scope is not None:
        raise HTTPException(status_code=403, detail="Only org admins can manage voice agents")
    return await _elevenlabs_number_settings(db, org)


@router.put(
    "/settings/elevenlabs-number",
    response_model=ElevenLabsNumberSettingsOut,
    # Numbers live in the platform's ElevenLabs workspace: platform admin only.
    dependencies=[Depends(verify_platform_admin)],
)
async def set_elevenlabs_number(
    body: ElevenLabsNumberIn,
    db: DbDep,
    org: RequestOrgDep,
    member_scope: MemberScopeDep,
    x_admin_token: str | None = Header(None),
) -> ElevenLabsNumberSettingsOut:
    """Pick which imported ElevenLabs number this org's agent dials from and answers on.

    Platform admin only. Validates the number exists in the ElevenLabs
    workspace, refuses a number another org already uses (inbound calls can
    only reach one agent), stores its telephony type, and assigns the org's
    synced agent to it.
    """
    from sqlalchemy import select as _select

    from apps.api.channels.voice.providers.elevenlabs import client as el_client
    from apps.api.channels.voice.providers.elevenlabs.provider import (
        resolve_api_key as resolve_elevenlabs_api_key,
    )
    from apps.api.db.models.org import Org as _Org

    record = await db.get(_Org, org)
    if record is None:
        raise HTTPException(status_code=404, detail="Org not found")

    if body.telephony == "plivo_stream":
        from apps.api.core.org_credentials import resolve_plivo_credentials as _resolve_plivo  # noqa: PLC0415

        if _resolve_plivo(record) is None:
            raise HTTPException(status_code=422, detail="This organization has no Plivo credentials configured")
        record.elevenlabs_phone_number_id = None
        record.elevenlabs_telephony = "plivo_stream"
        await db.commit()
        return await _elevenlabs_number_settings(db, org)
    if body.telephony not in (None, "twilio", "sip_trunk"):
        raise HTTPException(status_code=422, detail="telephony must be plivo_stream, or omitted")

    phone_number_id = (body.phone_number_id or "").strip() or None
    if phone_number_id is None:
        record.elevenlabs_phone_number_id = None
        record.elevenlabs_telephony = None
        await db.commit()
        return await _elevenlabs_number_settings(db, org)

    api_key = resolve_elevenlabs_api_key(record)
    if not api_key:
        raise HTTPException(status_code=503, detail="ElevenLabs API key not configured")

    clash = (
        await db.execute(
            _select(_Org.id).where(_Org.elevenlabs_phone_number_id == phone_number_id, _Org.id != org).limit(1)
        )
    ).scalar_one_or_none()
    if clash is not None:
        raise HTTPException(status_code=409, detail="This number is already used by another organization")

    try:
        number = await el_client.get_phone_number(api_key, phone_number_id)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="Could not reach ElevenLabs") from exc
    if number is None:
        raise HTTPException(status_code=404, detail="Number not found in the ElevenLabs workspace")
    if number["provider"] not in _ELEVENLABS_OUTBOUND_TELEPHONY:
        raise HTTPException(
            status_code=422,
            detail=f"Numbers connected via {number['provider'] or 'unknown'} are not supported; use Twilio or SIP trunk",
        )

    record.elevenlabs_phone_number_id = phone_number_id
    record.elevenlabs_telephony = number["provider"]
    await db.commit()

    if record.elevenlabs_agent_id and number["assigned_agent_id"] != record.elevenlabs_agent_id:
        try:
            await el_client.assign_phone_number_agent(api_key, phone_number_id, record.elevenlabs_agent_id)
        except httpx.HTTPError as exc:
            logger.warning("elevenlabs_phone_number_assign_failed", org_id=str(org), phone_number_id=phone_number_id)
            raise HTTPException(
                status_code=502,
                detail="Number saved, but assigning the agent in ElevenLabs failed; sync the agent to retry",
            ) from exc

    return await _elevenlabs_number_settings(db, org)
