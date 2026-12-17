// Wire protocol v1 between the Face and the Bridge. Every server message carries v: 1.

export type ReactorState = "idle" | "thinking" | "speaking" | "error";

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

export type ServerMessage =
  | { v: 1; type: "hello"; model: string; today_cost_usd: number; daily_cap_usd: number }
  | { v: 1; type: "state"; state: ReactorState; session_id?: string }
  | { v: 1; type: "chat.delta"; session_id: string; text: string }
  | {
      v: 1;
      type: "chat.done";
      session_id: string;
      stop_reason: string | null;
      model: string;
      usage: Usage | null;
      cost_usd: number | null;
      today_cost_usd: number;
      detail: string | null;
    }
  | { v: 1; type: "chat.error"; session_id: string | null; code: string; message: string };

export type ClientMessage =
  | { type: "chat.send"; session_id: string; text: string }
  | { type: "chat.cancel"; session_id: string };

const SERVER_TYPES = new Set(["hello", "state", "chat.delta", "chat.done", "chat.error"]);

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
