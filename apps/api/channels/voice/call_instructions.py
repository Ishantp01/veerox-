"""The instructions a voice agent gets for one call: script, date and time, catalogs, consent, campaign.

Shared by both voice engines, so it must not import either of them.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy import select

from apps.api.channels.voice import compliance, script_rules
from apps.api.channels.voice.compliance import resolve_recording_policy
from apps.api.channels.voice.greeting_text import effective_brand
from apps.api.channels.voice.voice_profile import prompt_extras, prompt_options
from apps.api.config import settings
from apps.api.core.org_social_links import social_links_prompt_block
from apps.api.core.prompts import (
    OUTBOUND_CALL_PROMPT,
    campaign_qualification_append,
    current_datetime_block,
    render_voice_append,
)
from apps.api.core.whatsapp_assets import asset_catalog_prompt_block
from apps.api.core.whatsapp_template_catalog import (
    template_catalog_prompt_block as wa_template_catalog_prompt_block,
)
from apps.api.db.models.call_campaign import CallCampaign
from apps.api.db.models.campaign_target import CampaignTarget
from apps.api.db.models.org import Org
from apps.api.db.models.script import Script
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)


def exact_lines_deterministic() -> bool:
    """Exact lines can be substituted word for word only on the text-only output path."""
    return bool(settings.voice_exact_lines and settings.voice_tts_provider == "elevenlabs")


async def system_instructions(
    campaign_target_id: UUID | None,
    org_id: UUID | None,
    remote_number: str | None = None,
    script: Any = None,
    *,
    session_factory: Any = None,
) -> str:
    """Base script, in order: the campaign's own pinned script (Script via
    CallCampaign.script_id), else the org's default script (Script with
    is_default=True), else the fixed appointment-booking script used by the
    single-number Dial page. Voice-only — WhatsApp still reads Org.script
    (see core/agent.py::_system_prompt_for), unrelated to this table (see
    db/models/script.py).

    A campaign-driven call layers its qualification criteria on top of that
    base as an addendum (see ``campaign_qualification_append``), rather than
    replacing it — the resolved script must still be followed on a campaign
    call, not silently swapped out for a generic one just because the call
    came from a campaign.
    """
    async with (session_factory or AsyncSessionLocal)() as db:
        campaign = None
        if campaign_target_id is not None:
            target = await db.get(CampaignTarget, campaign_target_id)
            campaign = await db.get(CallCampaign, target.campaign_id) if target else None

        base = OUTBOUND_CALL_PROMPT
        source, picked = "platform_default", None
        if campaign is not None and campaign.script_id is not None:
            script = await db.get(Script, campaign.script_id)
            if script is not None:
                base = script.content
                source, picked = "campaign_pinned", script
        elif script is not None and (script.content or "").strip():
            # ElevenLabs Agents bridge: the agent card's own Script row (stream_bridge.py),
            # treated exactly like an org default script.
            base = script.content
            source, picked = "elevenlabs_agent", script
        elif org_id is not None:
            # Voice scripts only: WhatsApp has its own default per org, and picking that one up here made calls
            # ignore the script chosen in settings. Newest first so a stray second default is still deterministic.
            result = await db.execute(
                select(Script)
                .where(Script.org_id == org_id, Script.channel == "voice", Script.is_default.is_(True))
                .order_by(Script.updated_at.desc())
                .limit(1)
            )
            default_script = result.scalar_one_or_none()
            if default_script is not None:
                base = default_script.content
                source, picked = "org_default", default_script
        # Which script this call runs on, without its text (diagnosing "the call ignored my script").
        logger.info(
            "voice_script_resolved",
            source=source,
            org_id=str(org_id) if org_id else None,
            script_id=str(picked.id)[-6:] if picked is not None else None,
            script_name=picked.name if picked is not None else None,
            script_chars=len(base),
        )

        catalog = (
            await asset_catalog_prompt_block(db, org_id) if org_id is not None else ""
        )
        template_catalog = (
            await wa_template_catalog_prompt_block(db, org_id) if org_id is not None else ""
        )
        social_links = await social_links_prompt_block(db)
        org_row = await db.get(Org, org_id) if org_id is not None else None
        speaking_style, prompt_tone, natural_hinglish = (
            prompt_options(org_row.voice_profile) if org_row is not None else (False, None, False)
        )
        natural_speech, hindi_script = (
            prompt_extras(org_row.voice_profile) if org_row is not None else (False, None)
        )

    parsed = None
    if settings.voice_script_authority:
        # Deterministic marker parse; a script with no markers comes back unchanged.
        parsed = script_rules.parse_script(base, deterministic=exact_lines_deterministic())
        base = parsed.text

    policy = resolve_recording_policy(
        org_row.voice_compliance if org_row is not None else None, remote_number
    )
    voice_append = render_voice_append(
        effective_brand(org_row),
        ai_disclosure=settings.voice_greeting_ai_disclosure,
        speaking_style=speaking_style,
        tone=prompt_tone,
        natural_hinglish=natural_hinglish,
        human_style=settings.voice_human_style,
        authority=settings.voice_script_authority,
        from_script=picked is not None,
        natural_speech=natural_speech,
        hindi_script=hindi_script,
    )
    tail = f"{current_datetime_block()}\n\n{voice_append.strip()}"
    if catalog:
        tail = f"{tail}\n\n{catalog}"
    if template_catalog:
        tail = f"{tail}\n\n{template_catalog}"
    if social_links:
        tail = f"{tail}\n\n{social_links}"
    if policy.mode == "consent":
        tail = f"{tail}\n\n{compliance.CONSENT_PROMPT}"

    if campaign is not None:
        result = (
            f"{base.strip()}\n\n"
            f"{campaign_qualification_append(campaign.criteria).strip()}\n\n"
            f"{tail}"
        )
    else:
        result = f"{base.strip()}\n\n{tail}"
    if parsed is not None:
        # Last, so it is read after every default it ranks above.
        block = script_rules.render_authority_block(
            parsed, deterministic=exact_lines_deterministic()
        )
        result = f"{result.rstrip()}\n\n{block}"
    return result
