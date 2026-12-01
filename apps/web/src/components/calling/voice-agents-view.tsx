"use client";

import { useState } from "react";
import { Bot, RefreshCw, Plus, CheckCircle2, AlertCircle, Clock, Zap } from "lucide-react";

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
} from "@/lib/hooks/useVoiceAgents";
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
                <Spinner size="sm" />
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
              {updateAgent.isPending ? <Spinner size="sm" /> : null}
              Save changes
            </Button>
          </div>
        </CardContent>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Provider toggle
// ---------------------------------------------------------------------------
function ProviderToggle({ currentProvider }: { currentProvider: string }) {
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
            <Button
              size="sm"
              variant={isElevenLabs ? "danger" : "primary"}
              onClick={() =>
                setProvider.mutate(isElevenLabs ? "openai_realtime" : "elevenlabs_agents")
              }
              disabled={setProvider.isPending}
            >
              {setProvider.isPending ? <Spinner size="sm" /> : null}
              {isElevenLabs ? "Switch back to OpenAI" : "Enable ElevenLabs Agents"}
            </Button>
          </div>
        </div>
      </CardHeader>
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
            {createAgent.isPending ? <Spinner size="sm" /> : null}
            Create agent
          </Button>
        </div>
      </CardBody>
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Main view
// ---------------------------------------------------------------------------
export function VoiceAgentsView() {
  const { data: agents = [], isLoading } = useVoiceAgents();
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

      <ProviderToggle currentProvider={orgProvider} />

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
        <strong>How to test:</strong> Create an agent → attach a voice script → click{" "}
        <em>Sync to ElevenLabs</em> → enable ElevenLabs Agents above → place a call from the Dial
        page. Make sure <code>ELEVENLABS_AGENTS_ENABLED=true</code> is set on Render.
      </div>
    </div>
  );
}
