import { useCallback, useEffect, useRef, useState } from "react";
import type { HotkeyHealth, ReactorState } from "../protocol";

interface Props {
  reactor: ReactorState;
  speaking: boolean;
  enabled: boolean; // connected, voice enabled, a session selected
  onStart: () => void;
  onStop: () => void;
  onStopSpeaking: () => void;
  alwaysOn: boolean;
  onToggleListening: (on: boolean) => void;
  hotkeys: HotkeyHealth | null;
}

/** "ctrl+alt+j" -> "Ctrl+Alt+J" */
export function formatCombo(combo: string): string {
  return combo
    .split("+")
    .map((p) => (p.length === 1 ? p.toUpperCase() : p[0]!.toUpperCase() + p.slice(1)))
    .join("+");
}

/** True when keystrokes belong to a text field (Space must type a space there). */
export function isTypingTarget(el: EventTarget | null): boolean {
  if (!(el instanceof HTMLElement)) return false;
  const tag = el.tagName;
  return tag === "TEXTAREA" || tag === "INPUT" || tag === "SELECT" || el.isContentEditable;
}

/**
 * Push-to-talk: press and hold the mic button, or hold Space while focus is outside the
 * text box. Releasing, leaving the button, or switching away from the window ends capture.
 * Esc stops JARVIS speaking. System-wide hotkeys (outside the page) come from the Bridge.
 */
export function VoiceControls({
  reactor,
  speaking,
  enabled,
  onStart,
  onStop,
  onStopSpeaking,
  alwaysOn,
  onToggleListening,
  hotkeys,
}: Props) {
  const holding = useRef(false);
  const [pressed, setPressed] = useState(false);
  const listening = reactor === "listening";

  const begin = useCallback(() => {
    if (holding.current || !enabled) return;
    holding.current = true;
    setPressed(true);
    onStart();
  }, [enabled, onStart]);

  const end = useCallback(() => {
    if (!holding.current) return;
    holding.current = false;
    setPressed(false);
    onStop();
  }, [onStop]);

  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        if (speaking) {
          e.preventDefault();
          onStopSpeaking();
        }
        return;
      }
      if (e.code !== "Space" || isTypingTarget(e.target)) return;
      e.preventDefault(); // no page scroll, no "click" on a focused button
      if (!e.repeat) begin();
    };
    const up = (e: KeyboardEvent) => {
      if (e.code === "Space" && holding.current) {
        e.preventDefault();
        end();
      }
    };
    const blur = () => end(); // never leave the mic open behind another window
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    window.addEventListener("blur", blur);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      window.removeEventListener("blur", blur);
    };
  }, [begin, end, speaking, onStopSpeaking]);

  // Recording timer, shown while the Bridge reports "listening".
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    if (!listening) {
      setElapsed(0);
      return;
    }
    const started = performance.now();
    const id = setInterval(() => setElapsed((performance.now() - started) / 1000), 100);
    return () => clearInterval(id);
  }, [listening]);

  const label = listening
    ? `Listening… ${elapsed.toFixed(1)} s`
    : reactor === "transcribing"
      ? "Transcribing…"
      : "Hold to talk";

  return (
    <div className="voice">
      <button
        type="button"
        className={`mic${pressed || listening ? " mic--live" : ""}`}
        disabled={!enabled}
        aria-label="Hold to talk"
        aria-pressed={pressed}
        onPointerDown={(e) => {
          if (e.button !== 0) return;
          e.preventDefault();
          begin();
        }}
        onPointerUp={end}
        onPointerLeave={end}
        onPointerCancel={end}
        onContextMenu={(e) => e.preventDefault()}
      >
        <svg viewBox="0 0 24 24" aria-hidden="true" className="mic__icon">
          <path d="M12 14a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3Zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V21h2v-3.08A7 7 0 0 0 19 11h-2Z" />
        </svg>
      </button>
      <div className="voice__label" aria-live="polite">
        {label}
        {!listening && reactor !== "transcribing" && <span className="voice__hint"> · or hold Space</span>}
      </div>
      {speaking && (
        <button type="button" className="voice__stop" onClick={onStopSpeaking}>
          Stop speaking <kbd>Esc</kbd>
        </button>
      )}
      <label className={`listen-toggle${alwaysOn ? " listen-toggle--on" : ""}`}>
        <input
          type="checkbox"
          role="switch"
          checked={alwaysOn}
          disabled={!enabled}
          onChange={(e) => onToggleListening(e.target.checked)}
        />
        <span>Always listening for “Hey JARVIS”</span>
      </label>
      {hotkeys?.running && (
        <div className="voice__help">
          Anywhere: hold <kbd>{formatCombo(hotkeys.push_to_talk)}</kbd> to talk ·{" "}
          <kbd>{formatCombo(hotkeys.stop)}</kbd> stop · <kbd>{formatCombo(hotkeys.toggle_listening)}</kbd>{" "}
          listening on/off
        </div>
      )}
    </div>
  );
}
