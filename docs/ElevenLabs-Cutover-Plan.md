# ElevenLabs Cutover Plan — replace the OpenAI voice path

Status: draft, 2026-12-02. Client approved moving to ElevenLabs Agents (Plivo Voice API → Veerox bridge → ElevenLabs).
Builds on `docs/Veerox_ElevenLabs_Integration_Plan.md` (architecture) and `ELEVENLABS_AGENTS_INTEGRATION.md` (setup).

Assumptions (change if wrong): the engine is ElevenLabs via `plivo_stream`; old code is deleted only after a stable period; Twilio orgs are out of scope unless found in Phase 0.

## Principles
- Do not delete the old path until the new one has run clean. Rollback stays "set org provider back" until Phase 5.
- Kill switches stay: `ELEVENLABS_AGENTS_ENABLED` (global), `ELEVENLABS_STREAM_FILLER_GATE`, per-org `voice_agent_provider`.
- Every phase ends with a live-call check, not only unit tests. Targeted tests only until the final pre-prod run.

## Phase 0 — Inventory (0.5 day)
- [ ] List orgs, their numbers, telephony (plivo/twilio) and current `voice_agent_provider` on prod (Render DB).
- [ ] Find anything still calling OpenAI voice directly: `grep realtime_bridge`, `failover.initiate_call`, `admin.outbound_call`.
- [ ] Decide for Twilio orgs: stay on old path, or add a Twilio dialect to `stream_bridge.py`.
- Exit: written list of orgs/numbers to migrate and any blockers.

## Phase 1 — Parity gaps (2–3 days)
| # | Task | Where | Done when |
|---|------|-------|-----------|
| 1 | Make `register_all_org_plivo_numbers` respect ElevenLabs orgs (no silent re-link on deploy) | `main.py`, `config.py` | Deploy does not change number routing for migrated orgs |
| 2 | Create the conversation row at call start (not post-call) so handoff and live status link | `stream_bridge.py`, `webhook_handler.py` | Handoff mid-call attaches to the conversation |
| 3 | Recording-consent tool for the agent | `tool_registry.py`, `core/tools.py` | Consent is captured and saved like the OpenAI path |
| 4 | Decide `initiate_ai_call` (currently in `EXCLUDED_TOOLS`); callbacks may cover it | `tool_registry.py` | Decision recorded; tool added or dropped |
| 5 | Remove stale duplicate agent `agent_0501…`; one agent per org | admin sync | Only one agent per org |
| 6 | Verify per-call overrides PATCH accepted by ElevenLabs | `agent_manager.py` | Live call uses the per-call prompt and greeting |
| 7 | Tune filler gate from `elevenlabs_stream_gate` logs; fix or quarantine `test_local_vad` failure | `stream_bridge.py` | No "okay/haan" interruptions in 5 test calls |
- Exit: 5 consecutive live inbound and outbound calls with tools (WhatsApp, appointment, callback) all working.

## Phase 2 — Campaigns and follow-ups (2 days)
- [ ] Live-test one campaign target call through `campaign_dialer` → factory → bridge.
- [ ] Live-test one follow-up and one callback through `follow_up_dispatcher`.
- [ ] Post-call reconciliation updates `campaign_target` status/outcome/retries, including no-answer and failed connects.
- [ ] Per-call script and provider/agent frozen on the call record (campaign-specific scripts via overrides).
- [ ] Metering: `voice_seconds` recorded once, no double count with telephony; concurrency and max-duration limits apply.
- Exit: a 5-target test campaign completes with correct statuses and usage.

## Phase 3 — Numbers and inbound (1 day)
- [ ] Real inbound call on main number +91 22 6998 6006.
- [ ] Same for +91 80 3180 4599 (currently on the OpenAI app).
- [ ] Rollback command re-verified: set number `app_id` back to the OpenAI Voice API app (never DELETE the number).
- Exit: both numbers answered by the ElevenLabs agent; rollback tested once.

## Phase 4 — Staged cutover (1–2 weeks, mostly observing)
1. Switch the client's org to `elevenlabs_agents` + `plivo_stream`, re-Sync the agent after choosing it (else audio stays pcm_16000).
2. Daily check for 1 week: call success rate, tool failures, latency, cost per minute, dropped or silent calls, client feedback.
3. Move remaining orgs one at a time. Make ElevenLabs the default for new orgs.
- Pause rule: any silent call, wrong-script call, or tool failure above agreed threshold → set that org back to the old provider, investigate.

## Phase 5 — Retire the old path (separate change, needs explicit approval)
- Precondition: all orgs migrated, 1–2 weeks clean, no jobs depending on the old path.
- Remove voice-only OpenAI pieces: `realtime_bridge`, Sarvam/TTS pipeline, turn-taking/interruption/`local_vad`, old flags and tests.
- Keep: AgentCore, OpenAI chat, WhatsApp, CRM, shared tools. Dependency audit before deleting each module.
- Cleanup migrations in their own commit.

## Rollback (any phase before 5)
1. Org-level: set `voice_agent_provider` back; point number `app_id` back to the OpenAI app.
2. Global: `ELEVENLABS_AGENTS_ENABLED=false`.
3. Let live calls drain; reconcile pending campaign targets before resuming.

## Risks
- Plivo India recording announcement is heard by the agent as speech (handled by 2.5 s first-turn gate; watch it).
- Cost: ElevenLabs per-minute plus Plivo; confirm numbers with the client before Phase 4.
- Twilio orgs unsupported by the bridge today.
- Deploys on Render re-register numbers (Phase 1 item 1).

## Estimate
Phases 0–3: about 6–7 working days. Phase 4: 1–2 weeks of observation. Phase 5: about 1–2 days after approval.
