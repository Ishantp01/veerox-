"""Call context carried on every ElevenLabs webhook tool request.

ElevenLabs fills a request-body property that declares ``"dynamic_variable"``
from the conversation's dynamic variables itself — the LLM never generates
it. Every Veerox tool's body therefore carries the same context fields, and
``routers/elevenlabs_webhooks.py`` resolves the tenant from them server-side
(``agent_id`` → ``Org.elevenlabs_agent_id``) instead of trusting anything the
model says.

Our own variables (``org_id``, ``campaign_target_id``, ``customer_phone``) are
set per outbound call in ``provider.py``; inbound calls have none, so the
agent declares empty placeholders for them (``DYNAMIC_VARIABLE_PLACEHOLDERS``).
"""

from __future__ import annotations

from typing import Any

# body property name → dynamic variable that fills it
CONTEXT_FIELDS: dict[str, str] = {
    "agent_id": "system__agent_id",
    "el_conversation_id": "system__conversation_id",
    "caller_id": "system__caller_id",
    "called_number": "system__called_number",
    "org_id": "org_id",
    "campaign_target_id": "campaign_target_id",
    "customer_phone": "customer_phone",
}

# Defaults for our own variables so inbound calls (no initiation data) still
# resolve every {{var}} a tool references.
DYNAMIC_VARIABLE_PLACEHOLDERS: dict[str, str] = {
    "org_id": "",
    "campaign_target_id": "",
    "customer_phone": "",
}

# Handler kwargs only the server may set; stripped from model-supplied args.
RESERVED_HANDLER_KWARGS = frozenset(
    {"db", "org_id", "user_id", "channel", "campaign_target_id", "conversation_id", "raw_message"}
)


def context_body_properties() -> dict[str, dict[str, Any]]:
    """request_body_schema properties that ElevenLabs fills from dynamic variables."""
    return {
        field: {
            "type": "string",
            "description": f"Call context ({variable}); filled by the platform.",
            "dynamic_variable": variable,
        }
        for field, variable in CONTEXT_FIELDS.items()
    }


def split_payload(payload: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    """Split a tool request body into (context, model arguments).

    Context fields come out as stripped strings ("" when absent). Model
    arguments never contain context fields or reserved handler kwargs, so the
    model can't override the server-resolved tenant/customer.
    """
    context = {field: str(payload.get(field) or "").strip() for field in CONTEXT_FIELDS}
    args = {
        k: v
        for k, v in payload.items()
        if k not in CONTEXT_FIELDS and k not in RESERVED_HANDLER_KWARGS
    }
    return context, args
