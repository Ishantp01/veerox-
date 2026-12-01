"use client";

import { useState } from "react";
import { Bot, RefreshCw, Plus, CheckCircle2, AlertCircle, Clock, Zap, Phone } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input, Label, Textarea } from "@/components/ui/input";
import { Card, CardHeader, CardContent } from "@/components/ui/card";
import { Spinner } from "@/components/ui/spinner";
import {
  useVoiceAgents,
  useCreateVoiceAgent,
  useUpdateVoiceAgent,
  useSyncVoiceAgent,
  useSetVoiceProvider,
  useElevenLabsNumber,
  useSetElevenLabsNumber,
  useTestCallVoiceAgent,
} from "@/lib/hooks/useVoiceAgents";
import { useAuth } from "@/lib/auth-context";
import { useScripts } from "@/lib/hooks/useScripts";
import type { VoiceAgent } from "@/lib/types";

// ---------------------------------------------------------------------------
// Sync status badge
// ---------------------------------------------------------------------------
function SyncBadge({ status }: { status: VoiceAgent["sync_status"] }) {
  if (status === "synced")
    return (
      <span className="inline-flex items-center gap-1 text-xs font-medium text-emerald-600">
        <CheckCircle2 size={13} /> Synced
      </span>
    );
  if (status === "failed")
    return (
      <span className="inline-flex items-center gap-1 text-xs font-medium text-red-500">
        <AlertCircle size={13} /> Sync failed
      </span>
    );
  return (
    <span className="inline-flex items-center gap-1 text-xs font-medium text-amber-500">
      <Clock size={13} /> Pending sync
    </span>
  );
}

// ---------------------------------------------------------------------------
// Agent card
// ---------------------------------------------------------------------------
function AgentCard({ agent }: { agent: VoiceAgent }) {
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(agent.name);
  const [firstMessage, setFirstMessage] = useState(agent.first_message ?? "");
  const [language, setLanguage] = useState(agent.language);
  const [voiceId, setVoiceId] = useState(agent.voice_id ?? "");
  const [scriptId, setScriptId] = useState(agent.script_id ?? "");

  const updateAgent = useUpdateVoiceAgent();
  const syncAgent = useSyncVoiceAgent();
  const { data: scripts = [] } = useScripts("voice");

  async function handleSave() {
    await updateAgent.mutateAsync({
      id: agent.id,
      name,
      first_message: firstMessage || undefined,
      language,
      voice_id: voiceId || undefined,
      script_id: scriptId || undefined,
    });
    setEditing(false);
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-purple-50 dark:bg-purple-900/20">
              <Bot size={18} className="text-purple-500" />
            </div>
            <div>
              <p className="text-sm font-semibold text-slate-800 dark:text-slate-100">{agent.name}</p>
              <p className="text-xs text-slate-400">
                {agent.external_agent_id ? (
                  <span className="font-mono">{agent.external_agent_id.slice(0, 16)}…</span>
                ) : (
                  "Not yet synced to ElevenLabs"
                )}
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2">
            <SyncBadge status={agent.sync_status} />
            <Button
              size="sm"
              variant="secondary"
              onClick={() => syncAgent.mutate(agent.id)}
              disabled={syncAgent.isPending}
            >
              {syncAgent.isPending ? (
                <Spinner size={14} />
              ) : (
                <RefreshCw size={13} />
              )}
              Sync to ElevenLabs
            </Button>
            <Button size="sm" variant="outline" onClick={() => setEditing((v) => !v)}>
              {editing ? "Cancel" : "Edit"}
            </Button>
          </div>
        </div>
      </CardHeader>

      {editing && (
        <CardContent className="flex flex-col gap-4">
          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={`name-${agent.id}`}>Agent name</Label>
              <Input
                id={`name-${agent.id}`}
                value={name}
                onChange={(e) => setName(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={`lang-${agent.id}`}>Language code</Label>
              <Input
                id={`lang-${agent.id}`}
                value={language}
                placeholder="hi"
                onChange={(e) => setLanguage(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={`voice-${agent.id}`}>ElevenLabs voice ID</Label>
              <Input
                id={`voice-${agent.id}`}
                value={voiceId}
                placeholder="Leave blank for ElevenLabs default"
                onChange={(e) => setVoiceId(e.target.value)}
              />
            </div>
            <div className="flex flex-col gap-1.5">
              <Label htmlFor={`script-${agent.id}`}>Voice script</Label>
              <select
                id={`script-${agent.id}`}
                value={scriptId}
                onChange={(e) => setScriptId(e.target.value)}
                className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
              >
                <option value="">— No script —</option>
                {scripts.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div className="flex flex-col gap-1.5">
            <Label htmlFor={`fm-${agent.id}`}>Opening message</Label>
            <Textarea
              id={`fm-${agent.id}`}
              value={firstMessage}
              rows={2}
              placeholder="Namaste, main Veerox ka AI assistant hoon..."
              onChange={(e) => setFirstMessage(e.target.value)}
            />
          </div>

          <div className="flex justify-end gap-2">
            <Button variant="outline" size="sm" onClick={() => setEditing(false)}>
              Cancel
            </Button>
            <Button size="sm" onClick={handleSave} disabled={updateAgent.isPending}>
              {updateAgent.isPending ? <Spinner size={14} /> : null}
              Save changes
            </Button>
          </div>
        </CardContent>
      )}

      {syncAgent.error ? (
        <CardContent>
          <p className="text-sm text-red-500">{syncAgent.error.message}</p>
        </CardContent>
      ) : null}

      <TestCallPanel agent={agent} />
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Test call — dial one number with this agent before switching the org over
// ---------------------------------------------------------------------------
function TestCallPanel({ agent }: { agent: VoiceAgent }) {
  const [phone, setPhone] = useState("");
  const testCall = useTestCallVoiceAgent();
  const synced = agent.sync_status === "synced" && !!agent.external_agent_id;

  return (
    <CardContent className="flex flex-col gap-2 border-t border-slate-100 pt-4 dark:border-slate-800">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
        <div className="flex flex-1 flex-col gap-1.5">
          <Label htmlFor={`test-phone-${agent.id}`}>Test call</Label>
          <Input
            id={`test-phone-${agent.id}`}
            value={phone}
            inputMode="tel"
            placeholder="Your phone number, e.g. 98765 43210"
            onChange={(e) => setPhone(e.target.value)}
            disabled={!synced}
          />
        </div>
        <Button
          size="sm"
          onClick={() => testCall.mutate({ id: agent.id, to_phone: phone.trim() })}
          disabled={!synced || !phone.trim() || testCall.isPending}
        >
          {testCall.isPending ? <Spinner size={14} /> : <Phone size={13} />}
          Call me
        </Button>
      </div>
      {!synced ? (
        <p className="text-xs text-slate-400">Sync this agent to ElevenLabs to enable test calls.</p>
      ) : null}
      {testCall.data ? (
        <p className="text-sm text-emerald-600 dark:text-emerald-400">
          Calling now. The transcript will appear in Conversations after the call ends.
        </p>
      ) : null}
      {testCall.error ? <p className="text-sm text-red-500">{testCall.error.message}</p> : null}
    </CardContent>
  );
}

// ---------------------------------------------------------------------------
// Provider toggle
// ---------------------------------------------------------------------------
function ProviderToggle({
  currentProvider,
  canManage,
}: {
  currentProvider: string;
  /** Platform admins only (backend enforces this too). */
  canManage: boolean;
}) {
  const setProvider = useSetVoiceProvider();
  const isElevenLabs = currentProvider === "elevenlabs_agents";

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center justify-between gap-3">
          <div>
            <p className="text-sm font-semibold text-slate-800 dark:text-slate-100">Voice pipeline</p>
            <p className="text-xs text-slate-500 mt-0.5">
              {isElevenLabs
                ? "Using ElevenLabs Agents — calls are handled end-to-end by ElevenLabs."
                : "Using OpenAI Realtime — existing Plivo/Twilio + OpenAI pipeline."}
            </p>
          </div>
          <div className="flex items-center gap-2">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-semibold ring-1 ring-inset ${
                isElevenLabs
                  ? "bg-purple-50 text-purple-700 ring-purple-200 dark:bg-purple-900/20 dark:text-purple-300 dark:ring-purple-700"
                  : "bg-slate-100 text-slate-600 ring-slate-200 dark:bg-slate-800 dark:text-slate-300 dark:ring-slate-700"
              }`}
            >
              <Zap size={11} />
              {isElevenLabs ? "ElevenLabs Agents" : "OpenAI Realtime"}
            </span>
            {canManage ? (
              <Button
                size="sm"
                variant={isElevenLabs ? "danger" : "primary"}
                onClick={() =>
                  setProvider.mutate(isElevenLabs ? "openai_realtime" : "elevenlabs_agents")
                }
                disabled={setProvider.isPending}
              >
                {setProvider.isPending ? <Spinner size={14} /> : null}
                {isElevenLabs ? "Switch back to OpenAI" : "Enable ElevenLabs Agents"}
              </Button>
            ) : null}
          </div>
        </div>
        {!canManage ? (
          <p className="mt-2 text-xs text-slate-400">
            Only the platform administrator can switch the voice pipeline.
          </p>
        ) : null}
        {setProvider.error ? (
          <p className="mt-2 text-sm text-red-500">{setProvider.error.message}</p>
        ) : null}
      </CardHeader>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Calling number (ElevenLabs phone number the agent dials from / answers on)
// ---------------------------------------------------------------------------
const TELEPHONY_LABEL: Record<string, string> = {
  twilio: "Twilio",
  sip_trunk: "SIP trunk",
  exotel: "Exotel",
};

/** Select value for "use the org's own Plivo numbers through Veerox". */
const PLIVO_STREAM = "__plivo_stream__";

function PhoneNumberCard({ canManage }: { canManage: boolean }) {
  const { data, isLoading } = useElevenLabsNumber();
  const setNumber = useSetElevenLabsNumber();
  const [pending, setPending] = useState<string | null>(null);

  const numbers = data?.numbers ?? [];
  const viaPlivo = data?.telephony === "plivo_stream";
  const current = viaPlivo ? PLIVO_STREAM : (data?.phone_number_id ?? "");
  const selectValue = pending ?? current;
  const usingPlatformDefault = !current && !!data?.platform_default_phone_number_id;

  function handleSave() {
    const body =
      selectValue === PLIVO_STREAM
        ? { telephony: "plivo_stream" as const }
        : { phone_number_id: selectValue || null };
    setNumber.mutate(body, { onSuccess: () => setPending(null) });
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-lg bg-purple-50 dark:bg-purple-900/20">
            <Phone size={18} className="text-purple-500" />
          </div>
          <div>
            <p className="text-sm font-semibold text-slate-800 dark:text-slate-100">Calling number</p>
            <p className="mt-0.5 text-xs text-slate-500">
              The number your agent calls from and answers on. Use your Plivo numbers through
              Veerox (works for Indian numbers), or a number imported in the ElevenLabs dashboard.
            </p>
          </div>
        </div>
      </CardHeader>
      <CardContent className="flex flex-col gap-3">
        {isLoading ? (
          <Spinner size={14} />
        ) : !data?.configured ? (
          <p className="text-sm text-amber-600 dark:text-amber-400">
            No ElevenLabs API key is configured. Set <code>ELEVENLABS_AGENTS_API_KEY</code> on the
            server.
          </p>
        ) : (
          <>
            {data.error ? <p className="text-sm text-red-500">{data.error}</p> : null}
            {!canManage ? (
              <p className="text-sm text-slate-600 dark:text-slate-300">
                {(() => {
                  if (viaPlivo) return "Your Plivo numbers, through Veerox";
                  const selected = numbers.find((n) => n.selected);
                  if (selected) return `${selected.phone_number}${selected.label ? ` · ${selected.label}` : ""}`;
                  return "No number assigned yet. Ask the platform administrator to assign one.";
                })()}
              </p>
            ) : (
              <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
                <div className="flex flex-1 flex-col gap-1.5">
                  <Label htmlFor="el-number">Number</Label>
                  <select
                    id="el-number"
                    value={selectValue}
                    onChange={(e) => setPending(e.target.value)}
                    className="w-full rounded-md border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary-500 dark:border-slate-700 dark:bg-slate-800 dark:text-slate-100"
                  >
                    <option value="">
                      {data.platform_default_phone_number_id
                        ? "— Platform default number —"
                        : "— Not selected —"}
                    </option>
                    <option value={PLIVO_STREAM}>
                      My Plivo numbers, through Veerox (recommended for Indian numbers)
                    </option>
                    {numbers.map((n) => (
                      <option
                        key={n.phone_number_id}
                        value={n.phone_number_id}
                        disabled={n.provider !== "twilio" && n.provider !== "sip_trunk"}
                      >
                        {n.phone_number}
                        {n.label ? ` · ${n.label}` : ""} ({TELEPHONY_LABEL[n.provider] ?? n.provider})
                      </option>
                    ))}
                  </select>
                </div>
                <Button
                  size="sm"
                  onClick={handleSave}
                  disabled={setNumber.isPending || selectValue === current}
                >
                  {setNumber.isPending ? <Spinner size={14} /> : null}
                  Save number
                </Button>
              </div>
            )}
            {usingPlatformDefault ? (
              <p className="text-xs text-slate-500">
                Using the platform default number. Pick one to give this org its own.
              </p>
            ) : null}
            {setNumber.error ? (
              <p className="text-sm text-red-500">{setNumber.error.message}</p>
            ) : null}
          </>
        )}
      </CardContent>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// New agent form
// ---------------------------------------------------------------------------
function NewAgentForm({ onDone }: { onDone: () => void }) {
  const [name, setName] = useState("My AI Agent");
  const [firstMessage, setFirstMessage] = useState("");
  const [language, setLanguage] = useState("hi");
  const createAgent = useCreateVoiceAgent();

  async function handleCreate() {
    await createAgent.mutateAsync({
      name,
      first_message: firstMessage || undefined,
      language,
    });
    onDone();
  }

  return (
    <Card>
      <CardHeader>
        <p className="text-sm font-semibold text-slate-800 dark:text-slate-100">New agent</p>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="new-name">Agent name</Label>
            <Input id="new-name" value={name} onChange={(e) => setName(e.target.value)} />
          </div>
          <div className="flex flex-col gap-1.5">
            <Label htmlFor="new-lang">Language code</Label>
            <Input
              id="new-lang"
              value={language}
              placeholder="hi"
              onChange={(e) => setLanguage(e.target.value)}
            />
          </div>
        </div>
        <div className="flex flex-col gap-1.5">
          <Label htmlFor="new-fm">Opening message</Label>
          <Textarea
            id="new-fm"
            value={firstMessage}
            rows={2}
            placeholder="Namaste, main Veerox ka AI assistant hoon..."
            onChange={(e) => setFirstMessage(e.target.value)}
          />
        </div>
        <div className="flex justify-end gap-2">
          <Button variant="outline" size="sm" onClick={onDone}>
            Cancel
          </Button>
          <Button size="sm" onClick={handleCreate} disabled={createAgent.isPending || !name.trim()}>
            {createAgent.isPending ? <Spinner size={14} /> : null}
            Create agent
          </Button>
        </div>
      </CardContent>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Main view
// ---------------------------------------------------------------------------
export function VoiceAgentsView() {
  const { data: agents = [], isLoading } = useVoiceAgents();
  const { user } = useAuth();
  // Provider switch + number assignment are platform-admin only (backend enforces it).
  const canManage = !!user?.is_superuser;
  const [showNewForm, setShowNewForm] = useState(false);

  const orgProvider = agents[0]?.org_voice_provider ?? "openai_realtime";

  if (isLoading) {
    return (
      <div className="flex items-center justify-center py-20">
        <Spinner />
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-6 p-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-bold text-slate-900 dark:text-white">ElevenLabs Agents</h1>
          <p className="mt-1 text-sm text-slate-500">
            Configure AI voice agents powered by ElevenLabs. Create an agent, sync your script,
            then enable ElevenLabs Agents for this org.
          </p>
        </div>
        <Button size="sm" onClick={() => setShowNewForm(true)} disabled={showNewForm}>
          <Plus size={14} />
          New agent
        </Button>
      </div>

      <ProviderToggle currentProvider={orgProvider} canManage={canManage} />

      <PhoneNumberCard canManage={canManage} />

      {showNewForm && <NewAgentForm onDone={() => setShowNewForm(false)} />}

      {agents.length === 0 && !showNewForm ? (
        <div className="rounded-xl border border-dashed border-slate-300 bg-slate-50 py-16 text-center dark:border-slate-700 dark:bg-slate-800/40">
          <Bot size={32} className="mx-auto mb-3 text-slate-400" />
          <p className="text-sm font-medium text-slate-600 dark:text-slate-300">No agents yet</p>
          <p className="mt-1 text-xs text-slate-400">
            Create an agent, attach a script, then sync it to ElevenLabs.
          </p>
          <Button size="sm" className="mt-4" onClick={() => setShowNewForm(true)}>
            <Plus size={14} /> Create first agent
          </Button>
        </div>
      ) : (
        <div className="flex flex-col gap-4">
          {agents.map((agent) => (
            <AgentCard key={agent.id} agent={agent} />
          ))}
        </div>
      )}

      <div className="rounded-lg border border-blue-100 bg-blue-50 p-4 text-sm text-blue-700 dark:border-blue-900/40 dark:bg-blue-900/10 dark:text-blue-300">
        <strong>How to test:</strong> Import a number in the ElevenLabs dashboard → pick it under{" "}
        <em>Calling number</em> → create an agent → attach a voice script → click{" "}
        <em>Sync to ElevenLabs</em> → enable ElevenLabs Agents above → place a call from the Dial
        page. Make sure <code>ELEVENLABS_AGENTS_ENABLED=true</code> is set on Render.
      </div>
    </div>
  );
}
