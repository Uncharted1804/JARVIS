// Wire protocol v1 between the Face and the Bridge. Every server message carries v: 1.

export type ReactorState =
  | "idle"
  | "listening"
  | "transcribing"
  | "thinking"
  | "speaking"
  | "executing" // Phase 3a: a tool is running
  | "error";

export type VoiceMode = "voice" | "text";

export interface Usage {
  input_tokens: number;
  output_tokens: number;
  cache_read_input_tokens: number;
  cache_creation_input_tokens: number;
}

/** A page or search result the answer drew on (Phase 3a). */
export interface ToolSource {
  title: string;
  url: string;
}

export type ToolLevel = "L1" | "L2" | "L3";

export interface SessionSummary {
  id: string;
  created_at: number;
  updated_at?: number; // Phase 4: last finished turn
  title: string;
  message_count: number;
  busy: boolean;
}

/** Long-term memory (Phase 4, ADR-0010). Times are epoch seconds. */
export type MemoryKind = "fact" | "preference" | "person" | "episode";

export interface MemoryItem {
  id: number;
  kind: MemoryKind;
  text: string;
  source: "user_said" | "user_edited" | "summary";
  session_id: string | null;
  created_at: number;
  updated_at: number;
  pinned: boolean;
  superseded_by: number | null; // replaced by a newer memory: kept as history, not used
}

/** GET /api/sessions/{id}/messages: a stored chat, for showing it after a restart. */
export interface StoredMessage {
  role: "user" | "assistant";
  text: string;
}

/** GET /health → llm. `reachable`/`model_present` are null when not checked (Claude). */
export interface LlmHealth {
  provider: "ollama" | "claude";
  model: string;
  reachable: boolean | null;
  model_present: boolean | null;
  credential_present?: boolean;
  /** Set when Ollama failed to load the model twice in a row; cleared when a chat works. */
  load_error?: string;
}

/** GET /health → voice.hotkeys (system-wide keys, Phase 2b). */
export interface HotkeyHealth {
  enabled: boolean;
  running: boolean;
  push_to_talk: string; // e.g. "ctrl+alt+j" (hold)
  stop: string;
  toggle_listening: string;
  error: string | null;
}

/** GET /health → voice. */
export interface VoiceHealth {
  enabled: boolean;
  stt: { model: string; device: string; loaded: boolean };
  tts: { voice: string; loaded: boolean };
  models_present: boolean;
  // Phase 2b
  wake?: { enabled: boolean; model: string; loaded: boolean; listening: boolean; models_present: boolean };
  hotkeys?: HotkeyHealth;
}

export interface Health {
  status: string;
  version: string;
  uptime_s: number;
  llm: LlmHealth;
  voice?: VoiceHealth;
}

export type ServerMessage =
  | {
      v: 1;
      type: "hello";
      model: string;
      provider: string;
      paid: boolean;
      // Only for a paid provider (Claude):
      today_cost_usd?: number;
      daily_cap_usd?: number;
      memory?: { enabled: boolean; paused: boolean }; // Phase 4
    }
  | { v: 1; type: "state"; state: ReactorState; session_id?: string }
  | { v: 1; type: "chat.delta"; session_id: string; text: string }
  | {
      v: 1;
      type: "chat.done";
      session_id: string;
      // Normalised, Claude vocabulary: end_turn | max_tokens | refusal | cancelled | ...
      // Always use this one. `done_reason` is Ollama's raw value (stop | length), info only.
      stop_reason: string | null;
      done_reason?: string | null;
      model: string;
      prompt_tokens: number | null;
      output_tokens: number | null;
      detail: string | null;
      // Free/local provider (Ollama):
      tokens_per_s?: number | null;
      // Paid provider (Claude) only:
      usage?: Usage | null;
      cost_usd?: number | null;
      today_cost_usd?: number;
    }
  | { v: 1; type: "chat.error"; session_id: string | null; code: string; message: string }
  // Tools (Phase 3a, ADR-0008).
  | {
      v: 1;
      type: "tool_started";
      session_id: string;
      call_id: string;
      tool: string;
      label: string; // "Searching the web: …", "Reading theverge.com…"
    }
  | {
      v: 1;
      type: "tool_finished";
      session_id: string;
      call_id: string;
      tool: string;
      // allowed | approved | denied | timeout | refused | invalid | unknown | failed |
      // tool_timeout | error
      decision: string;
      summary: string; // "Searched: dune 3 leaks"
      error: boolean;
      duration_ms: number;
    }
  // An L2 action waits for Approve/Deny (no answer within timeout_s = deny).
  | {
      v: 1;
      type: "approval_request";
      id: string;
      session_id: string;
      tool: string;
      level: ToolLevel;
      args: Record<string, unknown>;
      after_untrusted: boolean; // requested after web content entered the turn: warn
      // file contents are in this conversation and this call could send them out: warn
      private_data?: boolean;
      // why a web call asks (Phase 5a.1): memories in it, or a link after web content
      reason?: "memory_text" | "new_url_after_web" | null;
      timeout_s: number;
    }
  // Memory (Phase 4): a save during a turn (shown as a chip with Undo), deletions and
  // the pause switch (from any client).
  | {
      v: 1;
      type: "memory.saved";
      session_id: string;
      memory: MemoryItem;
      superseded: number[];
    }
  // A "remember ..." request the extractor didn't keep: "Not saved: <reason>".
  | { v: 1; type: "memory.not_saved"; session_id: string; reason: string }
  | { v: 1; type: "memory.deleted"; ids: number[]; session_id?: string }
  | { v: 1; type: "memory.paused"; paused: boolean }
  // Sent before chat.done when the answer used web results.
  | { v: 1; type: "sources"; session_id: string; sources: ToolSource[] }
  // Voice (Phase 2a). An empty transcript means nothing was understood (no chat request).
  | {
      v: 1;
      type: "voice.transcript";
      session_id: string;
      text: string;
      stt_ms: number;
      audio_s?: number;
    }
  | {
      v: 1;
      type: "voice.speaking";
      active: boolean;
      session_id?: string | null;
      release_to_audio_ms?: number;
      wake_to_audio_ms?: number; // hands-free turns: wake word -> first audio
    }
  | { v: 1; type: "voice.level"; rms: number }
  // Phase 2b: the wake word was heard (JARVIS now listens for the command).
  | { v: 1; type: "voice.wake"; score: number; session_id?: string }
  // Always-listening switch (sent on connect and on every change, by any client).
  | { v: 1; type: "voice.listening_mode"; always_on: boolean }
  // Something the Bridge did on its own (Phase 5c: memory_unload, the model was unloaded).
  | { v: 1; type: "system_notice"; code: string; message: string }
  | {
      v: 1;
      type: "voice.error";
      session_id: string | null;
      // mic_unavailable | stt_failed | voice_models_missing | tts_failed | voice_disabled |
      // wake_failed
      code: string;
      message: string;
    };

export type ClientMessage =
  | { type: "chat.send"; session_id: string; text: string }
  | { type: "chat.cancel"; session_id: string }
  | { type: "voice.ptt_start"; session_id: string }
  | { type: "voice.ptt_stop"; session_id: string }
  | { type: "voice.stop_speaking" }
  | { type: "voice.mode"; mode: VoiceMode }
  | { type: "voice.set_listening"; always_on: boolean }
  // The session this Face shows: hands-free and hotkey turns go there.
  | { type: "session.focus"; session_id: string }
  // Answer to an approval_request from this connection (other ids are ignored).
  | { type: "approval_response"; id: string; approve: boolean }
  // The first message on every connection: the Bridge closes with 4401 otherwise.
  | { type: "auth"; token: string };

const SERVER_TYPES = new Set([
  "hello",
  "state",
  "chat.delta",
  "chat.done",
  "chat.error",
  "voice.transcript",
  "voice.speaking",
  "voice.level",
  "voice.error",
  "voice.wake",
  "voice.listening_mode",
  "tool_started",
  "tool_finished",
  "approval_request",
  "sources",
  "memory.saved",
  "memory.not_saved",
  "memory.deleted",
  "memory.paused",
  "system_notice",
]);

/** Parse a raw frame; returns null for anything that isn't a known v1 message. */
export function parseServerMessage(raw: string): ServerMessage | null {
  let data: unknown;
  try {
    data = JSON.parse(raw);
  } catch {
    return null;
  }
  if (typeof data !== "object" || data === null) return null;
  const m = data as { v?: unknown; type?: unknown };
  if (m.v !== 1 || typeof m.type !== "string" || !SERVER_TYPES.has(m.type)) return null;
  return data as ServerMessage;
}

// ---- capabilities (Phase 5a, GET /capabilities) ---------------------------------------

export type Level = "L1" | "L2" | "L3";

export interface BuiltinTool {
  name: string;
  description: string;
  level: Level;
  enabled: boolean;
  network: string;
  uses_network: boolean;
  data_sent: string;
}

export interface McpToolInfo {
  name: string;
  jarvis_name: string;
  level: Level | null; // null: not in the allowlist (hidden from the model)
  exposed: boolean;
  annotations: Record<string, unknown>;
  listed?: boolean; // false: in the config, not seen from the server yet
}

export type McpStatus = "stopped" | "starting" | "running" | "restarting" | "failed" | "disabled";

export interface McpServerInfo {
  name: string;
  status: McpStatus;
  enabled: boolean;
  transport: string;
  package: string;
  version: string;
  server_version: string | null;
  pid: number | null;
  restarts: number;
  last_error: string | null;
  sandbox: string | null;
  tools: McpToolInfo[];
}

export interface IntegrationInfo {
  key: string;
  name: string;
  server: string;
  can: string[];
  needs: string[];
  setup_url: string;
  url_verified: boolean;
  server_url: string;
  levels: Record<string, string>;
  connected: boolean;
  keywords: string[];
}

export interface Capabilities {
  tools: BuiltinTool[];
  mcp: { servers: McpServerInfo[]; config_error: string | null };
  integrations: IntegrationInfo[];
  max_rounds: number;
  max_exposed: number;
}
