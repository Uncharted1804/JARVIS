import { type ReactNode, useEffect, useRef, useState } from "react";
import type { ToolSource } from "../protocol";
import { cleanForDisplay } from "../display";
import type { ChatMessage } from "../reducer";

interface Props {
  messages: ChatMessage[];
  activity?: string | null; // "Searching the web: …" while a tool runs
  approvals?: ReactNode; // approval cards for this session
  busy: boolean;
  canSend: boolean;
  onSend: (text: string) => void;
  onStop: () => void;
  onUndoMemory?: (id: number) => void; // the "Remembered: …" chip's Undo (no approval)
}

/** Only plain http(s) links are rendered; anything else (javascript:, data:) is text. */
export function safeHref(url: string): string | null {
  try {
    const u = new URL(url);
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : null;
  } catch {
    return null;
  }
}

function hostOf(url: string): string {
  try {
    return new URL(url).hostname.replace(/^www\./, "");
  } catch {
    return url;
  }
}

function Sources({ sources }: { sources: ToolSource[] }) {
  return (
    <ol className="sources" aria-label="Sources">
      {sources.map((s, i) => {
        const href = safeHref(s.url);
        return (
          <li key={`${s.url}-${i}`}>
            {href ? (
              <a href={href} target="_blank" rel="noopener noreferrer" title={s.url}>
                {s.title || hostOf(s.url)}
              </a>
            ) : (
              <span>{s.title}</span>
            )}
            <span className="sources__host">{hostOf(s.url)}</span>
          </li>
        );
      })}
    </ol>
  );
}

export function Chat({
  messages,
  activity,
  approvals,
  busy,
  canSend,
  onSend,
  onStop,
  onUndoMemory,
}: Props) {
  const [text, setText] = useState("");
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" });
  }, [messages, activity, approvals]);

  const submit = () => {
    if (!text.trim() || busy || !canSend) return;
    onSend(text);
    setText("");
  };

  return (
    <section className="chat">
      <div className="chat__log" aria-live="polite">
        {messages.length === 0 && (
          <p className="chat__empty">Good evening. How may I help?</p>
        )}
        {messages.map((m) =>
          m.role === "memory" ? (
            <div
              key={m.id}
              className={`memchip${m.undone || m.notSaved ? " memchip--undone" : ""}`}
              role="status"
            >
              <span className="memchip__label">
                {m.notSaved ? "Not saved:" : m.undone ? "Forgotten:" : "Remembered:"}
              </span>
              <span className="memchip__text">{m.text}</span>
              {!m.undone && m.memoryId !== undefined && onUndoMemory && (
                <button
                  type="button"
                  className="memchip__undo"
                  onClick={() => onUndoMemory(m.memoryId!)}
                >
                  Undo
                </button>
              )}
            </div>
          ) : (
            <article key={m.id} className={`msg msg--${m.role}${m.error ? " msg--error" : ""}`}>
              {/* Plain text only: React escapes it, so no HTML from the model is ever injected. */}
              {(m.text || m.streaming) && (
                <div className="msg__text">
                  {m.role === "assistant" ? cleanForDisplay(m.text) : m.text}
                  {m.streaming && <span className="msg__caret" aria-hidden="true" />}
                </div>
              )}
              {m.sources && m.sources.length > 0 && <Sources sources={m.sources} />}
              {m.meta && <div className="msg__meta">{m.meta}</div>}
            </article>
          ),
        )}
        {approvals}
        {activity && (
          <div className="activity" role="status">
            <span className="activity__dot" aria-hidden="true" />
            {activity}
          </div>
        )}
        <div ref={endRef} />
      </div>
      <form
        className="chat__input"
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
      >
        <textarea
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey) {
              e.preventDefault();
              submit();
            }
          }}
          placeholder={canSend ? "Message JARVIS (Enter to send, Shift+Enter for a new line)" : "Disconnected"}
          rows={2}
          aria-label="Message"
        />
        <div className="chat__buttons">
          <button type="submit" disabled={busy || !canSend || !text.trim()}>
            Send
          </button>
          <button type="button" className="btn--stop" onClick={onStop} disabled={!busy}>
            Stop
          </button>
        </div>
      </form>
    </section>
  );
}
