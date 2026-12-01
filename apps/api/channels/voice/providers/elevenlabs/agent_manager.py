"""ElevenLabs Agent lifecycle — create, sync and update agents from Veerox scripts.

Veerox is the authoritative store. When an org's voice script changes, call
``sync_agent`` to push the new version to ElevenLabs and record the external
agent_id on the ``VoiceAgent`` row.

Tools are workspace-level ElevenLabs resources attached to agents by ID
(``conversation_config.agent.prompt.tool_ids``). Their config is the same for
every org (tenant context arrives through dynamic variables, see
``tool_registry.py``), so ``upsert_tools`` keeps one set per ElevenLabs
workspace, matched by name + our webhook URL, and updates it in place.

See ELEVENLABS_AGENTS_INTEGRATION.md for rollback instructions.
"""

from __future__ import annotations

from typing import Any

import structlog

from apps.api.channels.voice.providers.elevenlabs import client as el_client
from apps.api.channels.voice.providers.elevenlabs.tool_registry import (
    DYNAMIC_VARIABLE_PLACEHOLDERS,
    TOOL_TOKEN_VARIABLE,
    build_tool_configs,
    tool_request_headers,
)

logger = structlog.get_logger(__name__)

# Built-in system tool: lets the agent hang up (there is no hang-up API).
# Blank description = ElevenLabs' default end-call prompt.
END_CALL_BUILT_IN_TOOL: dict[str, Any] = {
    "type": "system",
    "name": "end_call",
    "description": "",
    "params": {"system_tool_type": "end_call"},
}


# Short acknowledgements a caller says while the agent is talking. Without
# this list ElevenLabs treats a lone "okay"/"haan" as an interruption: the
# agent stops mid-sentence and answers the "okay". Hinglish callers use both
# scripts, so Latin and Devanagari forms are listed. ElevenLabs' own default
# terms are kept too (merge_with_default_ignore_terms).
BACKCHANNEL_IGNORE_TERMS: list[str] = [
    "ok", "okay", "okk", "hmm", "hm", "haan", "haa", "han", "ha", "ji", "haan ji", "ji haan",
    "achha", "acha", "accha", "theek hai", "thik hai", "theek", "sahi", "right", "yes", "yeah",
    "sure", "alright", "got it",
    "हाँ", "हां", "हाँ जी", "जी", "जी हाँ", "ठीक है", "ठीक", "अच्छा", "ओके", "हम्म", "सही",
]


def _build_agent_payload(
    name: str,
    system_prompt: str,
    first_message: str | None,
    voice_id: str | None,
    language: str = "hi",
    tool_ids: list[str] | None = None,
    tool_token: str | None = None,
    audio_format: str | None = None,
) -> dict[str, Any]:
    """Build the ElevenLabs agent create/update payload.

    Field paths verified against POST /v1/convai/agents/create (2026-12-01).
    """
    prompt: dict[str, Any] = {
        "prompt": system_prompt,
        "built_in_tools": {"end_call": dict(END_CALL_BUILT_IN_TOOL)},
    }
    if tool_ids is not None:
        prompt["tool_ids"] = list(tool_ids)
    placeholders: dict[str, str] = dict(DYNAMIC_VARIABLE_PLACEHOLDERS)
    if tool_token:
        # The agent is per org, so its placeholder is that org's token —
        # what inbound calls (no initiation data) authenticate tools with.
        placeholders[TOOL_TOKEN_VARIABLE] = tool_token

    payload: dict[str, Any] = {
        "name": name,
        # Per-call overrides the Plivo bridge sends (stream_bridge.py): the same
        # instructions the OpenAI agent gets for this call, and the org greeting.
        "platform_settings": {
            "overrides": {
                "conversation_config_override": {
                    "agent": {"prompt": {"prompt": True}, "first_message": True, "language": True}
                }
            }
        },
        "conversation_config": {
            "turn": {
                "interruption_ignore_terms": list(BACKCHANNEL_IGNORE_TERMS),
                "merge_with_default_ignore_terms": True,
            },
            "agent": {
                "prompt": prompt,
                "language": language,
                # Defaults for our per-call variables so inbound calls (no
                # initiation data) still resolve every {{var}} tools reference.
                "dynamic_variables": {"dynamic_variable_placeholders": placeholders},
            },
        },
    }
    if first_message:
        payload["conversation_config"]["agent"]["first_message"] = first_message
    tts: dict[str, Any] = {}
    if voice_id:
        tts["voice_id"] = voice_id
    if audio_format:
        # Plivo-via-Veerox streams μ-law 8 kHz both ways (stream_bridge.py).
        tts["agent_output_audio_format"] = audio_format
        payload["conversation_config"]["asr"] = {"user_input_audio_format": audio_format}
    if tts:
        payload["conversation_config"]["tts"] = tts
    return payload


def _tool_name_and_url(tool: dict[str, Any]) -> tuple[str, str]:
    config = tool.get("tool_config") or {}
    return config.get("name") or "", (config.get("api_schema") or {}).get("url") or ""


async def upsert_tools(
    api_key: str,
    tool_webhook_base_url: str,
    request_headers: dict[str, Any] | None = None,
) -> list[str]:
    """Create or update Veerox's webhook tools in the key's workspace. Returns tool IDs.

    A workspace tool is "ours" when its name matches and its URL is the one we
    would generate — so unrelated tools that share a name are never touched.
    """
    configs = build_tool_configs(tool_webhook_base_url, request_headers=request_headers)
    wanted_urls = {c["name"]: c["api_schema"]["url"] for c in configs}

    existing: dict[str, str] = {}
    for tool in await el_client.list_tools(api_key):
        name, url = _tool_name_and_url(tool)
        if name in wanted_urls and url == wanted_urls[name] and tool.get("id"):
            existing.setdefault(name, tool["id"])

    tool_ids: list[str] = []
    for config in configs:
        tool_id = existing.get(config["name"])
        if tool_id:
            await el_client.update_tool(api_key, tool_id, config)
        else:
            tool_id = await el_client.create_tool(api_key, config)
        tool_ids.append(tool_id)
    logger.info(
        "elevenlabs_tools_upserted",
        created=len(configs) - len(existing),
        updated=len(existing),
    )
    return tool_ids


async def sync_agent(
    api_key: str,
    external_agent_id: str | None,
    name: str,
    system_prompt: str,
    first_message: str | None,
    voice_id: str | None,
    language: str,
    tool_webhook_base_url: str | None,
    tool_token: str | None = None,
    audio_format: str | None = None,
) -> str:
    """Upsert tools, then create or update the ElevenLabs agent. Returns the external agent_id.

    With ``tool_webhook_base_url`` None the agent's tool list is left as it is.
    ``tool_token`` is the org's tool-call token (``tool_registry.tool_token``);
    tools are only attached when it is set, since without it every call fails.
    Raises on API failure.
    """
    tool_ids: list[str] | None = None
    if tool_webhook_base_url:
        if not tool_token:
            raise RuntimeError("ELEVENLABS_AGENTS_TOOL_SECRET is not set; tools can't authenticate")
        tool_ids = await upsert_tools(api_key, tool_webhook_base_url, tool_request_headers())

    payload = _build_agent_payload(
        name=name,
        system_prompt=system_prompt,
        first_message=first_message,
        voice_id=voice_id,
        language=language,
        tool_ids=tool_ids,
        tool_token=tool_token,
        audio_format=audio_format,
    )

    if external_agent_id:
        await el_client.update_agent(api_key, external_agent_id, payload)
        return external_agent_id
    result = await el_client.create_agent(api_key, payload)
    agent_id: str = result.get("agent_id") or result.get("id") or ""
    if not agent_id:
        raise RuntimeError(f"ElevenLabs create_agent returned no agent_id: {result}")
    return agent_id
