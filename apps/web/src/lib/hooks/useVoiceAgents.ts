/**
 * ElevenLabs Agents — data hooks (Phase 6).
 *
 * Thin React Query wrappers over the new /admin/voice-agents endpoints.
 * When ELEVENLABS_AGENTS_ENABLED=false the backend still serves these
 * endpoints; they just return empty arrays until an agent is created.
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { apiFetch } from "@/lib/api";
import { voiceAgentQueryKeys } from "@/lib/query";
import type {
  ElevenLabsNumberSettings,
  VoiceAgentTestCallResult,
  VoiceAgent,
  VoiceAgentCreateInput,
  VoiceAgentUpdateInput,
} from "@/lib/types";

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

/** GET /admin/voice-agents → VoiceAgent[] */
export function useVoiceAgents() {
  return useQuery<VoiceAgent[]>({
    queryKey: voiceAgentQueryKeys.voiceAgents(),
    queryFn: () => apiFetch<VoiceAgent[]>("/admin/voice-agents"),
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

/** POST /admin/voice-agents */
export function useCreateVoiceAgent() {
  const qc = useQueryClient();
  return useMutation<VoiceAgent, Error, VoiceAgentCreateInput>({
    mutationFn: (body) =>
      apiFetch<VoiceAgent>("/admin/voice-agents", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: voiceAgentQueryKeys.voiceAgents() }),
  });
}

/** PATCH /admin/voice-agents/{id} */
export function useUpdateVoiceAgent() {
  const qc = useQueryClient();
  return useMutation<VoiceAgent, Error, VoiceAgentUpdateInput>({
    mutationFn: ({ id, ...body }) =>
      apiFetch<VoiceAgent>(`/admin/voice-agents/${id}`, {
        method: "PATCH",
        body: JSON.stringify(body),
      }),
    onSuccess: () => qc.invalidateQueries({ queryKey: voiceAgentQueryKeys.voiceAgents() }),
  });
}

/** POST /admin/voice-agents/{id}/sync — push config to ElevenLabs */
export function useSyncVoiceAgent() {
  const qc = useQueryClient();
  return useMutation<VoiceAgent, Error, string>({
    mutationFn: (id) =>
      apiFetch<VoiceAgent>(`/admin/voice-agents/${id}/sync`, { method: "POST" }),
    onSuccess: () => qc.invalidateQueries({ queryKey: voiceAgentQueryKeys.voiceAgents() }),
  });
}

/** PUT /admin/settings/voice-provider — switch org between providers */
export function useSetVoiceProvider() {
  const qc = useQueryClient();
  return useMutation<{ voice_agent_provider: string }, Error, string>({
    mutationFn: (voice_agent_provider) =>
      apiFetch<{ voice_agent_provider: string }>("/admin/settings/voice-provider", {
        method: "PUT",
        body: JSON.stringify({ voice_agent_provider }),
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: voiceAgentQueryKeys.voiceAgents() });
      qc.invalidateQueries({ queryKey: voiceAgentQueryKeys.voiceProvider() });
    },
  });
}

/** GET /admin/settings/elevenlabs-number — org's number + numbers in the ElevenLabs workspace */
export function useElevenLabsNumber() {
  return useQuery<ElevenLabsNumberSettings>({
    queryKey: voiceAgentQueryKeys.elevenLabsNumber(),
    queryFn: () => apiFetch<ElevenLabsNumberSettings>("/admin/settings/elevenlabs-number"),
  });
}

/** PUT /admin/settings/elevenlabs-number — pick an ElevenLabs number (null clears it),
 * or `{ telephony: "plivo_stream" }` to use the org's Plivo numbers through Veerox. */
export function useSetElevenLabsNumber() {
  const qc = useQueryClient();
  return useMutation<
    ElevenLabsNumberSettings,
    Error,
    { phone_number_id?: string | null; telephony?: "plivo_stream" }
  >({
    mutationFn: (body) =>
      apiFetch<ElevenLabsNumberSettings>("/admin/settings/elevenlabs-number", {
        method: "PUT",
        body: JSON.stringify(body),
      }),
    onSuccess: (data) => qc.setQueryData(voiceAgentQueryKeys.elevenLabsNumber(), data),
  });
}

/** POST /admin/voice-agents/{id}/test-call — dial one number with this agent */
export function useTestCallVoiceAgent() {
  return useMutation<VoiceAgentTestCallResult, Error, { id: string; to_phone: string }>({
    mutationFn: ({ id, to_phone }) =>
      apiFetch<VoiceAgentTestCallResult>(`/admin/voice-agents/${id}/test-call`, {
        method: "POST",
        body: JSON.stringify({ to_phone }),
      }),
  });
}
