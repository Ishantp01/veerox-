# Veerox AI — ElevenLabs Agents Integration Plan

**Status:** Proposed implementation; not yet implemented or validated against the running system.

## 1. Objective and non-negotiable requirements

Introduce ElevenLabs Agents as an optional voice conversation engine while preserving the existing OpenAI Realtime voice pipeline. Customers must manage scripts, greetings, voices, campaigns and business actions from Veerox, without needing to access ElevenLabs directly.

- Existing organizations remain on OpenAI Realtime by default.
- No breaking API changes, destructive migrations or removal of existing functionality during the pilot.
- Reuse existing CRM, WhatsApp, appointment, callback, campaign, licensing and metering logic.
- Enable ElevenLabs per organization through platform-admin-controlled feature flags.
- Support a tested rollback for new calls; do not attempt to switch live calls between engines.
- Retire the old voice pipeline only after acceptance tests, production observation and explicit approval.
- Retain AgentCore and OpenAI chat functionality used by WhatsApp even if the legacy voice provider is eventually retired.

## 2. Target architecture

```mermaid
flowchart TD
    UI[Next.js Veerox dashboard] --> API[FastAPI backend]
    API --> Router[Voice provider manager]
    Router --> Legacy[Existing OpenAI Realtime pipeline]
    Router --> EL[ElevenLabs Agents]
    Legacy --> Tools[Shared business services]
    EL -->|Authenticated webhook tools| Tools
    Tools --> CRM[CRM and leads]
    Tools --> WA[Meta WhatsApp Cloud API]
    Tools --> AP[Appointments and callbacks]
    Tools --> DB[(PostgreSQL and Redis)]
    Workers[Campaign and follow-up workers] --> Router
    EL -->|Post-call events| API
```

ElevenLabs manages voice conversation, speech recognition, speech generation and turn-taking. Veerox owns customer data, script versions, tool authorization, business operations and billing. Telephony remains dependent on verified Twilio or SIP/Plivo integration.

## 3. Phase 0 — Repository audit and baseline

- [ ] Inspect existing `apps/api/channels/voice/`, `core/tools.py`, routers, models and workers.
- [ ] Identify all call initiation paths, inbound routing, call termination, recording and usage handling.
- [ ] Verify current tests and record a baseline for voice latency, successful calls, tool execution and cost.
- [ ] Verify current ElevenLabs API schemas, subscription limits, telephony compatibility and webhook authentication requirements using official documentation.
- [ ] Create an isolated development branch and test organization with dedicated credentials and phone numbers.

Do not assume the project context document exactly matches the current repository. Resolve discrepancies before changing code.

## 4. Phase 1 — Provider abstraction

Suggested additive folder structure:

```text
apps/api/
  channels/voice/
    realtime_bridge.py       # retain
    turn_controller.py       # retain
    failover.py              # retain
    providers/
      __init__.py
      base.py
      factory.py
      openai_provider.py
      elevenlabs/
        client.py
        provider.py
        agent_manager.py
        telephony.py
        tool_registry.py
        webhook_handler.py
        metering.py
  routers/
    voice_agents.py
    elevenlabs_webhooks.py
  core/
    tools.py                 # reuse
    agent.py                 # retain
  workers/
    campaign_dialer.py       # adapt dispatch only
    follow_up_dispatcher.py  # adapt dispatch only
```

Example interface (adapt types and supported capabilities to the repository):

```python
from abc import ABC, abstractmethod

class VoiceAgentProvider(ABC):
    @abstractmethod
    async def initiate_call(self, request): ...

    @abstractmethod
    async def get_call_status(self, call_id): ...

    @abstractmethod
    async def end_call(self, call_id): ...
```

Provider-specific capabilities must be explicitly represented; do not assume every provider supports the same call-control methods. Wrap existing call initiation without rewriting the legacy bridge. Route by trusted organization configuration and a frozen per-call provider snapshot.

Proposed configuration:

```dotenv
VOICE_DEFAULT_PROVIDER=openai_realtime
ELEVENLABS_AGENTS_ENABLED=false
ELEVENLABS_PILOT_ONLY=true
ELEVENLABS_AUTO_FAILOVER=false
ELEVENLABS_WEBHOOK_SECRET=
```

Keep `VOICE_TTS_PROVIDER` separate: ElevenLabs TTS and ElevenLabs Agents are different integrations. Fail closed if the new provider is disabled or misconfigured.

**Acceptance:** all existing tests pass with the new integration disabled; legacy inbound/outbound calling is unchanged.

## 5. Phase 2 — Database and migrations

Use additive Alembic migrations, nullable fields where appropriate, safe backfills and backward-compatible deployments. Inspect existing models before introducing duplicates.

### Organization

Add `voice_agent_provider` (effective default `openai_realtime`), pilot eligibility and a reference to the encrypted provider credential or credential store. Only platform administrators can switch provider during the pilot.

### New `voice_agents` table

| Field | Purpose |
|---|---|
| id, org_id | Internal identity and tenant ownership |
| provider, external_agent_id | Provider mapping |
| name, script_id | Agent identity and existing script reference |
| voice_id, language, first_message | Customer configuration |
| status | Draft, active, disabled |
| sync_status | Pending, synced, failed |
| active_script_version_id | Last confirmed published version |
| last_synced_at, created_at, updated_at | Lifecycle metadata |

Support multiple agents per organization; initially provision a single default agent. Add script-version records, durable configuration sync jobs and webhook event deduplication records. Store provider account scope with external identifiers where needed. Enforce tenant-scoped foreign keys or equivalent application/database checks and uniqueness constraints.

### Existing model extensions

| Model | Additive changes |
|---|---|
| Conversation | Provider, external conversation ID, script version |
| CallCampaign | Agent reference and provider snapshot |
| CampaignTarget | External call ID and dispatch state |
| OrgPhoneNumber | External phone number mapping and routing metadata |
| UsageEvent | Provider usage metadata and deduplication key |
| FollowUpTask / Appointment | Agent/provider reference where necessary |

No existing columns should be removed in the pilot. Test migrations and rollback compatibility on staging data.

## 6. Phase 3 — ElevenLabs agent management and script synchronization

Implement a backend-only `httpx` client with explicit timeouts, bounded retries, error normalization, redacted logging and credential handling.

Required operations: `create_agent`, `get_agent`, `update_agent`, `update_voice`, `register_tools`, `initiate_call`, `get_conversation`, `reconcile_agent`. Verify exact provider contracts and supported operations before implementation.

Illustrative script update request:

```http
PATCH https://api.elevenlabs.io/v1/convai/agents/{agent_id}
```

```json
{
  "conversation_config": {
    "agent": {
      "prompt": {"prompt": "Customer's updated instructions"},
      "first_message": "Hello, how can I help you?"
    }
  }
}
```

Treat the payload as illustrative until validated against the current provider API.

### Customer script workflow

1. Authorized customer edits a script in the Veerox dashboard.
2. Backend validates tenant ownership, permissions, input limits and agent configuration.
3. Save an immutable draft/version in PostgreSQL.
4. Queue a durable synchronization job; serialize updates per agent to avoid races.
5. Update ElevenLabs, then verify remote configuration or publication as required.
6. Mark the version active only after confirmed success.
7. On failure, display sync error, reconcile remote state and retry safely. Do not claim that the previous remote version remains active without verification.
8. Allow rollback by publishing an earlier known-good version.

Use Veerox as the authoritative configuration store. Keep platform-managed system rules separate from customer-editable instructions; enforce all authorization in code rather than relying on prompts.

### Campaign-specific scripts

Use server-controlled per-conversation overrides or a dedicated agent where overrides are unavailable. Enable only necessary override permissions. Never mutate the shared default agent for each call. Snapshot script version and configuration at dispatch, and verify that parallel campaigns cannot overwrite one another.

## 7. Phase 4 — Business tool integration

Reuse existing handlers in `apps/api/core/tools.py` or extract common service functions if necessary. Do not duplicate business logic or grant database access to the agent.

| Tool | Responsibility |
|---|---|
| capture_lead | Create CRM lead |
| qualify_lead | Update qualification |
| lookup_customer | Retrieve authorized customer details |
| mark_not_interested | Update lead status and applicable opt-out state |
| book_appointment | Validate availability and book |
| request_callback | Schedule callback |
| send_whatsapp_message | Send permitted text |
| send_whatsapp_template | Send approved template |
| send_whatsapp_file | Send authorized media |
| send_whatsapp_details | Send pricing/product information |
| transfer_to_human | Route to human support using verified telephony capability |
| initiate_ai_call | Restricted outbound call action; disable by default during pilot |

Add appointment availability, rescheduling and cancellation tools if required and supported by existing services.

Suggested authenticated endpoints:

```http
POST /webhooks/elevenlabs/tools/capture-lead
POST /webhooks/elevenlabs/tools/qualify-lead
POST /webhooks/elevenlabs/tools/lookup-customer
POST /webhooks/elevenlabs/tools/appointments/check
POST /webhooks/elevenlabs/tools/appointments/book
POST /webhooks/elevenlabs/tools/appointments/reschedule
POST /webhooks/elevenlabs/tools/request-callback
POST /webhooks/elevenlabs/tools/whatsapp/send
POST /webhooks/elevenlabs/tools/whatsapp/template
POST /webhooks/elevenlabs/tools/whatsapp/file
POST /webhooks/elevenlabs/tools/human-handoff
```

### Execution contract

Authenticate tool requests using supported provider authentication and trusted call context. Resolve organization and customer from server-side mappings, not model-supplied tenant IDs. Validate arguments with Pydantic. Check permissions, licensing, consent and resource ownership. Apply idempotency and concurrency controls. Execute the shared business service and return a minimal structured result.

```json
{"success": true, "status": "scheduled", "reference_id": "internal-id"}
```

The agent must distinguish accepted, scheduled, sent, delivered and failed states. It must not claim success before the backend confirms the relevant action.

### WhatsApp

Keep Meta Cloud API and existing WhatsApp AI pipeline unchanged. Use existing sending services; enforce opt-in, messaging-window restrictions, approved templates and tenant-owned media. Track provider delivery status and prevent duplicate messages.

### Appointments

Reuse conflict checking, reminders, status tracking and rescheduling. Validate timezone and confirm date/time with the customer. Make slot allocation concurrency-safe at the database level.

### Callbacks

Reuse `follow_up_dispatcher.py`. Persist callback time, timezone, consent, source conversation and dispatch status. At execution, apply the chosen provider policy, license, consent and capacity limits. Prevent duplicate calls and runaway callback loops.

## 8. Phase 5 — Telephony and post-call processing

- Twilio: evaluate native ElevenLabs integration.
- Plivo: evaluate SIP trunk interoperability with ElevenLabs; validate actual account, number, region and routing constraints.
- Legacy provider: preserve existing telephony configuration.

Use dedicated pilot numbers for inbound calls. Do not reroute production numbers during development. Provision number-to-agent-to-organization mappings and verify caller identity, inbound routing, outbound calls, hangup, no-answer, busy, transfer and recording behavior.

For outbound calls, route via the provider factory. Save a dispatch attempt before submitting it. If provider initiation times out, reconcile before any retry or fallback to avoid duplicate calls. Never blindly fail over to OpenAI after an ambiguous external result.

### Post-call webhooks

Receive supported transcription, analysis, call initiation failure and recording events. Verify signatures against the raw request body as required by current provider documentation, validate timestamps where supported, deduplicate events and durably persist before acknowledging. Process asynchronously with retries and a dead-letter/reconciliation mechanism. Handle out-of-order events.

Normalize transcripts, duration, provider IDs, disposition, recordings and available usage data into existing Veerox models. Protect recording access and enforce retention settings.

## 9. Phase 6 — Dashboard and customer experience

Add AI Agent Configuration within the existing calling module. Use existing Next.js, TypeScript, Tailwind and React Query patterns.

- Platform admin: provider selection, pilot enablement, kill switch and integration health.
- Authorized organization admin/customer: agent name, editable script, first message, supported voice and language, permitted tool settings.
- Script draft, save, publish, sync status, validation errors, version history and rollback.
- Agent test calls using authorized test numbers and usage limits.
- Campaign-specific agent/script selection.
- Existing call history, transcripts, CRM, appointments, callbacks and analytics remain accessible.
- Never expose API keys, arbitrary tool URLs, privileged tool definitions or internal tenant mappings to customers.

Proposed routes (align with existing auth and router conventions):

```http
GET    /voice-agents
POST   /voice-agents
GET    /voice-agents/{id}
PATCH  /voice-agents/{id}
POST   /voice-agents/{id}/sync
POST   /voice-agents/{id}/test-call
POST   /voice-agents/{id}/publish
GET    /voice-agents/{id}/versions
POST   /voice-agents/{id}/rollback
PATCH  /admin/voice-provider
```

**Acceptance:** a customer can edit a script, publish it, place a test call using the new version, inspect results and roll back entirely from Veerox.

## 10. Phase 7 — Campaigns, workers and metering

| Worker | Change |
|---|---|
| campaign_dialer.py | Provider-based voice dispatch and external call reconciliation |
| follow_up_dispatcher.py | Provider-based callbacks and follow-up calls |
| whatsapp_dispatcher.py | Preserve existing behavior |
| license_expiry_worker.py | Preserve licensing restrictions |

Retain existing campaign lifecycle and target claiming. Use transactional claims, durable dispatch records, bounded retries and shared concurrency limits. Check kill switches, subscription status, feature entitlements, consent and usage budget at dispatch time. Freeze provider, agent and script version for each call.

Extend existing usage ledger to track ElevenLabs usage and telephony charges without double-counting. Reconcile provider records and track total cost per minute, including AI, telephony and infrastructure. Validate concurrency and duration limits for both providers.

## 11. Security and reliability requirements

| Control | Requirement |
|---|---|
| Secrets | Backend-only encrypted credentials; rotation and redacted logs |
| Tenant isolation | Every resource and operation validated against authenticated tenant |
| Webhook security | Supported request authentication, signature checks, replay defense and deduplication |
| Prompt injection | Server-side authorization and tool allowlists; prompts are untrusted |
| Tool security | Fixed server-owned destinations; validated parameters; prevent arbitrary HTTP/SQL access |
| Idempotency | Prevent duplicate messages, appointments and callbacks |
| Rate limits | Per-tenant, per-tool and provider-level limits |
| Spending limits | Enforce concurrent calls, duration, usage and budget thresholds |
| Privacy | Minimize shared PII; redact logs; secure recordings and transcripts |
| Consent | Enforce calling and messaging permissions, opt-outs, disclosure and recording policy |
| Audit | Track provider changes, script edits, publication, rollback and tool actions |
| Reliability | Durable jobs, retry policies, reconciliation, alerts and dead-letter handling |
| Kill switches | Global and organization-level control for new calls and tool actions |

Assess external-provider data processing, retention and applicable regional regulations before production. Do not send secrets or unrelated customer data to the conversational model. Validate negative cases and ensure disabled/suspended organizations cannot bypass restrictions via direct webhook calls.

## 12. Phase 8 — Testing and acceptance checklist

### Voice functionality
- [ ] Inbound and outbound calls
- [ ] Hindi, English and Hinglish quality
- [ ] Interruptions and barge-in
- [ ] Background noise and silence
- [ ] Human transfer
- [ ] Call termination and recovery

### Business functionality
- [ ] WhatsApp text and template delivery, including policy failures
- [ ] PDF and brochure sharing
- [ ] Appointment booking and concurrent conflict prevention
- [ ] Callback scheduling and execution
- [ ] Lead capture and qualification
- [ ] Campaign and follow-up execution

### Dashboard and security
- [ ] Customer script editing and confirmed remote publication
- [ ] Parallel campaign-specific scripts
- [ ] Script rollback and sync failure recovery
- [ ] Cross-tenant access rejection
- [ ] Webhook authentication and replay defense
- [ ] Duplicate execution prevention

### Production reliability
- [ ] Concurrent call load testing
- [ ] Usage and cost reconciliation
- [ ] Webhook failure recovery
- [ ] Provider outage and ambiguous initiation handling
- [ ] Existing OpenAI voice and WhatsApp regression tests
- [ ] Provider rollback and phone routing restoration

Run existing pytest suite, PostgreSQL/Redis integration tests, frontend checks, mocked provider contract tests and real end-to-end calls in a pilot account. SQLite-only tests cannot establish PostgreSQL locking or concurrency guarantees.

### Comparison criteria

Measure both engines on identical scripts and scenarios: first-audio latency (p50/p95/p99), response latency, naturalness, language quality, interruption handling, tool success rate, call completion, concurrent capacity, total cost per minute and maintenance overhead. Agree on numerical pass thresholds with the team after baseline collection; do not invent benchmark results.

## 13. Phase 9 — Pilot, rollout and rollback

1. Internal testing with dedicated numbers; global flag disabled in production.
2. Enable pilot for one selected organization.
3. Expand to a small consenting customer group after acceptance tests pass.
4. Increase eligible traffic in controlled stages (illustrative targets: 5%, 25%, 50%, 100%).
5. Make ElevenLabs default only after stability, cost and feature parity approval.

At each stage, review error rates, tool failures, latency, costs, consent compliance and customer feedback. Pause rollout on critical failures.

### Rollback runbook

- Disable new ElevenLabs calls and pause affected campaign dispatch.
- Reconcile pending external calls before retrying.
- Switch affected organizations back to the legacy provider for new calls.
- Restore previous inbound number routing if changed.
- Drain active calls or terminate safely; do not migrate live audio sessions blindly.
- Preserve conversations, scripts, usage records and audit history.
- Verify legacy calls and scheduled jobs before resuming campaigns.

## 14. Phase 10 — Eventual legacy voice removal

This phase is **not authorized as part of the initial implementation**. Require explicit approval after successful migration.

- [ ] All critical acceptance tests pass.
- [ ] Feature parity and agreed production observation criteria met.
- [ ] Cost and quality accepted by stakeholders.
- [ ] All organizations, phone numbers, campaigns and callbacks migrated.
- [ ] No live calls or jobs depend on legacy voice code.
- [ ] Backups, previous release and rollback runbook verified.
- [ ] Dependency audit identifies code used by WhatsApp or other services.

Remove only confirmed unused voice-specific components and flags in a separate change. Preserve shared AgentCore, OpenAI chat, WhatsApp, CRM and business services. Perform cleanup migrations separately after compatibility requirements expire.

## 15. Preliminary development estimate

| Work | Estimated working days |
|---|---:|
| Provider architecture | 1–2 |
| Database changes | 1 |
| ElevenLabs agent integration | 2–3 |
| Business tools | 2–3 |
| Telephony | 2–3 |
| Dashboard | 2–3 |
| Workers and campaigns | 1–2 |
| Security and testing | 3–5 |
| Total | 14–22 |

Assumes one AI-assisted developer and reuse of working business services. Repository audit, provider-specific blockers and production observation may extend the schedule. This is a planning estimate, not a commitment.

## 16. Definition of done

ElevenLabs is an opt-in voice provider. Customers can manage scripts, greetings, voices, campaigns, WhatsApp actions, appointment booking, callbacks and CRM from Veerox. Both providers coexist, existing customers remain unaffected, all actions are authenticated and tenant-isolated, usage is tracked, and rollback is tested. The legacy voice engine is retained until a separately approved migration and retirement decision.

## 17. Developer references

Verify current API schemas and supported capabilities before coding:

- https://elevenlabs.io/docs/eleven-agents/overview
- https://elevenlabs.io/docs/api-reference/agents/update
- https://elevenlabs.io/docs/eleven-agents/customization/personalization/overrides
- https://elevenlabs.io/docs/eleven-agents/customization/tools/webhook-tools
- https://elevenlabs.io/docs/eleven-agents/phone-numbers/sip-trunking
- https://elevenlabs.io/docs/eleven-agents/workflows/post-call-webhooks

**Basis and limitations:** This plan is based on the supplied Veerox project context and the preceding implementation discussion. Actual source code, credentials, running infrastructure and provider API responses were not audited for this file. Folder names, routes, models, feature flags and rollout percentages are proposals, not claims of existing implementation. Telephony compatibility, provider-specific call control, webhook contracts and pricing require verification.
