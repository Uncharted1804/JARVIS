import { useCallback, useEffect, useReducer, useRef } from "react";
import { BRIDGE_HTTP, BRIDGE_WS, TOKEN } from "./config";
import type { ClientMessage, Health, SessionSummary, VoiceMode } from "./protocol";
import { parseServerMessage } from "./protocol";
import { initialState, reducer } from "./reducer";

const authHeaders = { Authorization: `Bearer ${TOKEN}` };
const HEALTH_POLL_MS = 15_000;
const MODE_KEY = "jarvis.voiceMode";

function loadMode(): VoiceMode {
  try {
    return localStorage.getItem(MODE_KEY) === "text" ? "text" : "voice";
  } catch {
    return "voice";
  }
}

async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${BRIDGE_HTTP}${path}`, {
    ...init,
    headers: { ...authHeaders, "Content-Type": "application/json", ...(init.headers ?? {}) },
  });
  if (!res.ok) throw new Error(`${init.method ?? "GET"} ${path}: ${res.status}`);
  return (res.status === 204 ? undefined : await res.json()) as T;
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
      const r = await fetch(`${BRIDGE_HTTP}/health`);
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
      const ws = new WebSocket(`${BRIDGE_WS}/ws?token=${encodeURIComponent(TOKEN)}`);
      wsRef.current = ws;

      ws.onopen = () => {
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
        if (msg) dispatch({ kind: "server", msg });
      };
      ws.onclose = (ev) => {
        if (wsRef.current === ws) wsRef.current = null;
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

  const select = useCallback((id: string) => dispatch({ kind: "select", id }), []);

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
    select,
    pttStart,
    pttStop,
    stopSpeaking,
    setMode,
    setListening,
    answerApproval,
    hasToken: TOKEN.length > 0,
  };
}
