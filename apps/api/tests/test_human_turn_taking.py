"""VOICE_HUMAN_TURN_TAKING: a caller who says "wait" is not answered; a short real interruption stops the agent."""

from __future__ import annotations

import time

import pytest

from apps.api.channels.voice import adapter, turn_controller
from apps.api.channels.voice.local_vad import FRAME_SAMPLES, LocalVAD
from apps.api.config import settings


@pytest.mark.parametrize(
    "text",
    [
        "wait", "Ruko ji", "ek minute", "wait 2 minute", "ruko 2 minute", "pehle meri baat suno",
        "listen to me first", "hold on", "mujhe bolne do", "ek second ruko", "मेरी बात सुनो", "रुको",
        "पहले मेरी बात सुनिए",
    ],
)
def test_requests_to_wait_are_recognised(text: str) -> None:
    assert turn_controller.thinking_cue(text)


@pytest.mark.parametrize(
    "text", ["wait, what is the price?", "haan theek hai", "what is whatsapp automation", "campaign kaise banate hain", "ok"]
)
def test_ordinary_turns_are_not_wait_requests(text: str) -> None:
    assert not turn_controller.thinking_cue(text)


def _state() -> adapter.CallState:
    state = adapter.CallState(user_id=None, conversation_id=None, org_id=None, provider="plivo")  # type: ignore[arg-type]
    state.reply_pending = True
    return state


async def test_a_wait_request_drops_the_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "voice_human_turn_taking", True)
    state = _state()
    state.utterance_text = "ruko ji"
    assert await adapter._caller_asked_to_wait(state) is True
    assert state.reply_pending is False


async def test_a_normal_question_is_still_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "voice_human_turn_taking", True)
    state = _state()
    state.utterance_text = "whatsapp automation kya hai"
    assert await adapter._caller_asked_to_wait(state) is False
    assert state.reply_pending is True


async def test_a_short_turn_waits_for_its_transcript_then_honours_the_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "voice_human_turn_taking", True)
    monkeypatch.setattr(settings, "voice_wait_request_transcript_ms", 600)
    state = _state()
    now = time.monotonic()
    state.t_speech_started, state.t_speech_stopped = now - 0.6, now
    state.transcripts_outstanding = 1

    async def _arrives() -> None:
        import asyncio

        await asyncio.sleep(0.2)
        state.pending_user_transcript = "ek minute ruko"
        state.pending_utt = state.utt_seq
        state.transcripts_outstanding = 0

    import asyncio

    task = asyncio.create_task(_arrives())
    assert await adapter._caller_asked_to_wait(state) is True
    await task
    assert state.reply_pending is False


async def test_a_long_turn_with_no_text_is_not_held_up(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "voice_human_turn_taking", True)
    state = _state()
    now = time.monotonic()
    state.t_speech_started, state.t_speech_stopped = now - 5.0, now
    state.transcripts_outstanding = 1
    started = time.monotonic()
    assert await adapter._caller_asked_to_wait(state) is False
    assert time.monotonic() - started < 0.3  # a long turn does not pay the wait


def _loud_frame_b64() -> str:
    import base64

    # mu-law 0x0A is a loud negative sample; a run of them is well above the noise floor
    return base64.b64encode(bytes([0x0A] * FRAME_SAMPLES)).decode()


def test_confident_speech_over_a_whole_utterance_counts_even_after_it_ends() -> None:
    vad = LocalVAD()
    vad.mark_utterance()
    for _ in range(40):  # 0.8 s of loud speech
        vad.feed(_loud_frame_b64())
    quiet = __import__("base64").b64encode(bytes([0xFF] * FRAME_SAMPLES)).decode()
    for _ in range(10):
        vad.feed(quiet)
    assert vad.sustained(0.4) is False  # the unbroken run has ended...
    assert vad.utterance_confident(adapter.NATIVE_BARGE_IN_HUMAN_MIN_SECONDS) is True  # ...but the utterance was real


def test_the_flag_is_off_by_default() -> None:
    from apps.api.config import Settings

    assert Settings.model_fields["voice_human_turn_taking"].default is False
