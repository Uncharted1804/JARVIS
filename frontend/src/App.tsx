import { useState } from "react";
import { ApprovalCard } from "./components/ApprovalCard";
import { Chat } from "./components/Chat";
import { CapabilitiesPanel } from "./components/CapabilitiesPanel";
import { MemoryPanel } from "./components/MemoryPanel";
import { Reactor } from "./components/Reactor";
import { SessionList } from "./components/SessionList";
import { VoiceControls } from "./components/VoiceControls";
import { formatTps, formatUsd, reactorView } from "./reducer";
import { useBridge } from "./useBridge";

const CONN_LABEL = {
  connecting: "Connecting…",
  open: "Connected",
  closed: "Disconnected, retrying…",
  unauthorized: "Rejected",
} as const;

export function App() {
  const {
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
    hasToken,
  } = useBridge();
  const [memoryOpen, setMemoryOpen] = useState(false);
  const [capsOpen, setCapsOpen] = useState(false);
  const active = state.activeId;
  const messages = active ? (state.transcripts[active] ?? []) : [];
  const busy = active ? Boolean(state.busy[active]) : false;
  const online = state.conn === "open";
  const cards = state.approvals
    .filter((a) => a.sessionId === active)
    .map((a) => <ApprovalCard key={a.id} approval={a} onAnswer={answerApproval} />);
  // Approvals for another session still need an answer: show them too, labelled.
  const elsewhere = state.approvals.filter((a) => a.sessionId !== active);

  return (
    <div className="app">
      <header className="header">
        <div className="brand">J.A.R.V.I.S.</div>
        <div className={`conn conn--${state.conn}`}>
          <span className="conn__dot" />
          {CONN_LABEL[state.conn]}
        </div>
        {state.alwaysOn && (
          <button
            type="button"
            className="listening-badge"
            title="The microphone is on, listening for the wake word. Click to turn it off."
            onClick={() => setListening(false)}
          >
            <span className="listening-badge__dot" aria-hidden="true" />
            Mic on · Listening for “Hey JARVIS”
          </button>
        )}
        {state.memoryEnabled && state.memoryPaused && (
          <button
            type="button"
            className="memory-paused"
            title="Memory is paused: nothing new is saved. Click to manage."
            onClick={() => setMemoryOpen(true)}
          >
            Memory paused
          </button>
        )}
        <div className="header__right">
          <button
            type="button"
            className="pill pill--button"
            aria-pressed={capsOpen}
            title="What JARVIS can and can't use"
            onClick={() => {
              setCapsOpen((o) => !o);
              setMemoryOpen(false);
            }}
          >
            Capabilities
          </button>
          {state.memoryEnabled && (
            <button
              type="button"
              className="pill pill--button"
              aria-pressed={memoryOpen}
              title="What JARVIS remembers about you"
              onClick={() => {
                setMemoryOpen((o) => !o);
                setCapsOpen(false);
              }}
            >
              Memory
            </button>
          )}
          <div className="mode" role="group" aria-label="Reply mode">
            {(["voice", "text"] as const).map((m) => (
              <button
                key={m}
                type="button"
                className={`mode__btn${state.voiceMode === m ? " mode__btn--on" : ""}`}
                aria-pressed={state.voiceMode === m}
                title={m === "voice" ? "Replies are spoken aloud" : "Replies are text only"}
                onClick={() => setMode(m)}
              >
                {m === "voice" ? "Voice" : "Text"}
              </button>
            ))}
          </div>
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
      {state.voiceBanner && <div className="banner banner--error">{state.voiceBanner}</div>}
      {state.banner && <div className="banner banner--error">{state.banner}</div>}

      <main className="main">
        <SessionList
          sessions={state.sessions}
          activeId={active}
          busy={state.busy}
          onSelect={select}
          onNew={() => void newSession()}
          onDelete={(id) => void deleteSession(id)}
          onRename={(id, title) => void renameSession(id, title).catch(() => undefined)}
          memoryEnabled={state.memoryEnabled}
        />
        <div className="stage">
          <Reactor
            state={reactorView(state)}
            offline={!online}
            level={state.level}
            wakeCount={state.wakeCount}
          />
          <VoiceControls
            reactor={state.reactor}
            speaking={state.speaking}
            enabled={online && active !== null && state.voiceEnabled}
            onStart={pttStart}
            onStop={pttStop}
            onStopSpeaking={stopSpeaking}
            alwaysOn={state.alwaysOn}
            onToggleListening={setListening}
            hotkeys={state.hotkeys}
          />
        </div>
        <Chat
          messages={messages}
          activity={active ? (state.activity[active] ?? null) : null}
          approvals={
            <>
              {cards}
              {elsewhere.map((a) => (
                <div key={a.id}>
                  <div className="approval__elsewhere">From another chat:</div>
                  <ApprovalCard approval={a} onAnswer={answerApproval} />
                </div>
              ))}
            </>
          }
          busy={busy}
          canSend={online && active !== null}
          onSend={send}
          onStop={stop}
          onUndoMemory={(id) => void memory.remove(id).catch(() => undefined)}
        />
        {capsOpen && <CapabilitiesPanel api={capabilities} onClose={() => setCapsOpen(false)} />}
        {memoryOpen && state.memoryEnabled && (
          <MemoryPanel
            api={memory}
            paused={state.memoryPaused}
            rev={state.memoryRev}
            onClose={() => setMemoryOpen(false)}
          />
        )}
      </main>
    </div>
  );
}
