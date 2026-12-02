from __future__ import annotations

import re
from datetime import UTC, datetime
from uuid import UUID

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api import pilot
from apps.api.channels.voice.providers.elevenlabs.onboarding import enable_elevenlabs
from apps.api.config import settings
from apps.api.core.security import hash_token
from apps.api.db.models.account_user import AccountUser
from apps.api.db.models.org import Org
from apps.api.db.models.org_membership import OrgMembership
from apps.api.db.models.org_phone_number import OrgPhoneNumber
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)

DEFAULT_OWNER_ID = UUID("00000000-0000-0000-0000-0000000000a1")
DEFAULT_OWNER_EMAIL = "owner@veerox-admin.com"


def _digits_only(phone_number: str | None) -> str | None:
    digits = re.sub(r"\D", "", phone_number or "")
    return digits or None


async def _seed_env_phone_number(
    db: AsyncSession,
    *,
    org_id: UUID,
    provider: str,
    raw_phone_number: str | None,
) -> bool:
    """Add one OrgPhoneNumber row for this env-configured number, unless a
    row for it already exists anywhere (idempotent across restarts) — for
    provider="whatsapp", `raw_phone_number` is actually Meta's numeric
    `phone_number_id` (settings.meta_phone_number_id), not a dialable number,
    but it's digits-only same as a stripped E.164 number so `_digits_only`
    still applies cleanly.
    """
    phone_number = _digits_only(raw_phone_number)
    if not phone_number:
        return False

    existing = (
        await db.execute(
            select(OrgPhoneNumber)
            .where(
                OrgPhoneNumber.provider == provider,
                OrgPhoneNumber.phone_number == phone_number,
            )
            .limit(1)
        )
    ).scalars().first()
    if existing is not None:
        if existing.org_id != org_id:
            logger.warning(
                "startup_seed_phone_number_owned_by_other_org",
                provider=provider,
                phone_number=phone_number,
                owning_org_id=str(existing.org_id),
                default_org_id=str(org_id),
            )
        return False

    has_default = (
        await db.execute(
            select(OrgPhoneNumber.id)
            .where(
                OrgPhoneNumber.org_id == org_id,
                OrgPhoneNumber.provider == provider,
                OrgPhoneNumber.is_default.is_(True),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    max_position = (
        await db.execute(
            select(func.max(OrgPhoneNumber.position)).where(
                OrgPhoneNumber.org_id == org_id,
                OrgPhoneNumber.provider == provider,
            )
        )
    ).scalar_one_or_none()

    db.add(
        OrgPhoneNumber(
            org_id=org_id,
            provider=provider,
            phone_number=phone_number,
            is_default=has_default is None,
            position=(max_position or -1) + 1,
        )
    )
    return True


async def ensure_env_seed_data(db: AsyncSession) -> None:
    """Ensure the env-defined owner org/admin rows exist after a DB swap.

    This is deliberately idempotent and conservative: it creates missing
    bootstrap rows and fills blank env-owned fields, but it does not overwrite
    org settings that an operator already configured in the dashboard.
    """
    org_id = UUID(settings.default_org_id)

    org = await db.get(Org, org_id)
    created_org = False
    if org is None:
        org = Org(id=org_id, name="Demo Org")
        db.add(org)
        created_org = True

    account_user = await db.get(AccountUser, DEFAULT_OWNER_ID)
    created_owner = False
    if account_user is None:
        account_user = AccountUser(
            id=DEFAULT_OWNER_ID,
            email=DEFAULT_OWNER_EMAIL,
            token_hash=hash_token(settings.admin_token),
            full_name="Veerox Owner",
            is_active=True,
            is_superuser=True,
        )
        db.add(account_user)
        created_owner = True
    else:
        token_hash = hash_token(settings.admin_token)
        if account_user.token_hash != token_hash:
            account_user.token_hash = token_hash
        account_user.is_active = True
        account_user.is_superuser = True

    membership = (
        await db.execute(
            select(OrgMembership).where(
                OrgMembership.org_id == org_id,
                OrgMembership.account_user_id == DEFAULT_OWNER_ID,
            )
        )
    ).scalar_one_or_none()
    created_membership = False
    if membership is None:
        db.add(
            OrgMembership(
                org_id=org_id,
                account_user_id=DEFAULT_OWNER_ID,
                role="admin",
                joined_at=datetime.now(UTC),
            )
        )
        created_membership = True

    seeded_plivo = await _seed_env_phone_number(
        db,
        org_id=org_id,
        provider="plivo",
        raw_phone_number=settings.plivo_phone_number,
    )
    seeded_twilio = await _seed_env_phone_number(
        db,
        org_id=org_id,
        provider="twilio",
        raw_phone_number=settings.twilio_phone_number,
    )
    seeded_whatsapp = await _seed_env_phone_number(
        db,
        org_id=org_id,
        provider="whatsapp",
        raw_phone_number=settings.meta_phone_number_id,
    )

    await db.commit()
    logger.info(
        "startup_seed_env_data_done",
        default_org_id=str(org_id),
        created_org=created_org,
        created_owner=created_owner,
        created_membership=created_membership,
        seeded_plivo_phone_number=seeded_plivo,
        seeded_twilio_phone_number=seeded_twilio,
        seeded_whatsapp_phone_number_id=seeded_whatsapp,
    )


async def ensure_env_seed_data_on_startup() -> None:
    try:
        async with AsyncSessionLocal() as db:
            await ensure_env_seed_data(db)
    except Exception:
        logger.exception("startup_seed_env_data_failed")
        if settings.startup_seed_required:
            raise


async def ensure_owner_voice_agent() -> None:
    """Give the owner org its ElevenLabs agent from ELEVENLABS_AGENTS_API_KEY.

    Only while it has no agent yet, so a restart never undoes a later change
    (such as switching back to the old engine). Skipped where Plivo startup
    registration is off (dev) and in pilot mode. Never blocks startup.
    """
    if not (settings.elevenlabs_agents_enabled and settings.elevenlabs_agents_api_key):
        return
    if not settings.plivo_startup_registration or pilot.pilot_mode():
        return
    try:
        async with AsyncSessionLocal() as db:
            org = await db.get(Org, UUID(settings.default_org_id))
            if org is None or org.elevenlabs_agent_id:
                return
            error = await enable_elevenlabs(db, org.id)
        if error:
            logger.warning("owner_voice_agent_setup_failed", reason=error)
        else:
            logger.info("owner_voice_agent_ready")
    except Exception:  # noqa: BLE001
        logger.exception("owner_voice_agent_setup_failed")
