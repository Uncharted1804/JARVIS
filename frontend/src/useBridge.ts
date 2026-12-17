import { useCallback, useEffect, useReducer, useRef } from "react";
import { BRIDGE_HTTP, BRIDGE_WS, TOKEN } from "./config";
import type { ClientMessage, SessionSummary } from "./protocol";
import { parseServerMessage } from "./protocol";
import { initialState, reducer } from "./reducer";

const authHeaders = { Authorization: `Bearer ${TOKEN}` };

async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const res = await fetch(`${BRIDGE_HTTP}${path}`, {
    ...init,
    headers: { ...authHeaders, "Content-Type": "application/json", ...(init.headers ?? {}) },
  });
  if (!res.ok) throw new Error(`${init.method ?? "GET"} ${path}: ${res.status}`);
  return (res.status === 204 ? undefined : await res.json()) as T;
}

export function useBridge() {
  const [state, dispatch] = useReducer(reducer, initialState);
  const wsRef = useRef<WebSocket | null>(null);

  const refreshSessions = useCallback(async () => {
    const data = await api<{ sessions: SessionSummary[]; today_cost_usd: number }>("/api/sessions");
    if (data.sessions.length === 0) {
      const s = await api<SessionSummary>("/api/sessions", { method: "POST", body: "{}" });
      dispatch({ kind: "sessions", sessions: [s], todayCost: data.today_cost_usd });
    } else {
      dispatch({ kind: "sessions", sessions: data.sessions, todayCost: data.today_cost_usd });
    }
  }, []);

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
        fetch(`${BRIDGE_HTTP}/health`)
          .then((r) => r.json())
          .then((h: { credential_present: boolean; model: string }) =>
            dispatch({ kind: "health", credential: h.credential_present, model: h.model }),
          )
          .catch(() => undefined);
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
  }, [refreshSessions]);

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

  return { state, send, stop, newSession, deleteSession, select, hasToken: TOKEN.length > 0 };
}
