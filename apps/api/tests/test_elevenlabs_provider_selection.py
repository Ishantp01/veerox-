"""Voice provider selection: no silent fallback (item 8) + platform-admin-only switches (item 7)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from apps.api.channels.voice.providers.factory import (
    UnavailableProvider,
    VoiceProviderNotConfigured,
    get_provider_for_org,
)
from apps.api.channels.voice.providers.openai_provider import OpenAIRealtimeProvider
from apps.api.config import settings
from apps.api.deps import verify_platform_admin
from apps.api.routers.admin import router as admin_router


def _org(**fields) -> SimpleNamespace:
    base = {
        "id": uuid.uuid4(),
        "voice_agent_provider": "elevenlabs_agents",
        "elevenlabs_api_key_encrypted": None,
        "elevenlabs_agent_id": "agent_1",
        "elevenlabs_phone_number_id": "pn_1",
        "elevenlabs_telephony": "twilio",
    }
    base.update(fields)
    return SimpleNamespace(**base)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", True)
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", "k")
    monkeypatch.setattr(settings, "elevenlabs_agents_phone_number_id", None)


def _select(org) -> object:
    return get_provider_for_org(org, None, None)


# --- item 8 ---------------------------------------------------------------


def test_configured_org_gets_elevenlabs() -> None:
    assert _select(_org()).name == "elevenlabs_agents"
    assert not isinstance(_select(_org()), UnavailableProvider)


def test_kill_switch_off_always_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_enabled", False)
    assert isinstance(_select(_org(elevenlabs_agent_id=None)), OpenAIRealtimeProvider)


def test_openai_org_unaffected() -> None:
    assert isinstance(_select(_org(voice_agent_provider="openai_realtime")), OpenAIRealtimeProvider)


@pytest.mark.parametrize(
    ("fields", "missing"),
    [
        ({"elevenlabs_agent_id": None}, "synced agent"),
        ({"elevenlabs_phone_number_id": None}, "calling number"),
    ],
)
async def test_misconfigured_org_fails_loudly_not_openai(fields: dict, missing: str) -> None:
    provider = _select(_org(**fields))
    assert isinstance(provider, UnavailableProvider)
    with pytest.raises(VoiceProviderNotConfigured, match=missing):
        await provider.initiate_call(to_e164="+91", answer_url="", org_id=uuid.uuid4())


async def test_missing_key_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "elevenlabs_agents_api_key", None)
    provider = _select(_org())
    with pytest.raises(VoiceProviderNotConfigured, match="API key"):
        await provider.initiate_call(to_e164="+91", answer_url="", org_id=uuid.uuid4())


def test_not_configured_is_a_runtime_error_for_existing_callers() -> None:
    # campaign_dialer / follow_up_dispatcher / admin catch (httpx.HTTPError, RuntimeError).
    assert issubclass(VoiceProviderNotConfigured, RuntimeError)


# --- item 7 ---------------------------------------------------------------


def _route_dependencies(path: str, method: str) -> set:
    for route in admin_router.routes:
        if getattr(route, "path", "").endswith(path) and method in getattr(route, "methods", set()):
            return {d.call for d in route.dependant.dependencies}
    raise AssertionError(f"route {method} {path} not found")


@pytest.mark.parametrize("path", ["/settings/voice-provider", "/settings/elevenlabs-number"])
def test_switches_require_platform_admin(path: str) -> None:
    assert verify_platform_admin in _route_dependencies(path, "PUT")


def test_reading_the_number_stays_open_to_org_admins() -> None:
    assert verify_platform_admin not in _route_dependencies("/settings/elevenlabs-number", "GET")


async def test_unauthenticated_switch_refused(client: AsyncClient) -> None:
    r = await client.put(
        "/admin/settings/voice-provider", json={"voice_agent_provider": "elevenlabs_agents"}
    )
    assert r.status_code in (401, 403)
