"""ElevenLabs Agent lifecycle — create, sync and update agents from Veerox scripts.

Veerox is the authoritative store. When an org's voice script changes, call
``sync_agent`` to push the new version to ElevenLabs and record the external
agent_id on the ``VoiceAgent`` row.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice.providers.elevenlabs import client as el_client
from apps.api.channels.voice.providers.elevenlabs.tool_registry import DYNAMIC_VARIABLE_PLACEHOLDERS
from apps.api.db.session import AsyncSessionLocal

logger = structlog.get_logger(__name__)


def _build_agent_payload(
    name: str,
    system_prompt: str,
    first_message: str | None,
    voice_id: str | None,
    language: str = "hi",
    tool_webhook_base_url: str | None = None,
) -> dict[str, Any]:
    """Build the ElevenLabs agent creation/update payload.

    Tool webhook URLs point at Veerox's own ``/webhooks/elevenlabs/tools/*``
    endpoints so ElevenLabs calls back to run business actions.

    NOTE: payload field names must be verified against the live ElevenLabs
    Agents API before trusting in production — this is built from the
    documented schema at https://elevenlabs.io/docs/api-reference/agents.
    """
    tools: list[dict[str, Any]] = []
    if tool_webhook_base_url:
        base = tool_webhook_base_url.rstrip("/")
        tool_definitions = [
            ("capture_lead", "Capture a prospect's contact information and intent."),
            ("qualify_lead", "Record campaign call qualification verdict."),
            ("lookup_customer", "Look up an existing customer by phone number."),
            ("mark_not_interested", "Mark lead as not interested and cancel follow-ups."),
            ("book_appointment", "Book an appointment for a requested date and time."),
            ("request_callback", "Record a time to call the customer back."),
            ("send_whatsapp_message", "Send a WhatsApp message to the customer."),
            ("send_whatsapp_template", "Send an approved WhatsApp template."),
            ("send_whatsapp_file", "Send a media file via WhatsApp."),
            ("send_whatsapp_details", "Send product or pricing details via WhatsApp."),
            ("transfer_to_human", "Escalate to a human operator."),
        ]
        for tool_name, description in tool_definitions:
            tools.append({
                "type": "webhook",
                "name": tool_name,
                "description": description,
                "url": f"{base}/{tool_name.replace('_', '-')}",
                "method": "POST",
            })

    payload: dict[str, Any] = {
        "name": name,
        "conversation_config": {
            "agent": {
                "prompt": {"prompt": system_prompt},
                "language": language,
                # Defaults for our per-call variables so inbound calls (no
                # initiation data) still resolve every {{var}} tools reference.
                "dynamic_variables": {
                    "dynamic_variable_placeholders": dict(DYNAMIC_VARIABLE_PLACEHOLDERS),
                },
            },
        },
    }
    if first_message:
        payload["conversation_config"]["agent"]["first_message"] = first_message
    if voice_id:
        payload["conversation_config"]["tts"] = {"voice_id": voice_id}
    if tools:
        payload["conversation_config"]["agent"]["tools"] = tools

    return payload


async def sync_agent(
    api_key: str,
    external_agent_id: str | None,
    name: str,
    system_prompt: str,
    first_message: str | None,
    voice_id: str | None,
    language: str,
    tool_webhook_base_url: str | None,
) -> str:
    """Create or update the ElevenLabs agent. Returns the external_agent_id.

    If ``external_agent_id`` is None, creates a new agent.
    If it already exists, patches it with the latest config.
    Raises on API failure.
    """
    payload = _build_agent_payload(
        name=name,
        system_prompt=system_prompt,
        first_message=first_message,
        voice_id=voice_id,
        language=language,
        tool_webhook_base_url=tool_webhook_base_url,
    )

    if external_agent_id:
        await el_client.update_agent(api_key, external_agent_id, payload)
        return external_agent_id
    else:
        result = await el_client.create_agent(api_key, payload)
        agent_id: str = result.get("agent_id") or result.get("id") or ""
        if not agent_id:
            raise RuntimeError(f"ElevenLabs create_agent returned no agent_id: {result}")
        return agent_id
