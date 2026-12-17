import { useEffect, useRef, useState } from "react";
import type { ChatMessage } from "../reducer";

interface Props {
  messages: ChatMessage[];
  busy: boolean;
  canSend: boolean;
  onSend: (text: string) => void;
  onStop: () => void;
}

export function Chat({ messages, busy, canSend, onSend, onStop }: Props) {
  const [text, setText] = useState("");
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ block: "end" });
  }, [messages]);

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
        {messages.map((m) => (
          <article key={m.id} className={`msg msg--${m.role}${m.error ? " msg--error" : ""}`}>
            {/* Plain text only: React escapes it, so no HTML from the model is ever injected. */}
            <div className="msg__text">
              {m.text}
              {m.streaming && <span className="msg__caret" aria-hidden="true" />}
            </div>
            {m.meta && <div className="msg__meta">{m.meta}</div>}
          </article>
        ))}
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
