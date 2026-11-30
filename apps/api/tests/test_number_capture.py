from apps.api.channels.voice import conversation_state as cs
from apps.api.channels.voice.realtime_bridge import _transcription_config
from apps.api.config import settings
from apps.api.core.phone import normalize_phone, phone_problem


def test_asks_for_phone():
    assert cs.asks_for_phone("Theek hai, apna number bata dijiye?")
    assert cs.asks_for_phone("आप अपना मोबाइल नंबर बताइए")
    assert not cs.asks_for_phone("Main WhatsApp par bhej deta hoon.")
    assert not cs.asks_for_phone("Aapka number 9 8 7 6 5 4 3 2 1 0 hai, sahi hai?")


def test_phone_problem():
    ok = normalize_phone("9876543210", "+91")
    assert phone_problem(ok, "+91") is None
    short = normalize_phone("98765432", "+91")
    bad = phone_problem(short, "+91")
    assert bad and bad["reason"] == "invalid_phone_number" and bad["digits_heard"] == 8
    assert phone_problem(normalize_phone("5876543210", "+91"), "+91")  # not a mobile prefix
    assert phone_problem("+14155552671", "+91") is None  # foreign numbers only need a plausible length


def test_transcription_config(monkeypatch):
    monkeypatch.setattr(settings, "voice_stt_model", "gpt-4o-transcribe")
    cfg = _transcription_config()
    assert cfg["model"] == "gpt-4o-transcribe" and "digits" in cfg["prompt"]
    monkeypatch.setattr(settings, "voice_stt_model", "whisper-1")
    assert "prompt" not in _transcription_config()
