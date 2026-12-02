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

import hashlib
import hmac
from typing import Any
from uuid import UUID

from apps.api.config import settings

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

# ---------------------------------------------------------------------------
# Tool-call authentication
# ---------------------------------------------------------------------------
#
# Tools are shared by every org in a workspace, so a single shared header
# secret would let one org's leaked value authenticate as any other. Instead
# each org gets its own token, HMAC(ELEVENLABS_AGENTS_TOOL_SECRET, org_id),
# carried in a ``secret__`` dynamic variable (never shown to the LLM) that the
# tool header references. The org's agent declares it as a placeholder
# (inbound calls); outbound calls also pass it per call.

TOOL_TOKEN_HEADER = "X-Veerox-Tool-Token"
TOOL_TOKEN_VARIABLE = "secret__veerox_tool_token"


def tool_token(org_id: UUID | str) -> str | None:
    """This org's tool-call token, or None when no master secret is configured."""
    secret = settings.elevenlabs_agents_tool_secret
    if not secret:
        return None
    return hmac.new(secret.encode(), f"elevenlabs-tool:{org_id}".encode(), hashlib.sha256).hexdigest()


def verify_tool_token(org_id: UUID, presented: str) -> bool:
    expected = tool_token(org_id)
    return bool(expected and presented) and hmac.compare_digest(expected, presented)


def tool_request_headers() -> dict[str, Any]:
    """Header ElevenLabs sends on every tool call, filled from the secret variable."""
    return {TOOL_TOKEN_HEADER: {"variable_name": TOOL_TOKEN_VARIABLE}}


# Handler kwargs only the server may set; stripped from model-supplied args.
RESERVED_HANDLER_KWARGS = frozenset(
    {"db", "org_id", "user_id", "channel", "campaign_target_id", "conversation_id", "raw_message"}
)


def context_body_properties() -> dict[str, dict[str, Any]]:
    """request_body_schema properties that ElevenLabs fills from dynamic variables.

    No ``description``: ElevenLabs treats description / dynamic_variable /
    constant_value as mutually exclusive sources for a property.
    """
    return {
        field: {"type": "string", "dynamic_variable": variable}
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


# ---------------------------------------------------------------------------
# Webhook tool definitions (built from the same schemas the OpenAI voice path uses)
# ---------------------------------------------------------------------------

# Not exposed to ElevenLabs agents during the pilot: an agent placing further
# outbound calls on its own is out of scope (see the integration plan).
EXCLUDED_TOOLS = frozenset({"initiate_ai_call"})

_LITERAL_TYPES = frozenset({"string", "integer", "number", "boolean"})


def _el_property(schema: dict[str, Any], name: str) -> dict[str, Any]:
    """Convert one OpenAI/JSON-schema property to ElevenLabs' schema dialect.

    ElevenLabs needs every LLM-filled property to carry a description, has no
    ``items`` on literals and only allows ``enum`` on strings.
    """
    kind = schema.get("type", "string")
    description = (schema.get("description") or "").strip() or f"The {name.replace('_', ' ')}."
    if kind == "object":
        return {
            "type": "object",
            "description": description,
            "properties": {
                k: _el_property(v, k) for k, v in (schema.get("properties") or {}).items()
            },
            "required": list(schema.get("required") or []),
        }
    if kind == "array":
        return {
            "type": "array",
            "description": description,
            "items": _el_property(schema.get("items") or {"type": "string"}, f"{name} item"),
        }
    if kind not in _LITERAL_TYPES:
        kind = "string"
    prop: dict[str, Any] = {"type": kind, "description": description}
    if kind == "string" and schema.get("enum"):
        prop["enum"] = [str(v) for v in schema["enum"]]
    return prop


def tool_url(base_url: str, tool_name: str) -> str:
    """Veerox webhook URL for a tool (routers/elevenlabs_webhooks.py serves these)."""
    return f"{base_url.rstrip('/')}/{tool_name.replace('_', '-')}"


def _function_schemas() -> list[dict[str, Any]]:
    """(name, description, parameters) for every tool an ElevenLabs agent gets."""
    from apps.api.core import whatsapp_trigger  # noqa: PLC0415
    from apps.api.core.tools import TOOL_DEFINITIONS  # noqa: PLC0415

    out: list[dict[str, Any]] = []
    for definition in TOOL_DEFINITIONS:
        fn = definition.get("function", definition)
        if fn["name"] not in EXCLUDED_TOOLS:
            out.append(fn)
    from apps.api.channels.voice.compliance import RECORDING_CONSENT_TOOL  # noqa: PLC0415

    out.append(RECORDING_CONSENT_TOOL)  # refused server-side unless the org's policy asks for consent
    if whatsapp_trigger.is_enabled():  # same condition as the OpenAI voice path
        out.append(whatsapp_trigger.SEND_WHATSAPP_DETAILS_TOOL)
    return out


def build_tool_configs(
    base_url: str,
    request_headers: dict[str, Any] | None = None,
    response_timeout_secs: int = 20,
) -> list[dict[str, Any]]:
    """ElevenLabs ``tool_config`` objects for POST/PATCH /v1/convai/tools.

    Each body = the model's parameters + the context fields ElevenLabs fills
    from dynamic variables. ``request_headers`` carries the webhook auth
    header (set in step 5).
    """
    configs: list[dict[str, Any]] = []
    for fn in _function_schemas():
        params = fn.get("parameters") or {}
        body = _el_property({**params, "type": "object"}, fn["name"])
        body["description"] = f"Arguments for {fn['name']}."
        body["properties"].update(context_body_properties())
        api_schema: dict[str, Any] = {
            "url": tool_url(base_url, fn["name"]),
            "method": "POST",
            "request_body_schema": body,
        }
        if request_headers:
            api_schema["request_headers"] = dict(request_headers)
        configs.append(
            {
                "type": "webhook",
                "name": fn["name"],
                "description": fn.get("description") or fn["name"],
                "response_timeout_secs": response_timeout_secs,
                "api_schema": api_schema,
            }
        )
    return configs
