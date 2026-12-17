import type { ReactorState, ServerMessage, SessionSummary } from "./protocol";

export type ConnState = "connecting" | "open" | "closed" | "unauthorized";

export interface ChatMessage {
  id: string;
  role: "user" | "assistant" | "notice";
  text: string;
  streaming?: boolean;
  meta?: string;
  error?: boolean;
}

export interface AppState {
  conn: ConnState;
  model: string | null;
  todayCost: number;
  dailyCap: number | null;
  reactor: ReactorState;
  credential: boolean | null;
  sessions: SessionSummary[];
  activeId: string | null;
  transcripts: Record<string, ChatMessage[]>;
  busy: Record<string, boolean>;
  banner: string | null;
}

export const initialState: AppState = {
  conn: "connecting",
  model: null,
  todayCost: 0,
  dailyCap: null,
  reactor: "idle",
  credential: null,
  sessions: [],
  activeId: null,
  transcripts: {},
  busy: {},
  banner: null,
};

export type Action =
  | { kind: "conn"; conn: ConnState }
  | { kind: "health"; credential: boolean; model: string }
  | { kind: "sessions"; sessions: SessionSummary[]; todayCost?: number }
  | { kind: "created"; session: SessionSummary }
  | { kind: "deleted"; id: string }
  | { kind: "select"; id: string }
  | { kind: "sent"; sessionId: string; text: string }
  | { kind: "banner"; text: string | null }
  | { kind: "server"; msg: ServerMessage };

let counter = 0;
const nextId = () => `m${++counter}`;

function updateTranscript(
  state: AppState,
  sid: string,
  fn: (msgs: ChatMessage[]) => ChatMessage[],
): AppState {
  return { ...state, transcripts: { ...state.transcripts, [sid]: fn(state.transcripts[sid] ?? []) } };
}

function closeStreaming(msgs: ChatMessage[], meta?: string): ChatMessage[] {
  const last = msgs[msgs.length - 1];
  if (last && last.role === "assistant" && last.streaming) {
    const closed: ChatMessage = { ...last, streaming: false };
    if (meta !== undefined) closed.meta = meta;
    return [...msgs.slice(0, -1), closed];
  }
  return msgs;
}

export function formatUsd(n: number): string {
  return n < 0.01 ? `$${n.toFixed(4)}` : `$${n.toFixed(2)}`;
}

function doneMeta(msg: Extract<ServerMessage, { type: "chat.done" }>): string {
  const parts: string[] = [];
  if (msg.usage) parts.push(`${msg.usage.input_tokens} in / ${msg.usage.output_tokens} out`);
  if (msg.cost_usd !== null) parts.push(formatUsd(msg.cost_usd));
  if (msg.stop_reason === "cancelled") parts.push("stopped");
  return parts.join(" · ");
}

function reduceServer(state: AppState, msg: ServerMessage): AppState {
  switch (msg.type) {
    case "hello":
      return { ...state, model: msg.model, todayCost: msg.today_cost_usd, dailyCap: msg.daily_cap_usd };
    case "state":
      return { ...state, reactor: msg.state };
    case "chat.delta":
      return updateTranscript(state, msg.session_id, (msgs) => {
        const last = msgs[msgs.length - 1];
        if (last && last.role === "assistant" && last.streaming) {
          return [...msgs.slice(0, -1), { ...last, text: last.text + msg.text }];
        }
        return [...msgs, { id: nextId(), role: "assistant", text: msg.text, streaming: true }];
      });
    case "chat.done": {
      let next = updateTranscript(state, msg.session_id, (msgs) => {
        const closed = closeStreaming(msgs, doneMeta(msg));
        if (msg.detail) {
          const notice: ChatMessage = {
            id: nextId(),
            role: "notice",
            text: msg.detail,
            error: msg.stop_reason === "refusal" || msg.stop_reason === "max_tokens",
          };
          return [...closed, notice];
        }
        return closed;
      });
      next = { ...next, todayCost: msg.today_cost_usd, busy: { ...next.busy, [msg.session_id]: false } };
      return next;
    }
    case "chat.error": {
      let next: AppState = state;
      if (msg.code === "no_credential") next = { ...next, banner: msg.message, credential: false };
      const sid = msg.session_id;
      if (!sid) return { ...next, banner: next.banner ?? msg.message };
      next = updateTranscript(next, sid, (msgs) => [
        ...closeStreaming(msgs),
        { id: nextId(), role: "notice", text: msg.message, error: true },
      ]);
      // "busy" means the earlier request is still running; don't clear its flag.
      if (msg.code !== "busy") next = { ...next, busy: { ...next.busy, [sid]: false } };
      return next;
    }
  }
}

export function reducer(state: AppState, action: Action): AppState {
  switch (action.kind) {
    case "conn":
      return { ...state, conn: action.conn, reactor: action.conn === "open" ? state.reactor : "idle" };
    case "health":
      return {
        ...state,
        credential: action.credential,
        model: state.model ?? action.model,
        banner: action.credential
          ? state.banner
          : "No Claude credential found. Run `ant auth login` (or set ANTHROPIC_API_KEY as a user environment variable), then restart JARVIS.",
      };
    case "sessions": {
      const activeId =
        state.activeId && action.sessions.some((s) => s.id === state.activeId)
          ? state.activeId
          : (action.sessions[action.sessions.length - 1]?.id ?? null);
      return {
        ...state,
        sessions: action.sessions,
        activeId,
        todayCost: action.todayCost ?? state.todayCost,
      };
    }
    case "created":
      return { ...state, sessions: [...state.sessions, action.session], activeId: action.session.id };
    case "deleted": {
      const sessions = state.sessions.filter((s) => s.id !== action.id);
      const transcripts = { ...state.transcripts };
      delete transcripts[action.id];
      const activeId =
        state.activeId === action.id ? (sessions[sessions.length - 1]?.id ?? null) : state.activeId;
      return { ...state, sessions, transcripts, activeId };
    }
    case "select":
      return { ...state, activeId: action.id };
    case "sent": {
      const next = updateTranscript(state, action.sessionId, (msgs) => [
        ...msgs,
        { id: nextId(), role: "user", text: action.text },
      ]);
      const sessions = next.sessions.map((s) =>
        s.id === action.sessionId && s.message_count === 0 && s.title === "New chat"
          ? { ...s, title: action.text.split("\n")[0]!.slice(0, 48), message_count: 1 }
          : s,
      );
      return { ...next, sessions, busy: { ...next.busy, [action.sessionId]: true } };
    }
    case "banner":
      return { ...state, banner: action.text };
    case "server":
      return reduceServer(state, action.msg);
  }
}
