// Wire protocol v1 between the Face and the Bridge. Every server message carries v: 1.

export type ReactorState =
  | "idle"
  | "listening"
  | "transcribing"
  | "thinking"
  | "speaking"
  | "error";

export type VoiceMode = "voice" | "text";

export interface Usage {
  input_tokens: number;
  output_tokens: number;
  cache_read_input_tokens: number;
  cache_creation_input_tokens: number;
}

export interface SessionSummary {
  id: string;
  created_at: number;
  title: string;
  message_count: number;
  busy: boolean;
}

/** GET /health → llm. `reachable`/`model_present` are null when not checked (Claude). */
export interface LlmHealth {
  provider: "ollama" | "claude";
  model: string;
  reachable: boolean | null;
  model_present: boolean | null;
  credential_present?: boolean;
}

/** GET /health → voice. */
export interface VoiceHealth {
  enabled: boolean;
  stt: { model: string; device: string; loaded: boolean };
  tts: { voice: string; loaded: boolean };
  models_present: boolean;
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
    }
  | { v: 1; type: "voice.level"; rms: number }
  | {
      v: 1;
      type: "voice.error";
      session_id: string | null;
      // mic_unavailable | stt_failed | voice_models_missing | tts_failed | voice_disabled
      code: string;
      message: string;
    };

export type ClientMessage =
  | { type: "chat.send"; session_id: string; text: string }
  | { type: "chat.cancel"; session_id: string }
  | { type: "voice.ptt_start"; session_id: string }
  | { type: "voice.ptt_stop"; session_id: string }
  | { type: "voice.stop_speaking" }
  | { type: "voice.mode"; mode: VoiceMode };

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
