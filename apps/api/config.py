from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


def resolve_env_file() -> Path:
    """The dotenv file to load: the repository's ``.env.local`` (else ``.env``) unless ``VEEROX_ENV_FILE`` names another one.

    A pilot sets ``VEEROX_ENV_FILE`` to its own file so the process reads ONLY that file. Without this the real
    ``.env`` would still be read for every variable the pilot file leaves out, silently lending a pilot the
    real provider credentials."""
    override = os.environ.get("VEEROX_ENV_FILE")
    if override:
        return Path(override).expanduser().resolve()
    root = Path(__file__).resolve().parents[2]
    # Local dev keeps its settings in ``.env.local``; the production server only has ``.env`` (docker-compose env_file).
    local = root / ".env.local"
    return local if local.exists() else root / ".env"


ENV_FILE = resolve_env_file()


class Settings(BaseSettings):
    # Resolve `.env` from the repository root so the API loads the same
    # settings no matter which working directory uvicorn is launched from.
    model_config = SettingsConfigDict(
        env_file=ENV_FILE, env_file_encoding="utf-8", extra="ignore"
    )

    # App
    environment: str = "dev"
    log_level: str = "INFO"
    default_org_id: str = "00000000-0000-0000-0000-000000000001"
    # Required secret for the shared owner-org admin path. Keep it in the
    # repository root `.env` or the process environment; do not rely on a
    # placeholder fallback.
    admin_token: str

    # Dashboard login sessions (server-side, stored in Redis — see
    # apps/api/deps.py's get_current_user). Feature-flagged during rollout so
    # existing X-Admin-Token access keeps working until session auth is
    # verified end-to-end; see docs/plan for phase sequencing.
    session_ttl_seconds: int = 60 * 60 * 24 * 14
    require_session_auth: bool = True

    # Database / Redis
    database_url: str = "postgresql+asyncpg://veerox:veerox@localhost:5432/veerox"
    redis_url: str = "redis://localhost:6379/0"
    # SQLAlchemy's echo=True logs every statement synchronously — measured
    # adding multiple seconds per request locally (blocking console I/O, made
    # worse by non-ASCII AI-generated text tripping the stdlib logging
    # module's cp1252 encode fallback on every line). Opt-in only, never
    # tied to `environment` again.
    db_echo: bool = False
    # Connection pool for the API process (apps/api/db/session.py). 20 + 20 stays under a small RDS's max_connections
    # even with the worker container's own pool; raise only together with the database size.
    db_pool_size: int = 20
    db_max_overflow: int = 20
    # Run the background workers (dialer, dispatchers, aggregators) inside THIS process. docker-compose turns it off
    # for the api container and runs them in the separate `worker` container (apps/api/worker_main.py), so a busy
    # campaign can no longer starve login and live calls on the same event loop.
    run_background_workers: bool = True
    startup_seed_required: bool = False
    test_database_url: str = "sqlite+aiosqlite:///:memory:"

    # Razorpay (plan payments — independent of the manual org license)
    razorpay_key_id: str | None = None
    razorpay_key_secret: str | None = None
    razorpay_webhook_secret: str | None = None
    # When true, an org (other than the owner org) with no active paid plan is
    # sent to the plans screen right after login until it picks one. Off by
    # default so existing license-only clients are never locked out on deploy.
    plan_required_on_login: bool = False

    # OpenAI
    openai_api_key: str | None = None
    openai_chat_model: str = "gpt-4o-mini"
    openai_realtime_model: str = "gpt-4o-realtime-preview"
    openai_realtime_voice: str = "coral"

    # Symmetric key (Fernet, see core/crypto.py) used to encrypt/decrypt
    # per-org secrets stored in the DB — currently just Org.
    # openai_api_key_encrypted, letting an org bring its own OpenAI key
    # instead of billing against the platform's. Generate with
    # `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
    # and keep it in the environment only — never commit it, and never
    # rotate it without a re-encryption migration (existing ciphertext
    # becomes unreadable under a new key).
    secret_encryption_key: str | None = None

    # ElevenLabs — optional TTS swap for voice calls (see
    # channels/voice/elevenlabs_client.py). "openai" (default) keeps calls on
    # OpenAI Realtime's native speech-to-speech, unchanged. "elevenlabs"
    # switches the Realtime session to text-only output (still handles STT,
    # reasoning, tool-calling, turn-taking) and pipes the text through
    # ElevenLabs' streaming TTS instead — real latency/cost tradeoff, opt-in
    # only, never flip this without ELEVENLABS_API_KEY set.
    voice_tts_provider: str = "openai"
    # Live turn-taking: a second OpenAI connection streams partial transcripts of
    # the caller's speech so the agent can tell a filler ("haan", "ok") from a
    # real question while it is still talking (channels/voice/turn_controller.py).
    # Any failure falls back to the older duration-based rules; set false to
    # turn it off entirely (saves the extra connection per call).
    voice_live_turn_detection: bool = True
    # One WhatsApp conversation per customer for life (core/chat_threads.py)
    # instead of a fresh row after 30 idle minutes. Set UNIFIED_WHATSAPP_THREAD=false
    # to restore the old per-session rows if it ever misbehaves.
    unified_whatsapp_thread: bool = True
    # Register each org's Plivo numbers' inbound answer URL at every server
    # start (channels/voice/plivo_provisioning.py). Leave ON in production;
    # set PLIVO_STARTUP_REGISTRATION=false in any dev .env, otherwise starting
    # a dev server re-points the shared Plivo application at the dev ngrok URL.
    plivo_startup_registration: bool = True
    # Pilot mode (ENVIRONMENT=pilot): see apps/api/pilot.py. All inert in every other environment.
    pilot_allowed_numbers: str = ""
    pilot_allowed_emails: str = ""
    pilot_workers_enabled: bool = False
    pilot_allow_provider_config_changes: bool = False
    # Plivo webhook signatures and the media-stream token (channels/voice/signature.py). auto = enforce in pilot mode,
    # off elsewhere; warn logs what would be rejected; enforce rejects; off = legacy behaviour.
    plivo_signature_mode: str = "auto"
    # Token admission expiry. Reconnects require previous-owner cleanup; replay ledgers
    # have fixed capacities and no TTL because Plivo nonces have no signed timestamp.
    plivo_stream_token_ttl_seconds: int = 300
    plivo_stream_token_max_uses: int = 2  # legacy; replaced by exclusive session ownership
    plivo_nonce_ttl_seconds: int = 3600  # legacy setting; never expires replay protection
    # Lifetime of the single-use ticket minted when an outbound call is dialled (it must outlast the ring time).
    plivo_call_ticket_ttl_seconds: int = 180
    # Production safeguards, all off (0 / false) unless an operator turns them on. See channels/voice/capacity.py.
    # Streams one process will carry at once (new streams and new outbound dials are refused beyond it); 0 = no limit.
    voice_max_active_streams: int = 0
    # Hang a call up after this many seconds whatever is happening (a spending and stuck-call safeguard); 0 = never.
    voice_max_call_seconds: int = 0
    # When a call's media stream ends (the caller left, or this process is restarting), also ask the provider to end the
    # call leg so a restart cannot leave a billed, silent line open. A hang-up for an ended call is a harmless 404.
    voice_hangup_on_stream_end: bool = False
    # Replay state outside the pilot: expiring, no initialisation (see signature.strict_state). auto = strict in pilot mode,
    # expiring everywhere else; "strict" / "expiring" force one.
    plivo_replay_state: str = "auto"
    plivo_nonce_expiring_ttl_seconds: int = 86_400
    plivo_stream_lease_seconds: int = 7_200
    plivo_nonce_capacity: int = 100_000
    plivo_stream_capacity: int = 10_000
    # Pilot only: refuse the Nth+1 outbound call/SMS this process is asked to place (0 = no limit).
    pilot_max_outbound_calls: int = 0
    # Ask the telephony provider to end an OUTBOUND call itself after this many seconds of the call (Plivo
    # ``time_limit``, Twilio ``TimeLimit``) and to stop ringing after this many (``ring_timeout`` / ``Timeout``).
    # 0 = send neither, exactly as before. Enforced by the provider, so it holds even if this process dies.
    voice_outbound_time_limit_seconds: int = 0
    voice_outbound_ring_timeout_seconds: int = 0
    pilot_database_name: str = ""
    # Conversation Intelligence Engine (core/conversation/). The per-org
    # switch is Org.conversation_mode; these are global tuning/kill knobs.
    # Voice only ever runs the engine in log-only shadow mode — set
    # CONVERSATION_VOICE_SHADOW=false to stop the extra LLM calls entirely.
    conversation_voice_shadow: bool = True
    # Live voice decisions (Decision Layer). This is only the global ceiling:
    # a call is steered only when its org is ALSO set to voice mode "live"
    # (Org.conversation_voice_mode). CONVERSATION_VOICE_LIVE=false switches it
    # off everywhere without a deploy.
    conversation_voice_live: bool = True
    # How long the reply may wait for a decision before the call just
    # continues exactly as it does today, and the model-call timeout inside it.
    conversation_voice_decision_budget_seconds: float = 1.0
    conversation_voice_llm_timeout_seconds: float = 0.9
    # Silence handling on live-voice calls: after the agent finishes, this many
    # seconds of caller silence trigger a gentle "are you there?"; after
    # CONVERSATION_SILENCE_MAX_CHECKS of those the call enters the
    # connection-issue state. 0 switches silence handling off.
    conversation_silence_check_seconds: float = 15.0
    conversation_silence_max_checks: int = 2
    conversation_llm_timeout_seconds: float = 6.0
    conversation_min_confidence: float = 0.6
    # Phase 7: the mode NEW organizations start in (existing orgs are never
    # touched). "strict_script" keeps today's behaviour; set
    # CONVERSATION_DEFAULT_MODE=human_conversation (or smart_script) once the
    # results justify it. Voice stays "shadow" unless changed per org.
    conversation_default_mode: str = "strict_script"
    voice_live_transcribe_model: str = "gpt-live-transcribe"
    # gpt-live-transcribe streaming delay: minimal|low|medium|high|xhigh —
    # measured ~1s lower lag at "minimal" than the default.
    voice_live_transcribe_delay: str = "minimal"
    # VOICE_LIVE_SHADOW_OWNERSHIP: SHADOW MODE only. Attribute each live delta to a caller turn by arrival time
    # (channels/voice/live_ownership_shadow.py) and log how often that agrees with the item-id rule. It never
    # cuts, delays or changes anything. Off by default. Grace: how long after the commit a turn still accepts
    # deltas; min lag: a delta sooner than this after a new turn starts (and soon after the previous commit) is
    # ambiguous: possibly that turn's tail.
    voice_live_shadow_ownership: bool = False
    voice_live_shadow_grace_ms: int = 1500
    voice_live_shadow_min_lag_ms: int = 500
    # A delta this soon after a new turn starts, while the previous turn was committed within the recency window,
    # could be that turn's tail: it is classed ambiguous (never confirmed, never rejected).
    voice_live_shadow_prev_commit_recency_ms: int = 3000
    # An open turn whose commit never arrives is abandoned after this long without activity, or after the stopped wait
    # following speech_stopped, so later speech is not merged into it.
    voice_live_shadow_open_turn_timeout_ms: int = 20000
    voice_live_shadow_stopped_commit_wait_ms: int = 5000
    # What the agent does when the caller asks a real question while it is still
    # talking. "answer_now" (default): stop and answer straight away (small
    # acknowledgements like "ok" / "theek hai" are ignored either way).
    # "finish_first": pause, say it heard them, finish the point, read their
    # question back, then answer it.
    voice_interruption_mode: str = "answer_now"
    # Silence (ms) the Realtime VAD waits before deciding the caller has finished
    # speaking — the floor on how soon the agent can start answering. 1100 gives a caller
    # room to pause 1-2s mid-thought without being cut off; lower = faster replies but more
    # cut-offs (500 cut people off mid-sentence in test calls).
    voice_vad_silence_ms: int = 1100
    # VOICE_NUMBER_CAPTURE_SILENCE_MS: while the agent has just asked for a phone number, wait this long (instead of
    # VOICE_VAD_SILENCE_MS) before deciding the caller has finished, so digits dictated with pauses are not cut into
    # fragments. Back to normal after the next reply. 0 = off.
    voice_number_capture_silence_ms: int = 2600
    # VOICE_STT_MODEL: the caller-speech transcriber the agent reads. whisper-1 is weak on 8 kHz phone audio, Hinglish
    # and digits; gpt-4o-transcribe is much better. Set VOICE_STT_MODEL=whisper-1 to go back. VOICE_STT_PROMPT biases it.
    voice_stt_model: str = "gpt-4o-transcribe"
    voice_stt_prompt: str = (
        "Phone call in Hindi and English mixed (Hinglish). The caller may say a 10-digit Indian mobile number, "
        "digit by digit; write every number as digits. Names, emails and WhatsApp are common."
    )
    # Native barge-in: the moment the caller starts speaking over the agent (after the greeting guard), stop the
    # agent (response.cancel + clear the provider's playback buffer) instead of running the live-transcript / early-cut
    # judgement. Short acknowledgements are still dropped as backchannel once their transcript arrives, so they
    # never trigger a full reply. Off by default: no live-call validation yet.
    voice_native_barge_in: bool = False
    # VOICE_LATE_TRANSCRIPT_CUT: a short burst of speech over the agent is ignored while it has no text, but the
    # words can arrive 1-2 s later. If they turn out to be a real interruption (2+ words, not a nod or noise)
    # and the agent is still talking, stop it then instead of letting a long answer play on (a live call let one
    # run 24 s after the caller's words had arrived). Off by default: no live-call validation yet.
    voice_late_transcript_cut: bool = False
    # VOICE_COMMIT_TIME_CUT: when the caller's turn is committed while the agent is still talking, decide then (from the
    # speech length and the live text so far) whether it was a real turn, and stop the agent at once if so, instead of
    # holding the reply until the agent's own queued audio has played out or a late live-transcript verdict arrives.
    # Acknowledgements ("haan ji", "theek hai") and short bursts are still left alone. Off by default.
    voice_commit_time_cut: bool = False
    # Greet-first inbound calls: start the cached/live greeting as soon as the call media stream is ready. Real
    # caller speech during the greeting can barge in; acknowledgments and reflexive hellos are handled separately.
    voice_greeting_first_inbound: bool = True
    # Legacy listen-first behavior. Kept as an explicit opt-out for deployments that set greeting-first false.
    voice_listen_first_inbound: bool = False
    # Adaptive endpointing: hold the reply up to ~1s when the caller's text looks
    # unfinished ("haan, mera matlab..."). Off by default — it adds a second of
    # latency whenever a sentence happens to end on a connective word.
    voice_endpoint_hold: bool = False
    # Keep every normal voice reply to two short sentences and stop it opening with the caller's own
    # topic or question read back. Instruction only, on by default: long (~28 s) replies are what
    # makes callers talk over the agent. VOICE_REPLY_BREVITY=false turns it off.
    voice_reply_brevity: bool = True
    # A new turn right after an answer may be the same question again (the transcript of a repeat is often garbled
    # differently each time, so text matching misses it). Instruction only: the model is told not to give the same
    # answer twice. OFF by default (callers who repeat must always get an answer); VOICE_REPEAT_GUARD=true enables it.
    voice_repeat_guard: bool = False
    # When a reply is about to fire but the caller's own transcript has not arrived yet, wait up to
    # this many ms for it (stops the model guessing from raw audio, e.g. "travel" for "products").
    # 0 = off (default); ~2500 is the suggested value to try on a test call. Never waits while the
    # caller is speaking.
    voice_reply_wait_transcript_ms: int = 0
    # Phase 1 voice-pipeline switches (channels/voice/). Instrumentation is
    # log-only and on by default; the two behaviour changes below are OFF so
    # existing calls run exactly as before until each is validated.
    voice_latency_tracking: bool = True
    # Open the next ElevenLabs socket when OpenAI starts a response, instead of
    # when its first text token arrives, so the connect overlaps the model's own
    # first-token time. A socket is never reused across turns.
    voice_elevenlabs_prewarm: bool = False
    # ElevenLabs generation_config.chunk_length_schedule for calls whose org voice profile sets none, e.g. "50,120,160"
    # (1-6 integers, each 50-500; anything else is ignored). Empty = the provider default [120,160,250,290].
    voice_tts_chunk_schedule: str = ""
    # Finish an ElevenLabs turn (flush, drain audio, persist) in a tracked task
    # instead of inside the OpenAI event handler, so a caller who speaks during
    # the audio tail is processed immediately. False = the old inline await.
    voice_nonblocking_tts_finish: bool = False
    # Phase 3 interruption handling. Both OFF: calls cut and answer exactly as before.
    # True sends response.cancel for the response a real interruption cuts off
    # (instead of muting it and waiting for it to finish), drops every late event of a
    # cancelled response by id, persists the interrupted turn, and guards the call with a
    # watchdog + circuit breaker that fall back to mute-and-wait if the cancel misbehaves.
    voice_safe_cancel: bool = False
    # How long a cancel may go without its response.done before it counts as failed.
    voice_cancel_timeout_seconds: float = 2.0
    # True: corrections and non-speech noise are recognised when judging an overlap, an
    # unfinished sentence waits briefly for its end (same hold as VOICE_ENDPOINT_HOLD), and
    # the answer to an interruption is told to address it first without inventing facts.
    voice_smart_turn_taking: bool = False
    # Play a short cached "जी..."/"हूँ..." the moment the caller stops talking (ElevenLabs path only), so the
    # gap before the first TTS audio is not dead air. Off by default; see channels/voice/instant_ack.py.
    # VOICE_LOCAL_VAD: native barge-in additionally needs >=0.4 s of confident speech by the energy gate (local_vad.py).
    voice_local_vad: bool = False
    # VOICE_ASYNC_TOOLS: run a tool call in the background so the Realtime event loop (caller speech, barge-in, audio)
    # keeps moving while a slow webhook/API call finishes; the model continues as soon as the result is in.
    voice_async_tools: bool = False
    # send_whatsapp_details (core/whatsapp_trigger.py): message text per interest, sent through our own WhatsApp
    # service. Offered to the voice agent only when at least one is set. The template (one body variable) is the
    # fallback when the caller has no open 24 h session, which is the normal case for a phone call.
    whatsapp_details_demo_link: str | None = None
    whatsapp_details_pricing: str | None = None
    whatsapp_details_features: str | None = None
    whatsapp_details_template: str | None = None
    # VOICE_HUMAN_STYLE: append the spoken-Hindi habits block (back-channels, spoken emails/codes, info anchor) to the prompt.
    voice_human_style: bool = False
    # VOICE_SCRIPT_AUTHORITY: instruction precedence (platform safety > client script > style),
    # [[EXACT: ...]] /
    # [[REQUIRED: ...]] / [[IF cond: ...]] markers in scripts, and a human-style block that yields
    # to the script
    # (channels/voice/script_rules.py). Off: prompts are byte-identical to before.
    voice_script_authority: bool = False
    # VOICE_EXACT_LINES: with the above and VOICE_TTS_PROVIDER=elevenlabs, [[EXACT: ...]] lines
    # are spoken word for word
    # by substitution before TTS (the model only writes a code). Without the ElevenLabs text path
    # they are prompt-only.
    voice_exact_lines: bool = False
    # VOICE_CONVERSATION_MEMORY: per-call memory of what the caller already told us (name, phone,
    # e-mail, budget, city, time, language), corrections, objections and unanswered questions,
    # added to each reply's instructions so the agent does not re-ask. Scoped to one call
    # (channels/voice/conversation_state.py). Off: nothing changes.
    voice_conversation_memory: bool = False
    # VOICE_OPENER_VARIETY: ask the model not to start a reply the way its last replies started.
    # Advice only; exact client lines are never altered or counted. Off: nothing changes.
    voice_opener_variety: bool = False
    # VOICE_ADAPTIVE_ENDPOINTING: commit a turn after VOICE_ADAPTIVE_VAD_SILENCE_MS of silence
    # instead of the fixed VOICE_VAD_SILENCE_MS, then classify it from the live transcript: a
    # finished sentence is answered at once, an unfinished one or a hesitation waits (by the extra
    # the lower floor saved, so patience is never below today's), and a text-less burst that is
    # too short to be speech is dropped as noise. Needs the live transcriber
    # (VOICE_LIVE_TURN_DETECTION); without live text the original timing is kept. Off: nothing
    # changes.
    voice_adaptive_endpointing: bool = False
    voice_adaptive_vad_silence_ms: int = 700
    # How long a turn that committed before any transcript text arrived waits for it (ms, clamped
    # 0-600).
    voice_adaptive_settle_ms: int = 250
    # VOICE_PIPELINE_DIAG: one log line per agent turn (did the text produce
    # audio?) and one per call (frames in/out, silent turns, the first failing stage), with counts
    # and short error codes only: never speech, text, numbers or ids. Inert in
    # any environment except production. Off: nothing is logged.
    voice_pipeline_diag: bool = False
    # VOICE_DIAL_ALLOWLIST: comma-separated numbers. When set, outside pilot mode (which has
    # PILOT_ALLOWED_NUMBERS), every outbound call, SMS and WhatsApp send is refused unless its
    # destination is listed, so a development stack that carries real provider credentials cannot
    # reach anyone else. Empty (default): no restriction.
    voice_dial_allowlist: str = ""
    # VOICE_PREFLIGHT_VOICE_CHECK: before a dashboard call is placed (and once at startup) ask
    # ElevenLabs whether the configured voice exists; a voice it definitively rejects refuses the
    # call instead of connecting a silent one. An unreachable provider never blocks a call.
    # Off by default.
    voice_preflight_voice_check: bool = False
    # VOICE_IF_TRIGGERS: a script rule written [[IF said "price"|"cost": action]] is matched by
    # code against what the caller said, and its action is added to that one reply's instructions.
    # Needs VOICE_SCRIPT_AUTHORITY. Other [[IF ...]] rules stay judged by the model, exactly as
    # before. Off: nothing changes.
    voice_if_triggers: bool = False
    # VOICE_GREETING_BARGE_IN: a real question (not "hello?") spoken for 0.4 s+ stops the opening greeting.
    voice_greeting_barge_in: bool = False
    # VOICE_GREETING_BARGE_IN_ANY: with the above on, ANY speech (even "hello?") for 0.4 s+ stops the greeting.
    voice_greeting_barge_in_any: bool = False
    voice_instant_ack: bool = False
    voice_ack_hold_ms: int = 120  # wait this long after the caller stops; skip the reaction if the reply has started

    # Phase 5 - production reliability. Everything that changes what a call does is OFF until
    # it has been validated on a live call. Numeric knobs are clamped where they are used
    # (channels/voice/call_control.py::bounded), so a bad env value degrades to a safe default
    # instead of crashing startup or removing a safety bound.
    # Let the agent (or a caller's explicit request) end the call: wait, bounded, for the goodbye
    # to finish playing, then hang up through the telephony provider's API.
    voice_end_call_enabled: bool = False
    voice_end_call_max_wait_seconds: float = 8.0
    voice_end_call_grace_seconds: float = 0.8
    # Recover from ElevenLabs failures (connect error, silence, rejected settings): retry once with
    # safe settings, else play a pre-generated apology and end the call. Never silence.
    voice_tts_recovery: bool = False
    voice_tts_connect_timeout_seconds: float = 4.0
    voice_tts_first_audio_timeout_seconds: float = 6.0
    voice_tts_max_failures_per_call: int = 2
    # After an OpenAI Realtime reconnect: replay a few recent turns, tell the model what was already
    # done, never repeat a completed action, and end the call properly if reconnecting is hopeless.
    voice_reconnect_recovery: bool = False
    voice_reconnect_context_turns: int = 6
    voice_reconnect_budget_seconds: float = 45.0
    # Record measured provider usage (Realtime tokens, transcription seconds, TTS characters,
    # decision-layer tokens, previews) as UsageEvents. Measured only; no prices are invented.
    voice_metering_v2: bool = False
    # Spoken brand for NEW organisations (Org.voice_brand is set at creation). Existing orgs keep
    # voice_brand_name (their legacy brand) until someone sets their own.
    voice_new_org_brand: str = "Veerox"
    # Log hygiene: mask phone numbers and redact obvious sensitive values (OTPs, card/ID numbers,
    # emails) in log lines; log_transcripts=False also stops what callers/agents say being logged.
    log_privacy_enabled: bool = True
    log_transcripts: bool = True
    # Clear stored recording references past each org's configured retention (off until enabled).
    voice_retention_worker_enabled: bool = False
    # With the retention worker: also ask the telephony provider to delete the hosted audio, and clear
    # our stored reference only once the provider confirms. Off: only the reference is cleared.
    voice_retention_delete_provider_audio: bool = False
    # After an interruption, remove the part of the agent's answer the caller never heard from the
    # Realtime conversation (keeping only what was heard), so the model doesn't assume it said it.
    voice_trim_interrupted_context: bool = False
    # How often a call's measured usage is checkpointed to the ledger (seconds; clamped 15-600), so a
    # crash loses at most one interval of a call's usage instead of all of it. Needs VOICE_METERING_V2.
    voice_usage_checkpoint_seconds: float = 60.0
    # Spoken brand in the default greeting and the voice prompt example.
    voice_brand_name: str = "WorkAssign AI"
    # Greetings must identify the agent as an AI. True makes the default
    # greeting say so and rejects org greetings that don't; False restores the
    # previous wording exactly.
    voice_greeting_ai_disclosure: bool = True
    # Opt-in: pre-synthesize an org's custom greeting with ElevenLabs and play
    # the cached audio instead of generating it live (channels/voice/greeting.py).
    voice_greeting_audio_cache: bool = False
    # Opt-in (needs VOICE_GREETING_AUDIO_CACHE): an org with no fixed greeting gets its opening line derived from
    # the call's script once, then synthesised and cached. Editing the script derives and caches a new one.
    voice_script_greeting_cache: bool = False
    # Voice-profile preview endpoint (POST /admin/settings/voice-profile/preview):
    # max syntheses per org per minute, and the longest phrase accepted.
    voice_preview_per_minute: int = 6
    voice_preview_max_chars: int = 300
    # Which engine speaks when voice_tts_provider == "elevenlabs": "elevenlabs" (default) or "sarvam"
    # (channels/voice/sarvam_client.py). A failed Sarvam turn is replayed on ElevenLabs by TTS recovery.
    voice_tts_engine: str = "elevenlabs"
    # VOICE_TTS_PHRASE_FLUSH: ElevenLabs path only. Send whole phrases (split at sentence
    # punctuation, with flush) instead of raw token deltas, so each phrase is spoken with its full
    # context and without waiting for the provider's ~120-char buffer. Off by default: needs a
    # listening A/B before it is trusted (see channels/voice/elevenlabs_client.py).
    voice_tts_phrase_flush: bool = False
    # True: a failed Sarvam turn is replayed on ElevenLabs. False: Sarvam only, so its failures stay visible (testing).
    sarvam_fallback_to_elevenlabs: bool = True
    sarvam_streaming_ws: bool = False  # SARVAM_STREAMING_WS: stream text over Sarvam's WebSocket instead of REST clauses
    # VOICE_HUMAN_TURN_TAKING: a short interruption the energy gate heard as real speech stops the agent even before
    # its text arrives, and a caller who asks it to wait ("ruko", "ek minute", "listen to me first") is not answered
    # until they speak again. VOICE_WAIT_REQUEST_TRANSCRIPT_MS: how long a short, text-less turn waits for its transcript.
    voice_human_turn_taking: bool = False
    voice_wait_request_transcript_ms: int = 1800
    voice_org_cache_seconds: int = 0  # VOICE_ORG_CACHE_SECONDS: serve the org row from memory at call start (0 = off)
    sarvam_human_pauses: bool = False  # SARVAM_HUMAN_PAUSES: breaths/commas in text sent to Sarvam (human_pauses.py)
    sarvam_fillers: bool = False  # SARVAM_FILLERS: occasional leading "hmm," / "acha," on a turn's first clause
    sarvam_api_key: str | None = None
    sarvam_model: str = "bulbul:v4-flash"
    sarvam_speaker: str = "aparna_hi_customer"
    sarvam_language_code: str = "hi-IN"
    sarvam_pace: float = 1.0
    elevenlabs_api_key: str | None = None
    elevenlabs_voice_id: str = "CwhRBWXzGAHq8TQ4Fs17"
    # Low-latency model — eleven_multilingual_v2 sounds better but is too
    # slow for a live call; flash/turbo trade some quality for speed.
    elevenlabs_model_id: str = "eleven_flash_v2_5"

    # Plivo
    plivo_auth_id: str | None = None
    plivo_auth_token: str | None = None
    plivo_phone_number: str | None = None
    # Twilio — outbound-call failover only (see channels/voice/failover.py).
    # Unset by default; when absent, calling just runs on Plivo alone with no
    # backup, same as before this existed.
    twilio_account_sid: str | None = None
    twilio_auth_token: str | None = None
    twilio_phone_number: str | None = None
    # How many campaign calls the dialer will have in flight at once. Keep
    # below the Plivo account's concurrent-call cap (verified >= 6 by manual
    # test on 2026-07-16); defaults conservative since raising it costs
    # nothing but lowering it after overshooting means dropped/rejected calls.
    max_concurrent_calls: int = 50

    # Brevo transactional email (forgot-token delivery only, for now).
    brevo_api_key: str | None = None
    # Where the "Go to sign in" button in emails points.
    app_login_url: str = "https://app.workassignai.com/login"
    brevo_sender_email: str = "no-reply@veerox.ai"
    brevo_sender_name: str = "Veerox"

    # Meta WhatsApp Cloud API
    meta_app_id: str | None = None
    meta_app_secret: str | None = None
    meta_whatsapp_business_account_id: str | None = None
    meta_verify_token: str | None = None
    meta_phone_number_id: str | None = None
    meta_access_token: str | None = None
    meta_graph_api_version: str = "v21.0"

    # ElevenLabs Agents (voice conversation engine — separate from VOICE_TTS_PROVIDER=elevenlabs which
    # is TTS-only). ELEVENLABS_AGENTS_ENABLED=false (default) leaves every existing call on the
    # OpenAI Realtime pipeline, completely unchanged. Set true + Org.voice_agent_provider="elevenlabs_agents"
    # on a specific org to route that org's calls through ElevenLabs Agents instead.
    # See ELEVENLABS_AGENTS_INTEGRATION.md for the full rollback procedure.
    elevenlabs_agents_enabled: bool = False
    elevenlabs_agents_api_key: str | None = None      # ELEVENLABS_AGENTS_API_KEY
    elevenlabs_agents_webhook_secret: str | None = None  # ELEVENLABS_AGENTS_WEBHOOK_SECRET
    # Master secret for tool-call auth. Each org's token = HMAC(secret, org_id), sent by ElevenLabs
    # in X-Veerox-Tool-Token. Unset = every tool call is refused (fail closed).
    elevenlabs_agents_tool_secret: str | None = None  # ELEVENLABS_AGENTS_TOOL_SECRET
    # ID ElevenLabs assigns to a phone number imported into the workspace (Phone Numbers page),
    # NOT the E.164 number. Platform default until per-org numbers are mapped.
    elevenlabs_agents_phone_number_id: str | None = None  # ELEVENLABS_AGENTS_PHONE_NUMBER_ID
    # How that number is connected to ElevenLabs: "twilio" (native import) or "sip_trunk" (e.g. Plivo).
    elevenlabs_agents_telephony: Literal["twilio", "sip_trunk"] = "twilio"  # ELEVENLABS_AGENTS_TELEPHONY
    # Plivo-through-Veerox bridge: while the agent is speaking, hold the caller's audio and drop short bursts
    # ("ok", "haan", "theek hai") so ElevenLabs never treats them as an interruption. false = pass all audio.
    elevenlabs_stream_filler_gate: bool = True  # ELEVENLABS_STREAM_FILLER_GATE

    # Public base URL (used for Plivo XML <Stream url=...> and Meta webhook registration)
    public_base_url: str = "https://api.example.com"

    # CORS — comma-separated list of allowed frontend origins. This default
    # covers local dev only; set CORS_ALLOWED_ORIGINS in the environment
    # (e.g. Render) to the deployed dashboard origin(s) in production —
    # nothing production-specific is hardcoded here.
    cors_allowed_origins: str = (
        "http://localhost:3000,http://localhost:3001,"
        "http://127.0.0.1:3000,http://127.0.0.1:3001"
    )

    # Observability
    sentry_dsn: str | None = None

    # Usage metering / AWS cost allocation (see core/usage.py, workers/
    # aws_cost_importer.py, workers/cost_allocation_worker.py). Off by
    # default — the importer no-ops entirely until this is explicitly
    # enabled AND AWS credentials with Cost Explorer read access
    # (ce:GetCostAndUsage) are present in the environment (standard
    # AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY/AWS_DEFAULT_REGION, or an
    # attached IAM role — boto3's normal credential chain, never a bespoke
    # one here). Never logged or exposed via any endpoint.
    aws_cost_import_enabled: bool = False
    aws_account_id: str | None = None
    # Flat per-org monthly platform fee added on top of allocated
    # infrastructure + third-party usage cost (req §16/§12) — a simple
    # documented default until/unless a per-plan fee schedule is needed.
    platform_fee_usd: str = "0"


settings = Settings()
