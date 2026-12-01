"""In-process background dispatcher for automated lead follow-ups.

Mirrors ``workers/campaign_dialer.py``'s poll-loop-in-lifespan structure.
Each tick does three things:

1. Materialize a ``FollowUpTask`` (``rule_id`` null) for every ``Lead`` whose
   own ``follow_up_at`` has arrived — the built-in trigger every lead already
   supports without configuring a rule.
2. Materialize a ``FollowUpTask`` per active ``FollowUpRule`` match — today
   only ``trigger_type="status_change"``, one task per (lead, rule) pair so a
   rule never re-fires on the same lead.
3. Execute due (``run_at`` in the past) ``pending`` tasks — sends via the
   WhatsApp client for ``whatsapp``-channel leads, or places an outbound
   call (same one-off pattern as ``routers/admin.py``'s ``outbound_call``)
   for ``voice``-channel leads; a template-based rule always sends via
   WhatsApp regardless of the lead's channel (see ``_execute_task``). Any
   other channel has no automated send path and resolves to ``skipped``
   instead of silently never running.
4. Place the actual outbound call for every due ``Appointment.callback_at``
   (set by core/tools.py's ``request_callback`` when a caller asks to be
   called back at a specific time) that hasn't been dispatched yet — see
   ``_dispatch_due_callbacks``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx
import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice import failover as voice_failover
from apps.api.channels.voice.org_numbers import get_default_whatsapp_number_id, get_rotating_numbers
from apps.api.channels.whatsapp import client as wa_client
from apps.api.config import settings
from apps.api.core.agent import _is_kill_switch_active
from apps.api.core.org_credentials import (
    resolve_meta_credentials,
    resolve_plivo_credentials,
    resolve_twilio_credentials,
)
from apps.api.core.usage import record_usage, record_whatsapp_sent
from apps.api.core.whatsapp_render import record_outbound_template, record_outbound_whatsapp
from apps.api.db.models import Appointment, Contact, FollowUpRule, FollowUpTask, Lead
from apps.api.db.models.org import Org
from apps.api.db.models.template import WhatsAppTemplate
from apps.api.db.session import AsyncSessionLocal
from apps.api.deps import is_org_license_active
from apps.api.redis_client import get_redis_pool, record_error

logger = structlog.get_logger(__name__)

_POLL_INTERVAL_SECS = 5
_BATCH_SIZE = 20

_DEFAULT_FOLLOW_UP_MESSAGE = "Following up as promised — is now still a good time to talk?"

# Veerox's orgs are India-based — matches workers/whatsapp_dispatcher.py's
# _SEND_TIME_ZONE, used the same way below to resolve "{{send_date}}"/
# "{{send_time}}" tokens fresh at send time.
_SEND_TIME_ZONE = ZoneInfo("Asia/Kolkata")


def _resolve_template_body_params(config: list[str] | None, lead_name: str | None) -> list[str]:
    """Turn a follow-up rule's configured per-placeholder tokens into the
    actual ``body_params`` sent to Meta, resolved fresh for this specific
    send — mirrors workers/whatsapp_dispatcher.py's identically-named
    function for campaigns, with the matched Lead's name standing in for a
    campaign's uploaded-file contact name.

    Recognized tokens: "{{contact_name}}" (this task's ``Lead.name``),
    "{{send_date}}"/"{{send_time}}" (IST, now). Anything else is used as a
    literal fixed value for that slot.
    """
    if not config:
        return []
    now_ist = datetime.now(_SEND_TIME_ZONE)
    resolved = []
    for token in config:
        if token == "{{contact_name}}":
            resolved.append(lead_name or "there")
        elif token == "{{send_date}}":
            resolved.append(now_ist.strftime("%d %b %Y"))
        elif token == "{{send_time}}":
            resolved.append(now_ist.strftime("%I:%M %p"))
        else:
            resolved.append(token)
    return resolved


async def _materialize_lead_follow_up_at_tasks() -> None:
    """One task per lead whose own ``follow_up_at`` has arrived, skipping
    leads that already have a built-in (``rule_id`` is null) task.

    ``template_name IS NULL`` matters in both the "already exists" check
    below and the DB-level uniqueness this relies on (migration
    e7b3a5c9f2d4): core/tools.py's book_appointment also creates
    ``rule_id=NULL`` tasks (appointment reminders), several per lead, by
    design. Without this filter, a lead with appointment reminders would
    look like it "already has" its built-in follow-up task and silently
    never get one materialized.

    Duplicate-key errors (two dispatcher instances racing under horizontal
    scaling — see longrunning/operations/load.md) are caught per-row via a
    savepoint so one collision doesn't lose the rest of the batch; a
    single-instance deployment never hits this branch.
    """
    async with AsyncSessionLocal() as db:
        existing_lead_ids_stmt = select(FollowUpTask.lead_id).where(
            FollowUpTask.rule_id.is_(None), FollowUpTask.template_name.is_(None)
        )
        existing_lead_ids = set((await db.execute(existing_lead_ids_stmt)).scalars().all())

        stmt = select(Lead).where(
            Lead.follow_up_at.is_not(None),
            Lead.follow_up_at <= datetime.now(UTC),
            Lead.status != "lost",
        )
        leads = (await db.execute(stmt)).scalars().all()

        created = 0
        for lead in leads:
            if lead.id in existing_lead_ids:
                continue
            try:
                async with db.begin_nested():
                    db.add(
                        FollowUpTask(
                            org_id=lead.org_id,
                            lead_id=lead.id,
                            rule_id=None,
                            run_at=lead.follow_up_at,
                            status="pending",
                        )
                    )
                    await db.flush()
            except IntegrityError:
                continue
            created += 1
        if created:
            await db.commit()
            logger.info("follow_up_dispatcher_materialized_lead_tasks", count=created)


async def _materialize_rule_tasks() -> None:
    """One task per (lead, rule) match for every active rule, skipping pairs
    that already have a task so a rule only ever fires once per lead.

    Duplicate-key errors (two dispatcher instances racing under horizontal
    scaling — see longrunning/operations/load.md) are caught per-row via a
    savepoint, matching _materialize_lead_follow_up_at_tasks above; a
    single-instance deployment never hits this branch.
    """
    async with AsyncSessionLocal() as db:
        rules = (
            await db.execute(select(FollowUpRule).where(FollowUpRule.active.is_(True)))
        ).scalars().all()

        created = 0
        for rule in rules:
            if rule.trigger_type != "status_change":
                continue
            target_status = rule.trigger_config.get("status")
            if not target_status:
                continue
            delay_hours = float(rule.trigger_config.get("delay_hours", 0))

            existing_lead_ids_stmt = select(FollowUpTask.lead_id).where(FollowUpTask.rule_id == rule.id)
            existing_lead_ids = set((await db.execute(existing_lead_ids_stmt)).scalars().all())

            leads_stmt = select(Lead).where(Lead.org_id == rule.org_id, Lead.status == target_status)
            if not rule.template_name:
                # A template send reaches the recipient via WhatsApp
                # regardless of channel (see _execute_task), so only the
                # free-text/call path needs to match leads on the rule's
                # own channel — this was previously missing entirely, so a
                # rule created for one channel silently fired for every
                # lead matching the status, then got skipped at send time
                # for every lead on a different channel than the rule
                # actually intended.
                leads_stmt = leads_stmt.where(Lead.channel == rule.channel)
            leads = (await db.execute(leads_stmt)).scalars().all()

            for lead in leads:
                if lead.id in existing_lead_ids:
                    continue
                try:
                    async with db.begin_nested():
                        db.add(
                            FollowUpTask(
                                org_id=lead.org_id,
                                lead_id=lead.id,
                                rule_id=rule.id,
                                run_at=datetime.now(UTC) + timedelta(hours=delay_hours),
                                status="pending",
                                template_name=rule.template_name,
                                template_language=rule.template_language,
                                template_params=rule.template_params if rule.template_name else None,
                                template_header_params=rule.template_header_params
                                if rule.template_name
                                else None,
                                template_button_params=rule.template_button_params
                                if rule.template_name
                                else None,
                            )
                        )
                        await db.flush()
                except IntegrityError:
                    continue
                created += 1
        if created:
            await db.commit()
            logger.info("follow_up_dispatcher_materialized_rule_tasks", count=created)


async def _claim_due_tasks() -> list[tuple[UUID, UUID]]:
    """Atomically claim up to ``_BATCH_SIZE`` due pending tasks by flipping
    them to ``"sending"`` in the same transaction that selects them —
    mirrors ``campaign_dialer._claim_targets``'s claim-before-dispatch
    pattern so a second dispatcher tick (this process's next loop iteration,
    or another process/replica polling the same table) can never pick up a
    task this call already claimed.

    Returns ``[(task_id, org_id), ...]`` — ``org_id`` rides along so
    ``_tick`` can attribute this tick's usage-metering
    (``_record_worker_job_seconds``) without a second query.
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            select(FollowUpTask.id, FollowUpTask.org_id)
            .where(FollowUpTask.status == "pending", FollowUpTask.run_at <= datetime.now(UTC))
            .order_by(FollowUpTask.run_at)
            .limit(_BATCH_SIZE)
            .with_for_update(skip_locked=True)
        )
        rows = (await db.execute(stmt)).all()
        if not rows:
            return []
        ids = [row.id for row in rows]
        await db.execute(
            update(FollowUpTask).where(FollowUpTask.id.in_(ids)).values(status="sending")
        )
        await db.commit()
        return [(row.id, row.org_id) for row in rows]


async def _resolve_task(task_id: UUID, status: str) -> None:
    async with AsyncSessionLocal() as db:
        task = await db.get(FollowUpTask, task_id)
        if task is not None:
            task.status = status
            if status == "sent":
                task.sent_at = datetime.now(UTC)
            await db.commit()


async def _voice_call_permitted(org_id: UUID) -> bool:
    """True if this org's license is active, so an automated follow-up call
    may go out — checked twice, a beat apart, on fresh connections before
    trusting a "no" answer.

    Defensive guard against a transient bad read: the exact same kind of
    check has been observed, live, to disagree with itself seconds apart
    against literally unchanged data (verified by re-running the identical
    query directly afterward and getting the correct answer every time —
    see the investigation notes for DELETE /follow-up-rules/{id}, which
    hit the same "reads correctly moments later" symptom against this
    database). That's a connection/pooling-layer issue, not application
    logic, so the fix here is resilience rather than a "correct" query —
    trusting a single read risked silently skipping calls that should have
    gone out.
    """
    for attempt in range(2):
        async with AsyncSessionLocal() as db:
            active = await is_org_license_active(db, org_id)
        if active:
            return True
        if attempt == 0:
            await asyncio.sleep(1)
    return False


async def _place_follow_up_call(db: AsyncSession, task_id: UUID, lead: Lead, org_record: Org | None) -> None:
    """Places an outbound voice call for a voice-channel lead's follow-up
    task — the same one-off single-call pattern as ``routers/admin.py``'s
    ``outbound_call`` (an org_id-scoped answer_url, no CallCampaign/
    CampaignTarget involved, since a follow-up call isn't part of a batch
    campaign — the org's default AI calling agent handles the conversation
    same as any admin-placed single call).

    Resolves to "sent" once the provider accepts the call request — that
    means the call was successfully *placed*, not that the recipient
    answered, same loose meaning "sent" already carries for a WhatsApp task.
    """
    plivo_creds = resolve_plivo_credentials(org_record)
    twilio_creds = resolve_twilio_credentials(org_record)
    if not voice_failover.is_configured(plivo_creds, twilio_creds):
        logger.warning("follow_up_dispatcher_voice_not_configured", task_id=str(task_id))
        await _resolve_task(task_id, "skipped")
        return

    plivo_from, twilio_from = (
        await get_rotating_numbers(db, get_redis_pool(), org_record.id)
        if org_record
        else (None, None)
    )
    answer_url = f"{settings.public_base_url.rstrip('/')}/voice/answer?org_id={lead.org_id}"

    # Phase 7 — route through provider factory.
    # ELEVENLABS_AGENTS_ENABLED=false (default) → identical behaviour to before.
    from apps.api.channels.voice.providers.factory import get_provider_for_org  # noqa: PLC0415

    provider_impl = get_provider_for_org(
        org_record,
        plivo_creds,
        twilio_creds,
        plivo_from_number=plivo_from,
        twilio_from_number=twilio_from,
        preferred_provider=org_record.preferred_voice_provider if org_record else None,
    )

    try:
        call_result = await provider_impl.initiate_call(
            to_e164=lead.phone,
            answer_url=answer_url,
            org_id=lead.org_id,
        )
        logger.info(
            "follow_up_dispatcher_call_placed",
            task_id=str(task_id),
            provider=call_result.provider,
        )
    except (httpx.HTTPError, RuntimeError):
        logger.warning("follow_up_dispatcher_call_failed", task_id=str(task_id))
        await _resolve_task(task_id, "failed")
        return

    await _resolve_task(task_id, "sent")


async def _claim_due_callbacks() -> list[UUID]:
    """Atomically claim up to ``_BATCH_SIZE`` due appointment callbacks by
    stamping ``callback_dispatched_at`` in the same transaction that selects
    them — mirrors ``_claim_due_tasks`` above so a second dispatcher tick (or
    another process/replica polling the same table) can never dial the same
    callback twice.
    """
    async with AsyncSessionLocal() as db:
        stmt = (
            select(Appointment.id)
            .where(
                Appointment.callback_at.is_not(None),
                Appointment.callback_at <= datetime.now(UTC),
                Appointment.callback_dispatched_at.is_(None),
                Appointment.status.notin_(("cancelled", "no_show")),
            )
            .order_by(Appointment.callback_at)
            .limit(_BATCH_SIZE)
            .with_for_update(skip_locked=True)
        )
        ids = list((await db.execute(stmt)).scalars().all())
        if not ids:
            return []
        await db.execute(
            update(Appointment)
            .where(Appointment.id.in_(ids))
            .values(callback_dispatched_at=datetime.now(UTC))
        )
        await db.commit()
        return ids


async def _place_callback_call(
    db: AsyncSession, appointment_id: UUID, phone: str, org_id: UUID, org_record: Org | None
) -> None:
    """Places the requested callback call — same provider-selection/
    answer-URL pattern as ``_place_follow_up_call`` above, just keyed on the
    ``Appointment`` row directly (no ``FollowUpTask`` involved, since a
    callback isn't a follow-up rule or a lead trigger — just a redial time
    the caller asked for mid-conversation, see core/tools.py's
    ``request_callback``).
    """
    plivo_creds = resolve_plivo_credentials(org_record)
    twilio_creds = resolve_twilio_credentials(org_record)
    if not voice_failover.is_configured(plivo_creds, twilio_creds):
        logger.warning(
            "follow_up_dispatcher_callback_voice_not_configured", appointment_id=str(appointment_id)
        )
        return

    plivo_from, twilio_from = (
        await get_rotating_numbers(db, get_redis_pool(), org_record.id)
        if org_record
        else (None, None)
    )
    answer_url = f"{settings.public_base_url.rstrip('/')}/voice/answer?org_id={org_id}"

    # Phase 7 — route through provider factory.
    # ELEVENLABS_AGENTS_ENABLED=false (default) → identical behaviour to before.
    from apps.api.channels.voice.providers.factory import get_provider_for_org  # noqa: PLC0415

    provider_impl = get_provider_for_org(
        org_record,
        plivo_creds,
        twilio_creds,
        plivo_from_number=plivo_from,
        twilio_from_number=twilio_from,
        preferred_provider=org_record.preferred_voice_provider if org_record else None,
    )

    try:
        call_result = await provider_impl.initiate_call(
            to_e164=phone,
            answer_url=answer_url,
            org_id=org_id,
        )
        logger.info(
            "follow_up_dispatcher_callback_placed",
            appointment_id=str(appointment_id),
            provider=call_result.provider,
        )
    except (httpx.HTTPError, RuntimeError):
        logger.warning("follow_up_dispatcher_callback_call_failed", appointment_id=str(appointment_id))
        return


async def _dispatch_due_callbacks() -> None:
    """Places the actual outbound call for every due, not-yet-dispatched
    appointment callback (see ``_claim_due_callbacks``) — the piece that
    turns a logged callback time (Appointments page's Call Back column) into
    the caller actually being rung back, rather than just a note on file.
    """
    for appointment_id in await _claim_due_callbacks():
        async with AsyncSessionLocal() as db:
            appointment = await db.get(Appointment, appointment_id)
            if appointment is None:
                continue

            phone: str | None = None
            if appointment.lead_id is not None:
                lead = await db.get(Lead, appointment.lead_id)
                if lead is not None:
                    phone = lead.phone
            if phone is None and appointment.contact_id is not None:
                contact = await db.get(Contact, appointment.contact_id)
                if contact is not None:
                    phone = contact.phone
            if not phone:
                logger.warning(
                    "follow_up_dispatcher_callback_no_phone", appointment_id=str(appointment_id)
                )
                continue

            if not await _voice_call_permitted(appointment.org_id):
                continue

            org_record = await db.get(Org, appointment.org_id)
            await _place_callback_call(db, appointment_id, phone, appointment.org_id, org_record)


async def _execute_task(task_id: UUID) -> None:
    async with AsyncSessionLocal() as db:
        task = await db.get(FollowUpTask, task_id)
        if task is None or task.status != "sending":
            return
        lead = await db.get(Lead, task.lead_id)
        if lead is None:
            await _resolve_task(task_id, "failed")
            return

        # Last-line safety net: a lead marked "lost" (Stop/Not Interested)
        # after this task was already materialized must not still be
        # messaged — the two call sites that create tasks already exclude
        # "lost" leads going forward, and the status-change handlers cancel
        # what's pending, but this catches anything that slips through a
        # race between those.
        if lead.status == "lost":
            await _resolve_task(task_id, "cancelled")
            return

        if not lead.phone:
            await _resolve_task(task_id, "failed")
            return

        org_record = await db.get(Org, lead.org_id)

        # Template sends (e.g. appointment reminders) reach the recipient via
        # Meta's pre-approved template path regardless of channel or open-
        # session state, so — unlike the free-form paths below — they skip
        # the channel gate entirely.
        message: str | None = None
        if task.template_name is None:
            if lead.channel == "voice":
                if not await _voice_call_permitted(lead.org_id):
                    # Same "don't place a call for a license-inactive org"
                    # gate campaign_dialer._claim_targets applies — skipped
                    # rather than retried, since this task is a one-shot (no
                    # requeue loop like campaign targets have).
                    # _voice_call_permitted already double-checked this
                    # before answering "no".
                    await _resolve_task(task_id, "skipped")
                    return
                await _place_follow_up_call(db, task_id, lead, org_record)
                return
            if lead.channel != "whatsapp":
                # No automated send path for any other/unknown channel —
                # surfaced to operators as "skipped" rather than staying
                # pending forever.
                await _resolve_task(task_id, "skipped")
                return
            rule = await db.get(FollowUpRule, task.rule_id) if task.rule_id else None
            message = rule.message_template if rule else (lead.follow_up_note or _DEFAULT_FOLLOW_UP_MESSAGE)

        # Send from this org's own default dedicated WhatsApp number when it
        # has one (see channels/voice/org_numbers.py::
        # get_default_whatsapp_number_id).
        phone_number_id = await get_default_whatsapp_number_id(db, lead.org_id)
        meta_creds = resolve_meta_credentials(org_record)

    if meta_creds is None:
        logger.warning("follow_up_dispatcher_whatsapp_not_configured", task_id=str(task_id))
        await _resolve_task(task_id, "skipped")
        return

    try:
        if task.template_name:
            body_params = _resolve_template_body_params(task.template_params, lead.name)
            header_params: list[str] | None = None
            header_type: str | None = None
            if task.template_header_params and task.template_header_params[0]:
                # Header value was already resolved (saved-file name -> public
                # URL) once at rule-creation time (routers/follow_ups.py) — a
                # media header's URL never matches a dynamic token and passes
                # through unchanged; only the header_type lookup happens fresh
                # here, in its own session (the one above already closed),
                # same as workers/whatsapp_dispatcher.py's _send_one.
                async with AsyncSessionLocal() as header_db:
                    template_row = (
                        await header_db.execute(
                            select(WhatsAppTemplate).where(
                                WhatsAppTemplate.org_id == lead.org_id,
                                WhatsAppTemplate.name == task.template_name,
                            )
                        )
                    ).scalars().first()
                header_type = template_row.header_type if template_row else None
                header_params = _resolve_template_body_params(task.template_header_params, lead.name)
            await wa_client.send_template(
                meta_creds.access_token,
                lead.phone,
                task.template_name,
                task.template_language or "en_US",
                body_params=body_params,
                header_params=header_params,
                header_type=header_type,
                button_params=task.template_button_params,
                phone_number_id=phone_number_id,
            )
            await record_outbound_template(
                lead.org_id, lead.phone, task.template_name, body_params, header_params
            )
        else:
            await wa_client.send_text(
                meta_creds.access_token, lead.phone, message, phone_number_id=phone_number_id
            )
            await record_outbound_whatsapp(lead.org_id, lead.phone, message)
    except httpx.HTTPError:
        logger.warning("follow_up_dispatcher_send_failed", task_id=str(task_id))
        await _resolve_task(task_id, "failed")
        return

    await record_whatsapp_sent(
        lead.org_id, source="follow_up_dispatcher", fallback_key=f"follow_up:{task_id}"
    )
    await _resolve_task(task_id, "sent")


async def _requeue_stuck_tasks() -> None:
    """Requeue tasks left ``sending`` by a previous process (crash/restart
    mid-send) — mirrors ``campaign_dialer._requeue_stuck_targets``."""
    async with AsyncSessionLocal() as db:
        stmt = update(FollowUpTask).where(FollowUpTask.status == "sending").values(status="pending")
        result = await db.execute(stmt)
        await db.commit()
        if result.rowcount:
            logger.info("follow_up_dispatcher_requeued_stuck_tasks", count=result.rowcount)


async def _record_worker_job_seconds(org_ids: set[UUID], elapsed_seconds: float) -> None:
    """Usage metering (req §6) — see workers/campaign_dialer.py's twin
    helper for the full rationale (evenly-split tick attribution,
    non-deterministic event id since a tick isn't a retryable operation)."""
    if not org_ids:
        return
    share = elapsed_seconds / len(org_ids)
    try:
        async with AsyncSessionLocal() as db:
            for org_id in org_ids:
                await record_usage(
                    db,
                    organization_id=org_id,
                    event_id=str(uuid.uuid4()),
                    service="compute",
                    usage_type="worker_job_seconds",
                    quantity=share,
                    unit="seconds",
                    source="follow_up_dispatcher",
                )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("usage_metering_failed", worker="follow_up_dispatcher")


async def _tick() -> None:
    await _materialize_lead_follow_up_at_tasks()
    await _materialize_rule_tasks()
    claimed = await _claim_due_tasks()
    if claimed:
        started = time.monotonic()
        for task_id, _org_id in claimed:
            await _execute_task(task_id)
        org_ids = {org_id for _task_id, org_id in claimed}
        await _record_worker_job_seconds(org_ids, time.monotonic() - started)
    await _dispatch_due_callbacks()


async def run_follow_up_dispatcher() -> None:
    """The dispatcher's main loop — runs for the lifetime of the app process."""
    await _requeue_stuck_tasks()
    while True:
        try:
            if not await _is_kill_switch_active():
                await _tick()
        except Exception:  # noqa: BLE001
            logger.exception("follow_up_dispatcher_tick_failed")
            await record_error()
        await asyncio.sleep(_POLL_INTERVAL_SECS)
