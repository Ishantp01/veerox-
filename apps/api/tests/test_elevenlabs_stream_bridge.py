"""Plivo Voice API ⇄ ElevenLabs agent bridge ("plivo_stream")."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import respx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from apps.api.channels.voice.providers import factory
from apps.api.channels.voice.providers.elevenlabs import agent_manager, stream_bridge
from apps.api.config import settings
from apps.api.core.org_credentials import PlivoCredentials
from apps.api.db.models import Org

ORG = uuid.uuid4()


@pytest.fixture(autouse=True)
def _configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", True)
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", "master")
    monkeypatch.setattr(settings, "public_base_url", "https://api.veerox.test")


def _org(**fields: Any) -> SimpleNamespace:
    base = {
        "id": ORG,
        "voice_agent_provider": "elevenlabs_agents",
        "elevenlabs_telephony": "plivo_stream",
        "elevenlabs_agent_id": "agent_default",
        "elevenlabs_api_key_encrypted": None,
        "elevenlabs_phone_number_id": None,
    }
    base.update(fields)
    return SimpleNamespace(**base)


# --- signed stream URL ----------------------------------------------------


def _params(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query, keep_blank_values=True).items()}


def test_stream_url_is_signed_and_tamper_evident() -> None:
    url = stream_bridge.stream_url(
        call_uuid="c1",
        org_id=str(ORG),
        agent="agent_a",
        caller="+919800000001",
        campaign_target_id=None,
    )
    assert url.startswith("wss://api.veerox.test/voice/elevenlabs-stream?")
    params = _params(url)
    sig = params.pop("sig")
    assert stream_bridge.verify_stream_signature(params, sig)
    assert not stream_bridge.verify_stream_signature({**params, "agent": "agent_other"}, sig)
    assert not stream_bridge.verify_stream_signature({**params, "org_id": str(uuid.uuid4())}, sig)


# --- answer routing -------------------------------------------------------


@pytest.fixture
def org_lookup(monkeypatch: pytest.MonkeyPatch):
    holder: dict[str, Any] = {"org": _org(), "agents": {"agent_default", "agent_test"}}

    async def fake(org_id):
        return holder["org"], holder["agents"]

    monkeypatch.setattr(stream_bridge, "_org_agent_ids", fake)
    return holder


async def _answer(**kw: Any) -> str | None:
    args = {
        "org_id": str(ORG),
        "call_uuid": "c1",
        "caller": "+919800000001",
        "campaign_target_id": None,
        "test_agent": None,
    }
    args.update(kw)
    return await stream_bridge.answer_xml(**args)


async def test_org_on_plivo_stream_gets_bridge_xml(org_lookup) -> None:
    xml = await _answer()
    assert "/voice/elevenlabs-stream?" in xml
    assert "agent=agent_default" in xml
    assert 'contentType="audio/x-mulaw;rate=8000"' in xml


@pytest.mark.parametrize(
    "fields", [{"voice_agent_provider": "openai_realtime"}, {"elevenlabs_telephony": "sip_trunk"}]
)
async def test_other_orgs_keep_normal_path(org_lookup, fields: dict) -> None:
    org_lookup["org"] = _org(**fields)
    assert await _answer() is None


async def test_kill_switch_keeps_normal_path(org_lookup, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", False)
    assert await _answer() is None


async def test_test_call_routes_even_when_org_on_openai(org_lookup) -> None:
    org_lookup["org"] = _org(voice_agent_provider="openai_realtime")
    xml = await _answer(test_agent="agent_test")
    assert "agent=agent_test" in xml


async def test_foreign_test_agent_refused(org_lookup) -> None:
    xml = await _answer(test_agent="agent_someone_else")
    assert "<Hangup/>" in xml and "elevenlabs-stream" not in xml


async def test_missing_setup_says_so_and_hangs_up(
    org_lookup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_tool_secret", None)
    xml = await _answer()
    assert "<Hangup/>" in xml and "elevenlabs-stream" not in xml


# --- the bridge -----------------------------------------------------------


class FakeAgent:
    """Stands in for the ElevenLabs agent socket; reacts to what the bridge sends."""

    def __init__(self, *, end_after_pong: bool) -> None:
        self.sent: list[dict[str, Any]] = []
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.end_after_pong = end_after_pong
        self.closed = False

    async def __aenter__(self) -> "FakeAgent":
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.closed = True

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.sent.append(msg)
        if msg.get("type") == "conversation_initiation_client_data":
            await self.incoming.put(
                json.dumps(
                    {
                        "type": "conversation_initiation_metadata",
                        "conversation_initiation_metadata_event": {
                            "conversation_id": "conv_9",
                            "user_input_audio_format": "ulaw_8000",
                            "agent_output_audio_format": "ulaw_8000",
                        },
                    }
                )
            )
        elif "user_audio_chunk" in msg:
            await self.incoming.put(
                json.dumps(
                    {"type": "audio", "audio_event": {"audio_base_64": "AAAA", "event_id": 1}}
                )
            )
            await self.incoming.put(
                json.dumps({"type": "interruption", "interruption_event": {"event_id": 1}})
            )
            await self.incoming.put(
                json.dumps({"type": "ping", "ping_event": {"event_id": 7, "ping_ms": 10}})
            )
        elif msg.get("type") == "pong" and self.end_after_pong:
            await self.incoming.put(None)  # agent ended the call (end_call)

    def __aiter__(self) -> "FakeAgent":
        return self

    async def __anext__(self) -> str:
        msg = await self.incoming.get()
        if msg is None:
            raise StopAsyncIteration
        return msg


@pytest.fixture
def bridge_env(monkeypatch: pytest.MonkeyPatch):
    env: dict[str, Any] = {"hangups": [], "saved": []}

    async def signed(api_key, agent_id):
        env["signed_for"] = agent_id
        return "wss://fake"

    async def load_org(org_id):
        return _org(voice_greeting="Namaste, main Veerox ki AI assistant hoon.")

    async def hangup(org, call_uuid):
        env["hangups"].append(call_uuid)
        return "ok"

    async def save_later(api_key, conversation_id):
        env["saved"].append(conversation_id)

    monkeypatch.setattr(stream_bridge.el_client, "get_signed_url", signed)
    monkeypatch.setattr(stream_bridge, "_load_org", load_org)
    monkeypatch.setattr(stream_bridge, "_hangup_plivo", hangup)
    monkeypatch.setattr(stream_bridge, "save_conversation_later", save_later)

    env["live"] = []

    async def write_live(bridge, log):
        while (item := await bridge.live.get()) is not None:
            env["live"].append(item)

    monkeypatch.setattr(stream_bridge, "_write_live_transcript", write_live)

    env["agent_config"] = {
        "platform_settings": {
            "overrides": {
                "conversation_config_override": {
                    "agent": {"prompt": {"prompt": True}, "first_message": True}
                }
            }
        }
    }

    async def get_agent(api_key, agent_id, log):
        return env["agent_config"]

    async def agent_script(org_id, agent_id):
        return SimpleNamespace(content="Script text")

    async def build_instructions(bridge, script):
        env["instructions_for"] = (bridge.org_id, bridge.caller, script.content)
        return "FULL OPENAI-STYLE INSTRUCTIONS"

    async def record_seconds(bridge, seconds, log):
        env["metered"] = (bridge.call_uuid, seconds)

    monkeypatch.setattr(stream_bridge, "_safe_get_agent", get_agent)
    monkeypatch.setattr(stream_bridge, "_agent_script", agent_script)
    monkeypatch.setattr(stream_bridge, "_build_instructions", build_instructions)
    monkeypatch.setattr(stream_bridge, "_record_call_seconds", record_seconds)
    monkeypatch.setattr(stream_bridge, "_MAX_TAIL_WAIT_SECONDS", 0.2)

    def use_agent(agent: FakeAgent) -> None:
        env["agent"] = agent
        monkeypatch.setattr(stream_bridge, "_connect_agent", lambda url: agent)

    env["use_agent"] = use_agent
    app = FastAPI()
    app.include_router(stream_bridge.router)
    env["client"] = TestClient(app)
    return env


def _ws_path(agent: str = "agent_default") -> str:
    url = stream_bridge.stream_url(
        call_uuid="call_1",
        org_id=str(ORG),
        agent=agent,
        caller="+919800000001",
        campaign_target_id=None,
    )
    return url.split("api.veerox.test", 1)[1]


def test_bad_signature_rejected(bridge_env) -> None:
    from starlette.websockets import WebSocketDisconnect

    bridge_env["use_agent"](FakeAgent(end_after_pong=True))
    with pytest.raises(WebSocketDisconnect):
        with bridge_env["client"].websocket_connect(_ws_path().replace("sig=", "sig=0")) as ws:
            ws.receive_text()


def test_relays_audio_both_ways_and_hangs_up_when_agent_ends(bridge_env) -> None:
    agent = FakeAgent(end_after_pong=True)
    bridge_env["use_agent"](agent)
    received: list[dict[str, Any]] = []
    with bridge_env["client"].websocket_connect(_ws_path()) as ws:
        ws.send_text(json.dumps({"event": "start", "start": {"streamId": "s1"}}))
        ws.send_text(json.dumps({"event": "media", "media": {"payload": "dXNlcg=="}}))
        received.append(json.loads(ws.receive_text()))
        received.append(json.loads(ws.receive_text()))
        # Plivo keeps the socket open (keepCallAlive) until we hang up the call.
        time.sleep(1.0)

    init = agent.sent[0]
    assert init["type"] == "conversation_initiation_client_data"
    assert init["dynamic_variables"]["org_id"] == str(ORG)
    assert init["dynamic_variables"]["customer_phone"] == "+919800000001"
    assert init["dynamic_variables"]["secret__veerox_tool_token"]
    assert {"user_audio_chunk": "dXNlcg=="} in agent.sent
    assert {"type": "pong", "event_id": 7} in agent.sent
    assert received[0]["event"] == "playAudio"
    assert received[0]["media"] == {
        "contentType": "audio/x-mulaw",
        "sampleRate": 8000,
        "payload": "AAAA",
    }
    assert received[1] == {"event": "clearAudio"}
    assert bridge_env["signed_for"] == "agent_default"
    assert bridge_env["hangups"] == ["call_1"]
    assert bridge_env["saved"] == ["conv_9"]


def test_caller_hangup_closes_agent_without_hanging_up(bridge_env) -> None:
    agent = FakeAgent(end_after_pong=False)
    bridge_env["use_agent"](agent)
    with bridge_env["client"].websocket_connect(_ws_path()) as ws:
        ws.send_text(json.dumps({"event": "start", "start": {"streamId": "s1"}}))
        ws.send_text(json.dumps({"event": "stop"}))
    assert agent.closed
    assert bridge_env["hangups"] == []


# --- outbound dialer, number setting, sync --------------------------------


def test_factory_returns_plivo_dialer_named_elevenlabs() -> None:
    creds = PlivoCredentials(auth_id="MA", auth_token="t")
    provider = factory.get_provider_for_org(_org(), creds, None, plivo_from_number="+912200000000")
    assert isinstance(provider, factory.PlivoStreamElevenLabsProvider)
    assert provider.name == "elevenlabs_agents"


def test_factory_names_missing_plivo_credentials() -> None:
    provider = factory.get_provider_for_org(_org(), None, None)
    assert isinstance(provider, factory.UnavailableProvider)
    assert "Plivo credentials" in provider.reason


def test_sync_sets_ulaw_both_ways() -> None:
    payload = agent_manager._build_agent_payload("n", "p", None, "v1", audio_format="ulaw_8000")
    cc = payload["conversation_config"]
    assert cc["asr"] == {"user_input_audio_format": "ulaw_8000"}
    assert cc["tts"] == {"voice_id": "v1", "agent_output_audio_format": "ulaw_8000"}


async def test_number_setting_accepts_plivo_stream(
    client: AsyncClient, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    org_id = uuid.UUID(settings.default_org_id)
    db_session.add(
        Org(
            id=org_id,
            name="Org",
            elevenlabs_phone_number_id="pn_old",
            elevenlabs_telephony="sip_trunk",
        )
    )
    await db_session.commit()
    from apps.api.routers import admin as admin_router

    monkeypatch.setattr(
        "apps.api.core.org_credentials.resolve_plivo_credentials",
        lambda org: PlivoCredentials(auth_id="MA", auth_token="t"),
    )
    with respx.mock:
        respx.get("https://api.elevenlabs.io/v1/convai/phone-numbers").mock(
            return_value=httpx.Response(200, json=[])
        )
        r = await client.put(
            "/admin/settings/elevenlabs-number",
            headers={"X-Admin-Token": settings.admin_token},
            json={"telephony": "plivo_stream"},
        )
    assert r.status_code == 200, r.text
    assert r.json()["telephony"] == "plivo_stream"
    org = await db_session.get(Org, org_id)
    await db_session.refresh(org)
    assert (org.elevenlabs_telephony, org.elevenlabs_phone_number_id) == ("plivo_stream", None)
    assert admin_router  # imported for the route


def test_sends_openai_parity_instructions_greeting_and_meters(bridge_env) -> None:
    agent = FakeAgent(end_after_pong=True)
    bridge_env["use_agent"](agent)
    with bridge_env["client"].websocket_connect(_ws_path()) as ws:
        ws.send_text(json.dumps({"event": "media", "media": {"payload": "dXNlcg=="}}))
        ws.receive_text()
        ws.receive_text()
        time.sleep(1.0)
    override = agent.sent[0]["conversation_config_override"]["agent"]
    assert override["prompt"] == {"prompt": "FULL OPENAI-STYLE INSTRUCTIONS"}
    assert override["first_message"] == "Namaste, main Veerox ki AI assistant hoon."
    assert bridge_env["instructions_for"] == (ORG, "+919800000001", "Script text")
    call_uuid, seconds = bridge_env["metered"]
    assert call_uuid == "call_1" and seconds >= 0  # metered (fake call is near-instant)


def test_agent_without_override_permission_gets_no_override(bridge_env) -> None:
    bridge_env["agent_config"] = {"platform_settings": {"overrides": {}}}
    agent = FakeAgent(end_after_pong=False)
    bridge_env["use_agent"](agent)
    with bridge_env["client"].websocket_connect(_ws_path()) as ws:
        ws.send_text(json.dumps({"event": "stop"}))
    assert "conversation_config_override" not in agent.sent[0]


def test_sync_allows_per_call_prompt_and_greeting() -> None:
    payload = agent_manager._build_agent_payload("n", "p", None, None)
    agent_overrides = payload["platform_settings"]["overrides"]["conversation_config_override"][
        "agent"
    ]
    assert agent_overrides["prompt"] == {"prompt": True}
    assert agent_overrides["first_message"] is True


# --- filler gate (back-channels must not interrupt the agent) --------------

import base64 as _b64

_LOUD = _b64.b64encode(bytes([0x00, 0x80] * 80)).decode()  # 20 ms of loud speech-like audio
_QUIET = _b64.b64encode(b"\xff" * 160).decode()  # 20 ms of silence


def _frames(payload: str, seconds: float) -> list[str]:
    return [payload] * int(round(seconds / 0.02))


def _run(gate, frames: list[str], *, speaking: bool = True, first_turn: bool = False) -> list[str]:
    out: list[str] = []
    for f in frames:
        out.extend(gate.process(f, agent_speaking=speaking, first_turn=first_turn))
    return out


def test_gate_passes_everything_when_agent_is_silent() -> None:
    gate = stream_bridge._FillerGate()
    frames = _frames(_LOUD, 0.3) + _frames(_QUIET, 0.2)
    assert _run(gate, frames, speaking=False) == frames


def test_gate_drops_a_short_okay_while_agent_speaks() -> None:
    gate = stream_bridge._FillerGate()
    frames = _frames(_QUIET, 0.2) + _frames(_LOUD, 0.4) + _frames(_QUIET, 0.5)  # "okay" ~0.4 s
    out = _run(gate, frames)
    assert len(out) == len(frames)  # timing preserved: one frame out per frame in
    assert _LOUD not in out  # ElevenLabs never hears the "okay"
    assert gate.dropped_bursts == 1 and gate.released == 0


def test_gate_releases_a_real_interruption_from_its_first_syllable() -> None:
    gate = stream_bridge._FillerGate()
    lead = _frames(_QUIET, 0.1)
    speech = _frames(_LOUD, 1.2)
    out = _run(gate, lead + speech)
    assert gate.released == 1
    assert out.count(_LOUD) == len(speech)  # every syllable reaches ElevenLabs, in order
    assert out[len(lead)] == _LOUD


def test_gate_is_stricter_during_the_greeting() -> None:
    gate = stream_bridge._FillerGate()
    # ~1.6 s like "This call is now being recorded" over the first agent turn
    out = _run(gate, _frames(_LOUD, 1.6) + _frames(_QUIET, 0.5), first_turn=True)
    assert _LOUD not in out and gate.dropped_bursts == 1
    gate2 = stream_bridge._FillerGate()
    _run(gate2, _frames(_LOUD, 2.7), first_turn=True)
    assert gate2.released == 1


def test_gate_releases_held_audio_when_the_agent_stops() -> None:
    gate = stream_bridge._FillerGate()
    held = _run(gate, _frames(_LOUD, 0.3))  # caller starts while the agent is finishing
    assert held == []
    out = gate.process(_QUIET, agent_speaking=False, first_turn=False)
    assert out.count(_LOUD) == 15  # nothing the caller said is lost


def test_gate_can_be_turned_off(monkeypatch: pytest.MonkeyPatch, bridge_env) -> None:
    monkeypatch.setattr(settings, "elevenlabs_stream_filler_gate", False)
    agent = FakeAgent(end_after_pong=False)
    bridge_env["use_agent"](agent)
    with bridge_env["client"].websocket_connect(_ws_path()) as ws:
        ws.send_text(json.dumps({"event": "media", "media": {"payload": _LOUD}}))
        ws.receive_text()
        ws.send_text(json.dumps({"event": "stop"}))
    assert {"user_audio_chunk": _LOUD} in agent.sent


def test_transcript_events_become_live_lines() -> None:
    line = stream_bridge._live_line
    assert line({"type": "user_transcript", "user_transcription_event": {"user_transcript": " Haan "}}) == (
        "user",
        "Haan",
    )
    assert line({"type": "agent_response", "agent_response_event": {"agent_response": "Namaste"}}) == (
        "assistant",
        "Namaste",
    )
    assert line(
        {"type": "agent_response_correction", "agent_response_correction_event": {"corrected_agent_response": "Nam"}}
    ) == ("correction", "Nam")
    assert line({"type": "audio"}) is None


async def test_guidance_goes_to_the_agent_as_background_context(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api.core.conversation import voice_decision

    sent: list[dict[str, Any]] = []

    class Socket:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    async def advise(org_id, user_id, conversation_id, text):
        return f"guide: {text}"

    monkeypatch.setattr(voice_decision, "advise_external_agent", advise)
    bridge = stream_bridge._Bridge(
        call_uuid="c", org_id=uuid.uuid4(), agent_id="a", api_key="k", caller="+91", campaign_target_id=""
    )
    bridge.agent_ws, bridge.ids = Socket(), (uuid.uuid4(), uuid.uuid4())

    await stream_bridge._advise(bridge, "busy abhi", stream_bridge.logger)

    assert sent == [{"type": "contextual_update", "text": "guide: busy abhi"}]


async def test_failed_agent_read_is_retried_then_uses_the_last_good_one(monkeypatch: pytest.MonkeyPatch) -> None:
    answers: list[Any] = [RuntimeError("down"), {"id": 1}, RuntimeError("down"), RuntimeError("down")]

    async def get_agent(api_key, agent_id):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(stream_bridge.el_client, "get_agent", get_agent)
    monkeypatch.setattr(stream_bridge, "_agent_settings", {})
    read = stream_bridge._safe_get_agent

    assert await read("k", "a", stream_bridge.logger) == {"id": 1}  # second attempt
    assert await read("k", "a", stream_bridge.logger) == {"id": 1}  # both fail: remembered
    assert answers == []
