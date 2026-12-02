"""ElevenLabs webhook tool definitions + upsert/sync (mocked HTTP)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from apps.api.channels.voice.providers.elevenlabs import agent_manager
from apps.api.channels.voice.providers.elevenlabs.tool_registry import (
    CONTEXT_FIELDS,
    build_tool_configs,
)
from apps.api.config import settings
from apps.api.core.tools import TOOL_DEFINITIONS
from apps.api.routers.elevenlabs_webhooks import router

BASE = "https://api.elevenlabs.io/v1"
HOOK = "https://veerox.test/webhooks/elevenlabs/tools"


@pytest.fixture(autouse=True)
def _details_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    for attr in (
        "whatsapp_details_demo_link",
        "whatsapp_details_pricing",
        "whatsapp_details_features",
    ):
        monkeypatch.setattr(settings, attr, None)


def _by_name() -> dict[str, dict]:
    return {c["name"]: c for c in build_tool_configs(HOOK)}


# --- definitions ----------------------------------------------------------


def test_every_tool_except_initiate_ai_call_is_exposed() -> None:
    expected = {d["function"]["name"] for d in TOOL_DEFINITIONS} - {"initiate_ai_call"} | {"recording_consent"}
    assert set(_by_name()) == expected


def test_send_whatsapp_details_only_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "send_whatsapp_details" not in _by_name()
    monkeypatch.setattr(settings, "whatsapp_details_pricing", "Our pricing...")
    assert "send_whatsapp_details" in _by_name()


def test_every_tool_url_is_served_by_the_webhook_router(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "whatsapp_details_pricing", "x")
    served = {route.path for route in router.routes}
    for config in build_tool_configs(HOOK):
        path = "/webhooks/elevenlabs/tools/" + config["api_schema"]["url"].rsplit("/", 1)[1]
        assert path in served, config["name"]


def test_body_has_model_params_and_context_fields() -> None:
    body = _by_name()["book_appointment"]["api_schema"]["request_body_schema"]
    assert body["type"] == "object"
    assert body["required"] == ["date", "time"]
    assert body["properties"]["date"]["type"] == "string"
    assert body["properties"]["date"]["description"]
    for field, variable in CONTEXT_FIELDS.items():
        assert body["properties"][field] == {"type": "string", "dynamic_variable": variable}


def test_enum_boolean_and_nested_array_converted() -> None:
    tools = _by_name()
    urgency = tools["transfer_to_human"]["api_schema"]["request_body_schema"]["properties"][
        "urgency"
    ]
    assert urgency["enum"] == ["low", "medium", "high"]
    interested = tools["qualify_lead"]["api_schema"]["request_body_schema"]["properties"][
        "interested"
    ]
    assert interested["type"] == "boolean"
    buttons = tools["send_whatsapp_template"]["api_schema"]["request_body_schema"]["properties"][
        "button_values"
    ]
    assert buttons["type"] == "array"
    assert buttons["items"]["type"] == "object"
    assert buttons["items"]["required"] == ["index", "value"]
    assert buttons["items"]["properties"]["index"]["type"] == "integer"
    body_params = tools["send_whatsapp_template"]["api_schema"]["request_body_schema"][
        "properties"
    ]["body_params"]
    assert body_params["items"]["type"] == "string" and body_params["items"]["description"]


def test_request_headers_passed_through() -> None:
    config = build_tool_configs(HOOK, request_headers={"X-Secret": {"secret_id": "s1"}})[0]
    assert config["api_schema"]["request_headers"] == {"X-Secret": {"secret_id": "s1"}}


def test_agent_payload_attaches_tools_by_id_and_end_call() -> None:
    payload = agent_manager._build_agent_payload("n", "p", "hi", "v1", "hi", tool_ids=["t1", "t2"])
    prompt = payload["conversation_config"]["agent"]["prompt"]
    assert prompt["tool_ids"] == ["t1", "t2"]
    assert prompt["built_in_tools"]["end_call"]["params"] == {"system_tool_type": "end_call"}
    assert "tools" not in prompt
    assert payload["conversation_config"]["tts"] == {"voice_id": "v1"}


# --- upsert + sync --------------------------------------------------------


@respx.mock
async def test_upsert_updates_ours_and_creates_missing() -> None:
    names = list(_by_name())
    ours = {
        "id": "t_capture",
        "tool_config": {"name": "capture_lead", "api_schema": {"url": f"{HOOK}/capture-lead"}},
    }
    same_name_other_url = {
        "id": "t_foreign",
        "tool_config": {
            "name": "book_appointment",
            "api_schema": {"url": "https://elsewhere/book"},
        },
    }
    respx.get(f"{BASE}/convai/tools").mock(
        side_effect=[
            httpx.Response(200, json={"tools": [ours], "has_more": True, "next_cursor": "c2"}),
            httpx.Response(200, json={"tools": [same_name_other_url], "has_more": False}),
        ]
    )
    update = respx.patch(f"{BASE}/convai/tools/t_capture").mock(
        return_value=httpx.Response(200, json={})
    )
    created = iter(f"new_{i}" for i in range(100))
    create = respx.post(f"{BASE}/convai/tools").mock(
        side_effect=lambda request: httpx.Response(200, json={"id": next(created)})
    )

    ids = await agent_manager.upsert_tools("k", HOOK)

    assert len(ids) == len(names)
    assert ids[names.index("capture_lead")] == "t_capture"
    assert update.call_count == 1
    assert create.call_count == len(names) - 1  # foreign book_appointment untouched -> ours created
    assert "t_foreign" not in ids
    created_names = {json.loads(c.request.content)["tool_config"]["name"] for c in create.calls}
    assert "book_appointment" in created_names


@respx.mock
async def test_sync_creates_agent_with_tool_ids() -> None:
    respx.get(f"{BASE}/convai/tools").mock(
        return_value=httpx.Response(200, json={"tools": [], "has_more": False})
    )
    counter = iter(range(100))
    respx.post(f"{BASE}/convai/tools").mock(
        side_effect=lambda request: httpx.Response(200, json={"id": f"t{next(counter)}"})
    )
    create_agent = respx.post(f"{BASE}/convai/agents/create").mock(
        return_value=httpx.Response(200, json={"agent_id": "agent_new"})
    )

    agent_id = await agent_manager.sync_agent(
        api_key="k",
        external_agent_id=None,
        name="Pilot",
        system_prompt="Be helpful",
        first_message="Namaste",
        voice_id=None,
        language="hi",
        tool_webhook_base_url=HOOK,
        tool_token="tok_org",
    )

    assert agent_id == "agent_new"
    prompt = json.loads(create_agent.calls.last.request.content)["conversation_config"]["agent"][
        "prompt"
    ]
    assert prompt["tool_ids"] == [f"t{i}" for i in range(len(_by_name()))]


# --- step 5: tool-call auth wiring ----------------------------------------


def test_agent_placeholder_carries_org_token() -> None:
    payload = agent_manager._build_agent_payload("n", "p", None, None, tool_token="tok_org")
    placeholders = payload["conversation_config"]["agent"]["dynamic_variables"][
        "dynamic_variable_placeholders"
    ]
    assert placeholders["secret__veerox_tool_token"] == "tok_org"


async def test_sync_with_tools_requires_token() -> None:
    with pytest.raises(RuntimeError, match="TOOL_SECRET"):
        await agent_manager.sync_agent(
            api_key="k",
            external_agent_id="a",
            name="n",
            system_prompt="p",
            first_message=None,
            voice_id=None,
            language="hi",
            tool_webhook_base_url=HOOK,
            tool_token=None,
        )


@respx.mock
async def test_upserted_tools_send_token_header_from_secret_variable() -> None:
    respx.get(f"{BASE}/convai/tools").mock(
        return_value=httpx.Response(200, json={"tools": [], "has_more": False})
    )
    create = respx.post(f"{BASE}/convai/tools").mock(
        return_value=httpx.Response(200, json={"id": "t"})
    )
    respx.patch(f"{BASE}/convai/agents/a").mock(return_value=httpx.Response(200, json={}))
    await agent_manager.sync_agent(
        api_key="k",
        external_agent_id="a",
        name="n",
        system_prompt="p",
        first_message=None,
        voice_id=None,
        language="hi",
        tool_webhook_base_url=HOOK,
        tool_token="tok",
    )
    headers = json.loads(create.calls.last.request.content)["tool_config"]["api_schema"][
        "request_headers"
    ]
    assert headers == {"X-Veerox-Tool-Token": {"variable_name": "secret__veerox_tool_token"}}


@respx.mock
async def test_outbound_call_passes_org_token(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid
    from types import SimpleNamespace

    from apps.api.channels.voice.providers.elevenlabs.provider import ElevenLabsAgentsProvider
    from apps.api.channels.voice.providers.elevenlabs.tool_registry import tool_token

    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", "m")
    route = respx.post(f"{BASE}/convai/twilio/outbound-call").mock(
        return_value=httpx.Response(200, json={"success": True, "conversation_id": "c"})
    )
    org = SimpleNamespace(
        id=uuid.uuid4(),
        elevenlabs_api_key_encrypted=None,
        elevenlabs_agent_id="a",
        elevenlabs_phone_number_id="pn",
        elevenlabs_telephony="twilio",
    )
    await ElevenLabsAgentsProvider(org=org).initiate_call(
        to_e164="+91", answer_url="", org_id=org.id
    )
    sent = json.loads(route.calls.last.request.content)
    variables = sent["conversation_initiation_client_data"]["dynamic_variables"]
    assert variables["secret__veerox_tool_token"] == tool_token(org.id)


async def test_post_call_fails_closed_without_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    from httpx import ASGITransport, AsyncClient
    from fastapi import FastAPI

    monkeypatch.setattr(settings, "elevenlabs_agents_webhook_secret", None)
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post("/webhooks/elevenlabs/post-call", json={"type": "post_call_transcription"})
    assert r.status_code == 503


async def test_post_call_bad_signature_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    from httpx import ASGITransport, AsyncClient
    from fastapi import FastAPI

    monkeypatch.setattr(settings, "elevenlabs_agents_webhook_secret", "whsec")
    app = FastAPI()
    app.include_router(router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/webhooks/elevenlabs/post-call",
            json={},
            headers={"ElevenLabs-Signature": "t=1,v0=bad"},
        )
    assert r.status_code == 403


def test_short_acknowledgements_do_not_interrupt_the_agent() -> None:
    turn = agent_manager._build_agent_payload("n", "p", None, None)["conversation_config"]["turn"]
    assert turn["merge_with_default_ignore_terms"] is True
    for word in ("okay", "haan", "hmm", "achha", "ji", "theek hai", "हाँ", "ठीक है"):
        assert word in turn["interruption_ignore_terms"]
