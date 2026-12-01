# ElevenLabs Agents Integration — Change Tracker

**Status:** Phase 1–7 Complete, Phase 6 & 8 Pending  
**Started:** December 2026  
**Safety contract:** Every existing call, campaign, WhatsApp and CRM feature is untouched until `ELEVENLABS_AGENTS_ENABLED=true` is set. Single env var reverts everything instantly. No existing files were deleted or destructively modified.

---

## Rollback instructions (at any point)

### Instant rollback (no deploy needed)
Set `ELEVENLABS_AGENTS_ENABLED=false` on Render. All calls fall back to existing Plivo/OpenAI Realtime pipeline immediately.

### Full code rollback
1. Revert the 2 lines added to `apps/api/main.py` (import + include_router)
2. Revert the 3 lines added to `apps/api/config.py`
3. Delete folder `apps/api/channels/voice/providers/`
4. Delete file `apps/api/routers/elevenlabs_webhooks.py`
5. Run `alembic downgrade a1b2c3d4e5f6-1` to remove DB changes

### DB-only rollback
```bash
alembic downgrade a1b2c3d4e5f6-1
```
Removes the `voice_agents` table and all new nullable columns. Existing data is unaffected.

---

## New environment variables

| Variable | Default | Purpose |
|---|---|---|
| `ELEVENLABS_AGENTS_ENABLED` | `false` | Master kill switch — `false` = existing pipeline, completely unchanged |
| `ELEVENLABS_AGENTS_API_KEY` | `None` | Platform-level ElevenLabs API key for Agents (orgs can also bring their own) |
| `ELEVENLABS_AGENTS_WEBHOOK_SECRET` | `None` | Post-call webhook HMAC secret (copy it from the ElevenLabs webhook settings). Unset = post-call webhook refused (503) |
| `ELEVENLABS_AGENTS_TOOL_SECRET` | `None` | Master secret for tool-call auth; each org's token = HMAC(secret, org_id), sent as `X-Veerox-Tool-Token`. Unset = every tool call refused (503) and Sync refuses |
| `ELEVENLABS_AGENTS_PHONE_NUMBER_ID` | `None` | Platform-default ElevenLabs `phone_number_id` (orgs can pick their own on the ElevenLabs Agents page) |
| `ELEVENLABS_AGENTS_TELEPHONY` | `twilio` | How the default number is connected: `twilio` or `sip_trunk` |

Add these to Render **only when ready to test ElevenLabs Agents**. Not needed for existing voice to keep working.

---

## Files created (all new — safe to delete for full rollback)

| File | Purpose |
|---|---|
| `apps/api/channels/voice/providers/__init__.py` | Package init |
| `apps/api/channels/voice/providers/base.py` | Abstract `VoiceProvider` interface with `CallResult` dataclass |
| `apps/api/channels/voice/providers/factory.py` | Returns correct provider for org — checks kill switch + `Org.voice_agent_provider` |
| `apps/api/channels/voice/providers/openai_provider.py` | Wraps existing `failover.initiate_call` — zero behaviour change |
| `apps/api/channels/voice/providers/elevenlabs/__init__.py` | Package init |
| `apps/api/channels/voice/providers/elevenlabs/client.py` | ElevenLabs Agents REST client (create/update/call/end/verify) |
| `apps/api/channels/voice/providers/elevenlabs/agent_manager.py` | Create and sync agents from Veerox scripts to ElevenLabs |
| `apps/api/channels/voice/providers/elevenlabs/provider.py` | `ElevenLabsAgentsProvider` — implements `VoiceProvider` |
| `apps/api/channels/voice/providers/elevenlabs/webhook_handler.py` | Post-call event handler — saves transcript to Conversation + Message rows |
| `apps/api/routers/elevenlabs_webhooks.py` | 11 tool endpoints + post-call webhook at `/webhooks/elevenlabs/*` |
| `migrations/versions/a1b2c3d4e5f6_add_elevenlabs_agents.py` | Additive DB migration |
| `ELEVENLABS_AGENTS_INTEGRATION.md` | This file |

---

## Files modified (minimal, additive only)

| File | What changed | How to revert |
|---|---|---|
| `apps/api/config.py` | Added 3 settings: `elevenlabs_agents_enabled`, `elevenlabs_agents_api_key`, `elevenlabs_agents_webhook_secret` | Delete those 3 lines |
| `apps/api/main.py` | Added `elevenlabs_webhooks` import + 1 `app.include_router(elevenlabs_webhooks.router)` line | Delete those 2 lines |

**No other existing files were modified.** `realtime_bridge.py`, `webhook.py`, `failover.py`, `campaign_dialer.py`, `follow_up_dispatcher.py`, `admin.py` are all untouched.

---

## Database changes (additive only — zero existing data affected)

### New table: `voice_agents`
| Column | Type | Notes |
|---|---|---|
| `id` | UUID PK | |
| `org_id` | UUID FK→orgs CASCADE | |
| `provider` | String(20) | default `"elevenlabs"` |
| `external_agent_id` | String(128) nullable | ElevenLabs agent_id after sync |
| `name` | String(255) | |
| `script_id` | UUID FK→scripts nullable | Veerox script this agent runs |
| `voice_id` | String(128) nullable | ElevenLabs voice ID |
| `language` | String(16) | default `"hi"` |
| `first_message` | Text nullable | Opening line |
| `status` | String(20) | `"draft"` / `"active"` / `"disabled"` |
| `sync_status` | String(20) | `"pending"` / `"synced"` / `"failed"` |
| `last_synced_at` | DateTime(tz) nullable | |
| `created_at` | DateTime(tz) | |
| `updated_at` | DateTime(tz) | |

### New nullable columns on existing tables
| Table | Column | Type | Notes |
|---|---|---|---|
| `orgs` | `elevenlabs_api_key_encrypted` | Text | Per-org ElevenLabs key (Fernet-encrypted) |
| `orgs` | `voice_agent_provider` | String(24) | `"openai_realtime"` (default) or `"elevenlabs_agents"` |
| `orgs` | `elevenlabs_agent_id` | String(128) | Shortcut to default ElevenLabs agent_id |
| `conversations` | `voice_agent_provider` | String(24) | Which pipeline handled this call |
| `conversations` | `external_conversation_id` | String(128) | ElevenLabs conversation ID (unique) |
| `campaign_targets` | `external_call_id` | String(128) | ElevenLabs call ID for campaign targets |

---

## Architecture: how ElevenLabs Agents differs from existing pipeline

```
Existing (OpenAI Realtime) — UNCHANGED:
  Plivo/Twilio places call
    → /voice/answer webhook → Plivo XML
      → /voice/stream WebSocket
        → OpenAI Realtime API (audio bridge)
          → tools call core/tools.py directly

ElevenLabs Agents (new, opt-in per org):
  ElevenLabs places call via its own API
    → ElevenLabs handles AI + telephony + TTS + STT
      → tool actions POST to /webhooks/elevenlabs/tools/*
        → Veerox verifies HMAC, resolves org, calls core/tools.py
      → call ends → POST /webhooks/elevenlabs/post-call
        → Veerox saves transcript to Conversation + Message rows
```

`/voice/answer` and `/voice/stream` are **not used** for ElevenLabs Agent calls.

---

## Key design decisions

| Decision | Rationale |
|---|---|
| Kill switch is a single env var | One change on Render reverts all orgs instantly, no DB update needed |
| Per-org `voice_agent_provider` column | Only explicitly opted-in orgs use the new pipeline; all others unaffected |
| Tool endpoints call `core/tools.py` handlers directly | No business logic duplication; same code path as OpenAI Realtime |
| Org/user resolved server-side from metadata | LLM never supplies tenant IDs; prevents prompt-injection-based tenant hopping |
| `start_precall_connect` skipped for ElevenLabs calls | ElevenLabs owns the AI side; no OpenAI Realtime session needed |
| Post-call deduplication by `external_conversation_id` | Webhook retries are idempotent — duplicate events are silently skipped |

---

## Phase completion status

| Phase | Description | Status | Key files |
|---|---|---|---|
| 0 | Codebase audit | ✅ Done | — |
| 1 | Provider abstraction + config | ✅ Done | `providers/base.py`, `factory.py`, `openai_provider.py`, `config.py` |
| 2 | DB migration (additive) | ✅ Done | `migrations/versions/a1b2c3d4e5f6_*.py` |
| 3 | ElevenLabs client + provider + agent manager | ✅ Done | `providers/elevenlabs/client.py`, `provider.py`, `agent_manager.py` |
| 4 | Tool webhook endpoints | ✅ Done | `routers/elevenlabs_webhooks.py` |
| 5 | Post-call webhook handler + transcript persistence | ✅ Done | `providers/elevenlabs/webhook_handler.py` |
| 6 | Dashboard UI (agent config, script sync, test call) | ⬜ Pending | `apps/web/` |
| 7 | Workers migrated to use provider factory | ✅ Done | `campaign_dialer.py`, `follow_up_dispatcher.py`, `admin.py` |
| 8 | Testing + security hardening | ⬜ Pending | — |

---

## Indian / Plivo numbers: use "Plivo numbers, through Veerox"

Plivo rejects Indian calls SIP-trunked to ElevenLabs (`domestic_anchored_terms_not_met`). Instead the
number stays on Plivo's normal Voice API and Veerox bridges the audio to the ElevenLabs agent
(`apps/api/channels/voice/providers/elevenlabs/stream_bridge.py`, WebSocket `/voice/elevenlabs-stream`):

1. Render env vars as below (no ElevenLabs phone number or post-call webhook needed; transcripts are
   fetched from ElevenLabs after each call).
2. Veerox → ElevenLabs Agents → Calling number → **My Plivo numbers, through Veerox** → Save.
3. **Sync to ElevenLabs** again (sets the agent's audio to ulaw_8000 in and out, as Plivo streams).
4. **Call me** on the agent card — dials from your Plivo number; the answer route streams the call to
   this agent even while the org is still on OpenAI.
5. When happy, **Enable ElevenLabs Agents**: Dial page, inbound calls to the org's Plivo numbers,
   campaigns and follow-ups then use the agent. **Switch back to OpenAI** reverts instantly.

## To activate ElevenLabs Agents for an org (once Phase 6 done)

1. In ElevenLabs: import the calling number (Phone Numbers → Twilio or SIP trunk) and create a
   post-call webhook pointing at `https://veeroxapi.onrender.com/webhooks/elevenlabs/post-call`;
   copy its signing secret.
2. Add to Render env vars (migrations run automatically on startup):
   ```
   ELEVENLABS_AGENTS_ENABLED=true
   ELEVENLABS_AGENTS_API_KEY=<your key>
   ELEVENLABS_AGENTS_WEBHOOK_SECRET=<signing secret from step 1>
   ELEVENLABS_AGENTS_TOOL_SECRET=<long random string, e.g. openssl rand -hex 32>
   ```
3. In Veerox → Calling → ElevenLabs Agents: pick the number under **Calling number**, create an
   agent, attach a voice script, click **Sync to ElevenLabs** (creates/updates the tools and agent).
4. On the agent card, enter your own number under **Test call** and click **Call me**. The
   transcript lands in Conversations after the call; check the tool actions (lead, WhatsApp,
   booking) happened. Works before the org is switched over.
5. When happy, a platform admin clicks **Enable ElevenLabs Agents** for the org; from then on
   calls from the Dial page use ElevenLabs.

Rotating `ELEVENLABS_AGENTS_TOOL_SECRET` changes every org's token: re-sync each agent afterwards.

---

## Remaining work (Phase 6–8)

### Phase 6 — Dashboard UI (~3 days)
- `apps/web/app/(dashboard)/calling/agents/` — Agent config page
- Script editor with sync status indicator
- Test call button
- Voice selector
- Platform admin toggle for `voice_agent_provider` per org

### Phase 7 — Workers use provider factory (~1 day)
Three files get a 3-line change each:
- `apps/api/workers/campaign_dialer.py` — `_dial_one` calls `get_provider_for_org(...).initiate_call(...)` instead of `voice_failover.initiate_call(...)`
- `apps/api/workers/follow_up_dispatcher.py` — same in `_place_follow_up_call` and `_place_callback_call`
- `apps/api/routers/admin.py` — same in `outbound_call`

### Phase 8 — Testing + security (~2 days)
- Verify ElevenLabs webhook payload shape against a live account
- Verify `initiate_outbound_call` API shape
- End-to-end test call with tool execution
- Cross-tenant rejection test on tool endpoints
- Existing pytest suite must still pass with `ELEVENLABS_AGENTS_ENABLED=false`
