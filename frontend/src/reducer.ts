import type {
  HotkeyHealth,
  LlmHealth,
  ReactorState,
  ServerMessage,
  SessionSummary,
  StoredMessage,
  ToolLevel,
  ToolSource,
  VoiceHealth,
  VoiceMode,
} from "./protocol";

export type ConnState = "connecting" | "open" | "closed" | "unauthorized";

export interface ChatMessage {
  id: string;
  role: "user" | "assistant" | "notice" | "tool" | "memory";
  text: string;
  memoryId?: number; // role "memory": the "Remembered: …" chip
  notSaved?: boolean; // role "memory": the "Not saved: <reason>" chip (no Undo)
  undone?: boolean; // that memory has since been deleted (Undo or the Memory panel)
  streaming?: boolean;
  meta?: string;
  error?: boolean;
  sources?: ToolSource[];
}

export interface Approval {
  id: string;
  sessionId: string;
  tool: string;
  level: ToolLevel;
  args: Record<string, unknown>;
  afterUntrusted: boolean;
  privateData: boolean;
  reason: string | null;
  timeoutS: number;
  receivedAt: number; // Date.now() when it arrived, for the countdown
}

export interface AppState {
  conn: ConnState;
  model: string | null;
  provider: string | null;
  // Paid provider (Claude): show cost. Free/local (Ollama): show speed, never "$".
  paid: boolean;
  todayCost: number;
  dailyCap: number | null;
  lastTokensPerS: number | null;
  reactor: ReactorState;
  sessions: SessionSummary[];
  activeId: string | null;
  transcripts: Record<string, ChatMessage[]>;
  busy: Record<string, boolean>;
  // Brain problem with a fix (Ollama down, model not pulled, no Claude credential).
  llmBanner: string | null;
  // Anything else worth a banner (rejected token, sessions failed to load).
  banner: string | null;
  // Voice (Phase 2a)
  voiceMode: VoiceMode;
  voiceEnabled: boolean;
  speaking: boolean; // audio is playing (may outlast the text stream)
  level: number; // 0..1, from voice.level while listening or speaking
  lastReleaseToAudioMs: number | null;
  // Voice problem with a fix (models missing, microphone blocked/muted).
  voiceBanner: string | null;
  // Phase 2b
  alwaysOn: boolean; // the Bridge is listening for "Hey JARVIS" (mic open)
  wakeCount: number; // increments on every wake word: the Reactor flashes
  lastWakeToAudioMs: number | null;
  hotkeys: HotkeyHealth | null;
  // Phase 3a
  activity: Record<string, string | null>; // per session: "Searching the web: …"
  approvals: Approval[];
  // Phase 4
  memoryEnabled: boolean;
  memoryPaused: boolean; // nothing is saved or summarised; recall still works
  memoryRev: number; // bumps on every memory change, so an open Memory panel reloads
}

export const initialState: AppState = {
  conn: "connecting",
  model: null,
  provider: null,
  paid: false,
  todayCost: 0,
  dailyCap: null,
  lastTokensPerS: null,
  reactor: "idle",
  sessions: [],
  activeId: null,
  transcripts: {},
  busy: {},
  llmBanner: null,
  banner: null,
  voiceMode: "voice",
  voiceEnabled: true,
  speaking: false,
  level: 0,
  lastReleaseToAudioMs: null,
  voiceBanner: null,
  alwaysOn: false,
  wakeCount: 0,
  lastWakeToAudioMs: null,
  hotkeys: null,
  activity: {},
  approvals: [],
  memoryEnabled: false,
  memoryPaused: false,
  memoryRev: 0,
};

export type Action =
  | { kind: "conn"; conn: ConnState }
  | { kind: "health"; llm: LlmHealth; voice?: VoiceHealth }
  | { kind: "voiceMode"; mode: VoiceMode }
  | { kind: "sessions"; sessions: SessionSummary[]; todayCost?: number }
  | { kind: "created"; session: SessionSummary }
  | { kind: "deleted"; id: string }
  | { kind: "select"; id: string }
  | { kind: "sent"; sessionId: string; text: string }
  | { kind: "banner"; text: string | null }
  | { kind: "approvalAnswered"; id: string }
  | { kind: "history"; sessionId: string; messages: StoredMessage[] }
  | { kind: "renamed"; session: SessionSummary }
  | { kind: "memoryPaused"; paused: boolean }
  | { kind: "memoryChanged" }
  | { kind: "server"; msg: ServerMessage };

export const OLLAMA_DOWN = "Ollama isn't running. Start the Ollama app and try again.";
export const NO_SPEECH = "Didn't catch that. Hold the mic button (or Space) while you speak.";
export const FETCH_VOICE_MODELS =
  "Voice models aren't downloaded. Run: powershell -ExecutionPolicy Bypass -File scripts\\fetch-voice-models.ps1";
// Voice errors that describe a lasting problem, so they also drive the voice banner.
const VOICE_BANNER_ERRORS = new Set(["voice_models_missing", "mic_unavailable"]);

/** The reactor shows "speaking" while audio plays, even after the text has finished. */
export function reactorView(state: AppState): ReactorState {
  if (state.speaking && (state.reactor === "idle" || state.reactor === "speaking")) {
    return "speaking";
  }
  return state.reactor;
}
export const NO_CREDENTIAL =
  "No Claude credential found. Run `ant auth login` (or set ANTHROPIC_API_KEY as a user environment variable), then restart JARVIS.";

export function modelMissing(model: string): string {
  return `Model ${model} isn't downloaded. Run: ollama pull ${model}`;
}

/** The banner text for a health report, or null when the brain is ready. */
export function llmBannerFor(llm: LlmHealth): string | null {
  if (llm.provider === "claude") {
    return llm.credential_present === false ? NO_CREDENTIAL : null;
  }
  if (llm.reachable === false) return OLLAMA_DOWN;
  if (llm.model_present === false) return modelMissing(llm.model);
  if (llm.load_error) return llm.load_error;
  return null;
}

// Error codes that describe the brain's state, so they also drive the banner.
const BRAIN_ERRORS = new Set(["llm_unavailable", "model_missing", "no_credential"]);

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

export function formatTps(n: number | null): string {
  return n === null ? "— tok/s" : `${n.toFixed(1)} tok/s`;
}

function doneMeta(msg: Extract<ServerMessage, { type: "chat.done" }>): string {
  const parts: string[] = [];
  if (msg.prompt_tokens != null && msg.output_tokens != null) {
    parts.push(`${msg.prompt_tokens} in / ${msg.output_tokens} out`);
  }
  if (msg.tokens_per_s != null) parts.push(formatTps(msg.tokens_per_s));
  if (msg.cost_usd != null) parts.push(formatUsd(msg.cost_usd));
  if (msg.stop_reason === "cancelled") parts.push("stopped");
  return parts.join(" · ");
}

function setActivity(state: AppState, sid: string, text: string | null): AppState {
  return { ...state, activity: { ...state.activity, [sid]: text } };
}

function endTurn(state: AppState, sid: string): AppState {
  return {
    ...setActivity(state, sid, null),
    approvals: state.approvals.filter((a) => a.sessionId !== sid),
  };
}

const TOOL_NOTE: Record<string, string> = {
  denied: "denied",
  timeout: "not approved in time",
  refused: "not allowed",
};

function reduceServer(state: AppState, msg: ServerMessage): AppState {
  switch (msg.type) {
    case "tool_started":
      return setActivity(state, msg.session_id, msg.label);
    case "tool_finished": {
      const note = TOOL_NOTE[msg.decision];
      const text = note ? `${msg.tool}: ${note}` : msg.summary;
      const next = updateTranscript(setActivity(state, msg.session_id, null), msg.session_id, (msgs) => [
        ...closeStreaming(msgs),
        { id: nextId(), role: "tool", text, error: msg.error && !note },
      ]);
      // An approval card for this session is settled once its tool call finishes.
      return { ...next, approvals: next.approvals.filter((a) => a.sessionId !== msg.session_id) };
    }
    case "approval_request":
      return {
        ...setActivity(state, msg.session_id, "Waiting for your approval…"),
        approvals: [
          ...state.approvals.filter((a) => a.id !== msg.id),
          {
            id: msg.id,
            sessionId: msg.session_id,
            tool: msg.tool,
            level: msg.level,
            args: msg.args,
            afterUntrusted: msg.after_untrusted,
            privateData: msg.private_data ?? false,
            reason: msg.reason ?? null,
            timeoutS: msg.timeout_s,
            receivedAt: Date.now(),
          },
        ],
      };
    case "sources":
      return updateTranscript(state, msg.session_id, (msgs) => {
        const i = msgs.length - 1;
        const last = msgs[i];
        if (last && last.role === "assistant") {
          return [...msgs.slice(0, i), { ...last, sources: msg.sources }];
        }
        return [...msgs, { id: nextId(), role: "assistant", text: "", sources: msg.sources }];
      });
    case "hello":
      return {
        ...state,
        model: msg.model,
        provider: msg.provider,
        paid: msg.paid,
        todayCost: msg.today_cost_usd ?? state.todayCost,
        dailyCap: msg.daily_cap_usd ?? null,
        memoryEnabled: msg.memory?.enabled ?? false,
        memoryPaused: msg.memory?.paused ?? false,
      };
    case "memory.saved":
      return {
        ...updateTranscript(state, msg.session_id, (msgs) => [
          ...closeStreaming(msgs),
          { id: nextId(), role: "memory", text: msg.memory.text, memoryId: msg.memory.id },
        ]),
        memoryRev: state.memoryRev + 1,
      };
    case "memory.not_saved":
      return updateTranscript(state, msg.session_id, (msgs) => [
        ...closeStreaming(msgs),
        { id: nextId(), role: "memory", text: msg.reason, notSaved: true },
      ]);
    case "memory.deleted": {
      const gone = new Set(msg.ids);
      const transcripts: Record<string, ChatMessage[]> = {};
      for (const [sid, msgs] of Object.entries(state.transcripts)) {
        transcripts[sid] = msgs.map((m) =>
          m.role === "memory" && m.memoryId !== undefined && gone.has(m.memoryId)
            ? { ...m, undone: true }
            : m,
        );
      }
      return { ...state, transcripts, memoryRev: state.memoryRev + 1 };
    }
    case "memory.paused":
      return { ...state, memoryPaused: msg.paused, memoryRev: state.memoryRev + 1 };
    case "system_notice":
      return { ...state, banner: msg.message };
    case "state":
      return {
        ...state,
        reactor: msg.state,
        level: msg.state === "listening" || state.speaking ? state.level : 0,
      };
    case "voice.level":
      return { ...state, level: Math.max(0, Math.min(1, msg.rms)) };
    case "voice.speaking":
      return {
        ...state,
        speaking: msg.active,
        level: msg.active ? state.level : 0,
        lastReleaseToAudioMs: msg.release_to_audio_ms ?? state.lastReleaseToAudioMs,
        lastWakeToAudioMs: msg.wake_to_audio_ms ?? state.lastWakeToAudioMs,
      };
    case "voice.wake":
      return { ...state, wakeCount: state.wakeCount + 1 };
    case "voice.listening_mode":
      return { ...state, alwaysOn: msg.always_on };
    case "voice.transcript": {
      const sid = msg.session_id;
      if (!msg.text) {
        return updateTranscript(state, sid, (msgs) => [
          ...msgs,
          { id: nextId(), role: "notice", text: NO_SPEECH },
        ]);
      }
      // The transcript becomes the user's message, exactly like a typed one.
      const next = reducer(state, { kind: "sent", sessionId: sid, text: msg.text });
      // A transcript proves the microphone works.
      const micOk = next.voiceBanner?.startsWith("Couldn't open the microphone") ||
        next.voiceBanner?.startsWith("Your microphone is sending");
      return { ...next, voiceBanner: micOk ? null : next.voiceBanner };
    }
    case "voice.error": {
      let next: AppState = { ...state, level: 0 };
      if (VOICE_BANNER_ERRORS.has(msg.code)) next = { ...next, voiceBanner: msg.message };
      if (msg.session_id && !VOICE_BANNER_ERRORS.has(msg.code)) {
        next = updateTranscript(next, msg.session_id, (msgs) => [
          ...msgs,
          { id: nextId(), role: "notice", text: msg.message, error: true },
        ]);
      }
      return next;
    }
    case "chat.delta":
      return updateTranscript(state, msg.session_id, (msgs) => {
        const last = msgs[msgs.length - 1];
        if (last && last.role === "assistant" && last.streaming) {
          return [...msgs.slice(0, -1), { ...last, text: last.text + msg.text }];
        }
        return [...msgs, { id: nextId(), role: "assistant", text: msg.text, streaming: true }];
      });
    case "chat.done": {
      let next = updateTranscript(endTurn(state, msg.session_id), msg.session_id, (msgs) => {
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
      next = {
        ...next,
        todayCost: msg.today_cost_usd ?? next.todayCost,
        lastTokensPerS: msg.tokens_per_s ?? next.lastTokensPerS,
        busy: { ...next.busy, [msg.session_id]: false },
        // A completed reply proves the brain works again.
        llmBanner: msg.stop_reason === "cancelled" ? next.llmBanner : null,
      };
      return next;
    }
    case "chat.error": {
      let next: AppState = state;
      if (BRAIN_ERRORS.has(msg.code)) next = { ...next, llmBanner: msg.message };
      const sid = msg.session_id;
      if (!sid) return { ...next, banner: next.banner ?? msg.message };
      if (msg.code !== "busy") next = endTurn(next, sid);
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
    case "conn": {
      const open = action.conn === "open";
      return {
        ...state,
        conn: action.conn,
        reactor: open ? state.reactor : "idle",
        // The Bridge silences speech and closes the mic when a connection drops.
        speaking: open ? state.speaking : false,
        level: open ? state.level : 0,
        // No Face connected: the Bridge stops listening; it re-announces on connect.
        alwaysOn: open ? state.alwaysOn : false,
        // A dropped connection denies every open approval on the Bridge side.
        approvals: open ? state.approvals : [],
        activity: open ? state.activity : {},
      };
    }
    case "health": {
      const v = action.voice;
      let voiceBanner = state.voiceBanner;
      if (v) {
        if (v.enabled && !v.models_present) voiceBanner = FETCH_VOICE_MODELS;
        else if (voiceBanner === FETCH_VOICE_MODELS || voiceBanner?.startsWith("Voice models")) {
          voiceBanner = null;
        }
      }
      return {
        ...state,
        model: state.model ?? action.llm.model,
        provider: state.provider ?? action.llm.provider,
        llmBanner: llmBannerFor(action.llm),
        voiceEnabled: v ? v.enabled : state.voiceEnabled,
        voiceBanner,
        hotkeys: v?.hotkeys ?? state.hotkeys,
      };
    }
    case "voiceMode":
      return { ...state, voiceMode: action.mode };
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
    case "approvalAnswered":
      return { ...state, approvals: state.approvals.filter((a) => a.id !== action.id) };
    case "history":
      // A stored chat (after a restart). Never replaces a transcript already on screen.
      if (state.transcripts[action.sessionId]?.length) return state;
      return updateTranscript(state, action.sessionId, () =>
        action.messages
          .filter((m) => m.text)
          .map((m) => ({ id: nextId(), role: m.role, text: m.text })),
      );
    case "renamed":
      return {
        ...state,
        sessions: state.sessions.map((s) =>
          s.id === action.session.id ? { ...s, title: action.session.title } : s,
        ),
      };
    case "memoryPaused":
      return { ...state, memoryPaused: action.paused };
    case "memoryChanged":
      return { ...state, memoryRev: state.memoryRev + 1 };
    case "server":
      return reduceServer(state, action.msg);
  }
}
