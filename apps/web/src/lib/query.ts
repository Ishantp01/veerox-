import { QueryClient } from "@tanstack/react-query";

/**
 * Single QueryClient factory. Defaults tuned for an operator dashboard:
 * - retry transient failures 3x with backoff, but never retry an auth
 *   failure (401/403) — a bad/missing admin token will never succeed on
 *   retry, so retrying just delays the error state the user needs to see
 * - refetch on window focus — tab-switching back to a stale page (e.g.
 *   after a call ended or a limit was hit elsewhere) should show current
 *   state immediately rather than waiting on the next poll tick
 * - 10s staleTime baseline; individual queries override refetchInterval for live data
 */
export function makeQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: (failureCount, error) => {
          const status = (error as { status?: number } | undefined)?.status;
          if (status === 401 || status === 403) return false;
          return failureCount < 3;
        },
        retryDelay: (attempt) => Math.min(1000 * 2 ** attempt, 8000),
        refetchOnWindowFocus: true,
        staleTime: 10_000,
      },
    },
  });
}

/**
 * Centralized query keys — the single source of truth for cache identity.
 * Mutations invalidate by these keys so the UI reconciles automatically.
 *
 * Convention mirrors the UI plan §6.2.
 */
export const queryKeys = {
  stats: () => ["stats"] as const,
  chatLeads: (filters?: { channel?: string; search?: string; sort?: string }) =>
    ["chat", "leads", filters ?? {}] as const,
  chatThread: (userId: string, limit: number, channel?: string) =>
    ["chat", "thread", userId, limit, channel ?? ""] as const,
  conversations: (filters?: { channel?: string; status?: string; sort?: string }) =>
    ["conversations", filters ?? {}] as const,
  conversationMessages: (id: string) => ["conversation", id, "messages"] as const,
  leads: (filters?: { intent?: string; channel?: string; status?: string; sort?: string }) =>
    ["leads", filters ?? {}] as const,
  lead: (id: string) => ["leads", "detail", id] as const,
  humanSupport: (filters?: { channel?: string }) => ["humanSupport", filters ?? {}] as const,
  killSwitch: () => ["kill-switch"] as const,
  prompts: () => ["prompts"] as const,
  tools: () => ["tools"] as const,
  script: () => ["script"] as const,
  scripts: (channel: "voice" | "whatsapp" = "voice") => ["scripts", channel] as const,
  qualificationCriteriaPresets: () => ["qualification-criteria-presets"] as const,
  leadStatusPresets: () => ["lead-status-presets"] as const,
  orgNumbers: () => ["org-numbers"] as const,
  settings: () => ["settings"] as const,
  whatsappSettings: () => ["settings", "whatsapp"] as const,
  callingSettings: () => ["settings", "calling"] as const,
  countryCodeSettings: () => ["settings", "country-code"] as const,
  openaiKeySettings: () => ["settings", "openai-key"] as const,
  plivoCredentialsSettings: () => ["settings", "plivo-credentials"] as const,
  twilioCredentialsSettings: () => ["settings", "twilio-credentials"] as const,
  metaCredentialsSettings: () => ["settings", "meta-credentials"] as const,
  campaigns: (channel?: string) => ["campaigns", channel ?? ""] as const,
  campaign: (id: string) => ["campaigns", "detail", id] as const,
  reportsTimeseries: (days: number) => ["reports", "timeseries", days] as const,
  reportsCampaigns: () => ["reports", "campaigns"] as const,
  contacts: (q?: string) => ["contacts", q ?? ""] as const,
  contact: (id: string) => ["contacts", "detail", id] as const,
  appointments: (filters?: { status?: string; sort?: string }) =>
    ["appointments", filters ?? {}] as const,
  followUpRules: (channel?: string) => ["follow-up-rules", channel ?? null] as const,
  followUpTasks: (filters?: { status?: string; sort?: string }) => ["follow-up-tasks", filters ?? {}] as const,
  leadFollowUps: (filters?: { due?: boolean }) => ["lead-follow-ups", filters ?? {}] as const,
  templates: (filters?: { active?: boolean; numberId?: string }) =>
    ["whatsapp-templates", filters ?? {}] as const,
  whatsappAssets: () => ["whatsapp-assets"] as const,
  conversationEngineStatus: () => ["conversation-engine", "status"] as const,
  conversationEngineKnowledge: () => ["conversation-engine", "knowledge"] as const,
  conversationEngineTurns: (filters: object) =>
    ["conversation-engine", "turns", filters] as const,
  conversationEngineConfig: () => ["conversation-engine", "config"] as const,
  conversationEngineVersions: () => ["conversation-engine", "versions"] as const,
  conversationEngineAudit: () => ["conversation-engine", "audit"] as const,
  conversationEngineTemplates: () => ["conversation-engine", "templates"] as const,
  conversationEngineScripts: () => ["conversation-engine", "scripts"] as const,
  conversationEngineMetrics: (filters: object) =>
    ["conversation-engine", "metrics", filters] as const,
  platformSettings: () => ["platform-settings"] as const,
  socialLinks: () => ["social-links"] as const,
};

/**
 * Polling intervals (ms) per the UI plan §6.3 live-data strategy.
 * Centralized so the cadence is consistent and tunable in one place.
 */
export const POLL = {
  liveConversation: 3_000,
  humanSupport: 3_000,
  dashboard: 4_000,
  conversationList: 4_000,
  chatLeads: 1_000,
  chatThread: 1_000,
  leads: 10_000,
  campaigns: 3_000,
  leadFollowUps: 30_000,
  leadFollowUpsDue: 20_000,
} as const;

// ElevenLabs Agents query keys (Phase 6)
// Appended here to avoid modifying the queryKeys object directly — works
// because the export is a plain object, not a frozen one.
export const voiceAgentQueryKeys = {
  voiceAgents: () => ["voice-agents"] as const,
  voiceProvider: () => ["settings", "voice-provider"] as const,
  elevenLabsNumber: () => ["settings", "elevenlabs-number"] as const,
};
