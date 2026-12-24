import { useCallback, useEffect, useMemo, useReducer, useRef } from "react";
import { bridge } from "./config";
import { onTrayMute, reportConnected, reportState } from "./desktop";
import type { CapabilitiesApi } from "./components/CapabilitiesPanel";
import type {
  Capabilities,
  ClientMessage,
  Health,
  MemoryItem,
  MemoryKind,
  SessionSummary,
  StoredMessage,
  VoiceMode,
} from "./protocol";
import { parseServerMessage } from "./protocol";
import { initialState, reactorView, reducer } from "./reducer";

// Read at call time: the desktop app sets the token at boot (config.ts).
const authHeaders = (): Record<string, string> => ({ Authorization: `Bearer ${bridge.token}` });
const HEALTH_POLL_MS = 15_000;
const MODE_KEY = "jarvis.voiceMode";

function loadMode(): VoiceMode {
  try {
    return localStorage.getItem(MODE_KEY) === "text" ? "text" : "voice";
  } catch {
    return "voice";
  }
}

/** A failed REST call; `detail` is the Bridge's reason when it gave one. */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly detail: string | null,
  ) {
    super(message);
  }
}

async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${bridge.http}${path}`, {
    ...init,
    headers: { ...authHeaders(), "Content-Type": "application/json", ...(init.headers ?? {}) },
  });
  if (!res.ok) {
    let detail: string | null = null;
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === "string") detail = body.detail;
    } catch {
      // no JSON body
    }
    throw new ApiError(`${init.method ?? "GET"} ${path}: ${res.status}`, res.status, detail);
  }
  return (res.status === 204 ? undefined : await res.json()) as T;
}

export interface MemoryApi {
  list: (q: string, kind: MemoryKind | "") => Promise<MemoryItem[]>;
  add: (text: string, kind: MemoryKind) => Promise<void>;
  edit: (id: number, change: { text?: string; pinned?: boolean }) => Promise<void>;
  remove: (id: number) => Promise<void>;
  exportAll: () => Promise<void>;
  setPaused: (paused: boolean) => Promise<void>;
}

function costOf(data: { today_cost_usd?: number }): { todayCost?: number } {
  return data.today_cost_usd === undefined ? {} : { todayCost: data.today_cost_usd };
}

export function useBridge() {
  const [state, dispatch] = useReducer(reducer, { ...initialState, voiceMode: loadMode() });
  const wsRef = useRef<WebSocket | null>(null);
  // Read inside the socket's onopen without re-creating the connection effect.
  const modeRef = useRef<VoiceMode>(state.voiceMode);
  modeRef.current = state.voiceMode;

  const refreshSessions = useCallback(async () => {
    const data = await api<{ sessions: SessionSummary[]; today_cost_usd?: number }>("/api/sessions");
    if (data.sessions.length === 0) {
      const s = await api<SessionSummary>("/api/sessions", { method: "POST", body: "{}" });
      dispatch({ kind: "sessions", sessions: [s], ...costOf(data) });
    } else {
      dispatch({ kind: "sessions", sessions: data.sessions, ...costOf(data) });
    }
  }, []);

  const refreshHealth = useCallback(async () => {
    try {
      const r = await fetch(`${bridge.http}/health`);
      const h = (await r.json()) as Health;
      dispatch(h.voice ? { kind: "health", llm: h.llm, voice: h.voice } : { kind: "health", llm: h.llm });
    } catch {
      // Bridge unreachable: the WebSocket state already shows it.
    }
  }, []);

  // Poll the brain's health so the banner follows Ollama starting/stopping.
  useEffect(() => {
    const id = setInterval(() => void refreshHealth(), HEALTH_POLL_MS);
    return () => clearInterval(id);
  }, [refreshHealth]);

  // WebSocket with exponential backoff reconnect.
  useEffect(() => {
    let stopped = false;
    let attempt = 0;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const connect = () => {
      if (stopped) return;
      dispatch({ kind: "conn", conn: "connecting" });
      // The token goes in the first message, never the URL (logs and proxies keep URLs).
      const ws = new WebSocket(`${bridge.ws}/ws`);
      wsRef.current = ws;

      ws.onopen = () => {
        ws.send(JSON.stringify({ type: "auth", token: bridge.token }));
        attempt = 0;
        dispatch({ kind: "conn", conn: "open" });
        // The Bridge speaks replies only in voice mode; tell it ours on every connect.
        ws.send(JSON.stringify({ type: "voice.mode", mode: modeRef.current }));
        void refreshHealth();
        refreshSessions().catch(() =>
          dispatch({ kind: "banner", text: "Could not load sessions from the Bridge." }),
        );
      };
      ws.onmessage = (ev: MessageEvent<string>) => {
        const msg = parseServerMessage(ev.data);
        if (msg?.type === "hello") reportConnected(true); // authorised and greeted
        if (msg) dispatch({ kind: "server", msg });
      };
      ws.onclose = (ev) => {
        if (wsRef.current === ws) wsRef.current = null;
        reportConnected(false);
        if (stopped) return;
        if (ev.code === 4401 || ev.code === 4403) {
          dispatch({ kind: "conn", conn: "unauthorized" });
          dispatch({
            kind: "banner",
            text:
              ev.code === 4401
                ? "The Bridge rejected this page's token. Restart with scripts\\start-dev.ps1."
                : "The Bridge rejected this page's origin.",
          });
          return;
        }
        dispatch({ kind: "conn", conn: "closed" });
        const delay = Math.min(10_000, 500 * 2 ** attempt) + Math.random() * 250;
        attempt += 1;
        timer = setTimeout(connect, delay);
      };
    };

    connect();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
      wsRef.current?.close();
    };
  }, [refreshSessions, refreshHealth]);

  const sendRaw = useCallback((msg: ClientMessage) => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return false;
    ws.send(JSON.stringify(msg));
    return true;
  }, []);

  const send = useCallback(
    (text: string) => {
      const sid = state.activeId;
      if (!sid || !text.trim()) return;
      if (sendRaw({ type: "chat.send", session_id: sid, text })) {
        dispatch({ kind: "sent", sessionId: sid, text });
      }
    },
    [state.activeId, sendRaw],
  );

  const stop = useCallback(() => {
    if (state.activeId) sendRaw({ type: "chat.cancel", session_id: state.activeId });
  }, [state.activeId, sendRaw]);

  const newSession = useCallback(async () => {
    const s = await api<SessionSummary>("/api/sessions", { method: "POST", body: "{}" });
    dispatch({ kind: "created", session: s });
  }, []);

  const deleteSession = useCallback(async (id: string) => {
    await api<void>(`/api/sessions/${id}`, { method: "DELETE" });
    dispatch({ kind: "deleted", id });
  }, []);

  const renameSession = useCallback(async (id: string, title: string) => {
    const s = await api<SessionSummary>(`/api/sessions/${id}`, {
      method: "PATCH",
      body: JSON.stringify({ title }),
    });
    dispatch({ kind: "renamed", session: s });
  }, []);

  const select = useCallback((id: string) => dispatch({ kind: "select", id }), []);

  // A chat from before a restart: fetch its stored messages the first time it's shown.
  const activeSummary = state.sessions.find((s) => s.id === state.activeId);
  const needsHistory =
    activeSummary !== undefined &&
    activeSummary.message_count > 0 &&
    !(state.transcripts[activeSummary.id]?.length) &&
    !state.busy[activeSummary.id];
  const historyId = needsHistory ? activeSummary.id : null;
  useEffect(() => {
    if (!historyId) return;
    api<{ messages: StoredMessage[] }>(`/api/sessions/${historyId}/messages`)
      .then((d) => dispatch({ kind: "history", sessionId: historyId, messages: d.messages }))
      .catch(() => undefined); // the chat just shows empty
  }, [historyId]);

  // ---- memory (Phase 4) ------------------------------------------------------------------
  const memory: MemoryApi = useMemo(
    () => ({
      list: async (q, kind) => {
        const params = new URLSearchParams();
        if (q.trim()) params.set("q", q.trim());
        if (kind) params.set("kind", kind);
        const qs = params.toString();
        const d = await api<{ memories: MemoryItem[]; paused: boolean }>(
          `/memories${qs ? `?${qs}` : ""}`,
        );
        dispatch({ kind: "memoryPaused", paused: d.paused });
        return d.memories;
      },
      add: async (text, kind) => {
        await api("/memories", { method: "POST", body: JSON.stringify({ text, kind }) });
        dispatch({ kind: "memoryChanged" });
      },
      edit: async (id, change) => {
        await api(`/memories/${id}`, { method: "PATCH", body: JSON.stringify(change) });
        dispatch({ kind: "memoryChanged" });
      },
      remove: async (id) => {
        await api<void>(`/memories/${id}`, { method: "DELETE" }); // memory.deleted follows on the WS
      },
      exportAll: async () => {
        const res = await fetch(`${bridge.http}/memories/export`, { headers: authHeaders() });
        if (!res.ok) throw new ApiError("export failed", res.status, null);
        const url = URL.createObjectURL(await res.blob());
        const a = document.createElement("a");
        a.href = url;
        a.download = "jarvis-memories.json";
        a.click();
        URL.revokeObjectURL(url);
      },
      setPaused: async (paused) => {
        await api("/memories/pause", { method: "POST", body: JSON.stringify({ paused }) });
        dispatch({ kind: "memoryPaused", paused });
      },
    }),
    [],
  );

  // ---- capabilities (Phase 5a) ---------------------------------------------------------
  const capabilities: CapabilitiesApi = useMemo(
    () => ({
      load: () => api<Capabilities>("/capabilities"),
      setServer: async (name, enabled) => {
        await api(`/capabilities/servers/${encodeURIComponent(name)}`, {
          method: "POST",
          body: JSON.stringify({ enabled }),
        });
      },
    }),
    [],
  );

  // ---- voice ----------------------------------------------------------------------------
  const pttStart = useCallback(() => {
    if (state.activeId) sendRaw({ type: "voice.ptt_start", session_id: state.activeId });
  }, [state.activeId, sendRaw]);

  const pttStop = useCallback(() => {
    if (state.activeId) sendRaw({ type: "voice.ptt_stop", session_id: state.activeId });
  }, [state.activeId, sendRaw]);

  const stopSpeaking = useCallback(() => {
    sendRaw({ type: "voice.stop_speaking" });
  }, [sendRaw]);

  // Hands-free and hotkey turns go to the session this Face shows: tell the Bridge
  // on every connect and whenever the selection changes.
  useEffect(() => {
    if (state.conn === "open" && state.activeId) {
      sendRaw({ type: "session.focus", session_id: state.activeId });
    }
  }, [state.conn, state.activeId, sendRaw]);

  const setListening = useCallback(
    (alwaysOn: boolean) => {
      sendRaw({ type: "voice.set_listening", always_on: alwaysOn });
      void refreshHealth(); // pick up the wake model's loaded state
    },
    [sendRaw, refreshHealth],
  );

  // Desktop app: the orb follows the reactor; the tray's "Mute mic" flips hands-free.
  const view = reactorView(state);
  useEffect(() => reportState(view), [view]);
  const alwaysOnRef = useRef(state.alwaysOn);
  alwaysOnRef.current = state.alwaysOn;
  useEffect(() => {
    const off = onTrayMute(() => setListening(!alwaysOnRef.current));
    return () => void off?.then((f) => f());
  }, [setListening]);

  const answerApproval = useCallback(
    (id: string, approve: boolean) => {
      sendRaw({ type: "approval_response", id, approve });
      dispatch({ kind: "approvalAnswered", id });
    },
    [sendRaw],
  );

  const setMode = useCallback(
    (mode: VoiceMode) => {
      try {
        localStorage.setItem(MODE_KEY, mode);
      } catch {
        // storage blocked: the choice lasts for this page only
      }
      dispatch({ kind: "voiceMode", mode });
      sendRaw({ type: "voice.mode", mode });
    },
    [sendRaw],
  );

  return {
    state,
    send,
    stop,
    newSession,
    deleteSession,
    renameSession,
    select,
    memory,
    capabilities,
    pttStart,
    pttStop,
    stopSpeaking,
    setMode,
    setListening,
    answerApproval,
    hasToken: bridge.token.length > 0,
  };
}
