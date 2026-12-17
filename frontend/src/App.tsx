import { Chat } from "./components/Chat";
import { Reactor } from "./components/Reactor";
import { SessionList } from "./components/SessionList";
import { formatTps, formatUsd } from "./reducer";
import { useBridge } from "./useBridge";

const CONN_LABEL = {
  connecting: "Connecting…",
  open: "Connected",
  closed: "Disconnected, retrying…",
  unauthorized: "Rejected",
} as const;

export function App() {
  const { state, send, stop, newSession, deleteSession, select, hasToken } = useBridge();
  const active = state.activeId;
  const messages = active ? (state.transcripts[active] ?? []) : [];
  const busy = active ? Boolean(state.busy[active]) : false;
  const online = state.conn === "open";

  return (
    <div className="app">
      <header className="header">
        <div className="brand">J.A.R.V.I.S.</div>
        <div className={`conn conn--${state.conn}`}>
          <span className="conn__dot" />
          {CONN_LABEL[state.conn]}
        </div>
        <div className="header__right">
          <span className="pill" title={`Model (${state.provider ?? "…"})`}>
            {state.model ?? "—"}
          </span>
          {state.paid ? (
            <span className="pill" title="Today's estimated spend / daily cap">
              Today {formatUsd(state.todayCost)}
              {state.dailyCap !== null && ` / ${formatUsd(state.dailyCap)}`}
            </span>
          ) : (
            <span className="pill" title="Generation speed of the last reply (local model, no cost)">
              {formatTps(state.lastTokensPerS)}
            </span>
          )}
        </div>
      </header>

      {!hasToken && (
        <div className="banner banner--error">
          No session token. Start JARVIS with scripts\start-dev.ps1 so the token is handed to the UI.
        </div>
      )}
      {state.llmBanner && <div className="banner banner--error">{state.llmBanner}</div>}
      {state.banner && <div className="banner banner--error">{state.banner}</div>}

      <main className="main">
        <SessionList
          sessions={state.sessions}
          activeId={active}
          busy={state.busy}
          onSelect={select}
          onNew={() => void newSession()}
          onDelete={(id) => void deleteSession(id)}
        />
        <div className="stage">
          <Reactor state={state.reactor} offline={!online} />
        </div>
        <Chat
          messages={messages}
          busy={busy}
          canSend={online && active !== null}
          onSend={send}
          onStop={stop}
        />
      </main>
    </div>
  );
}
