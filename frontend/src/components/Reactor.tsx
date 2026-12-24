import { type CSSProperties, useEffect, useState } from "react";
import type { ReactorState } from "../protocol";

const LABEL: Record<ReactorState, string> = {
  idle: "Standing by",
  listening: "Listening",
  transcribing: "Transcribing",
  thinking: "Thinking",
  speaking: "Responding",
  executing: "Working",
  error: "Error",
};

interface Props {
  state: ReactorState;
  offline: boolean;
  level?: number; // 0..1 audio level while listening or speaking
  wakeCount?: number; // changes when "Hey JARVIS" is heard: a brief flash
}

const FLASH_MS = 600;
// Idle this long, the reactor settles: its animations stop until the state changes. Any
// continuous animation keeps WebView2 drawing 60 frames a second (measured ~14-20 % of
// a laptop core at full screen, ADR-0012); a settled HUD costs ~2 %.
export const SETTLE_MS = 20_000;

export function reactorClass(state: ReactorState, offline: boolean, flash: boolean, settled: boolean): string {
  return (
    (offline ? "offline" : state) +
    (flash ? " reactor--wake" : "") +
    (settled && !offline && state === "idle" && !flash ? " reactor--settled" : "")
  );
}

export function Reactor({ state, offline, level = 0, wakeCount = 0 }: Props) {
  const [flash, setFlash] = useState(false);
  useEffect(() => {
    if (wakeCount === 0) return;
    setFlash(true);
    const id = setTimeout(() => setFlash(false), FLASH_MS);
    return () => clearTimeout(id);
  }, [wakeCount]);
  const [settled, setSettled] = useState(false);
  useEffect(() => {
    setSettled(false);
    if (offline || state !== "idle") return;
    const id = setTimeout(() => setSettled(true), SETTLE_MS);
    return () => clearTimeout(id);
  }, [state, offline, wakeCount]);
  const cls = reactorClass(state, offline, flash, settled);
  // RMS of speech is small (~0.02–0.3); a square root makes quiet speech visible.
  const shown = Math.min(1, Math.sqrt(Math.max(0, level)) * 1.6);
  const style = { "--level": shown.toFixed(3) } as CSSProperties;
  return (
    <div className={`reactor reactor--${cls}`} role="status" aria-live="polite" style={style}>
      <svg viewBox="0 0 200 200" className="reactor__svg" aria-hidden="true">
        <defs>
          <radialGradient id="core" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stopColor="var(--core-hot)" />
            <stop offset="55%" stopColor="var(--core)" />
            <stop offset="100%" stopColor="transparent" />
          </radialGradient>
        </defs>
        <circle className="reactor__halo" cx="100" cy="100" r="92" />
        <g className="reactor__ring reactor__ring--outer">
          {Array.from({ length: 12 }, (_, i) => (
            <rect key={i} x="96" y="14" width="8" height="18" rx="2"
              transform={`rotate(${i * 30} 100 100)`} />
          ))}
        </g>
        <circle className="reactor__ring reactor__ring--mid" cx="100" cy="100" r="58"
          strokeDasharray="22 10" />
        <circle className="reactor__ring reactor__ring--inner" cx="100" cy="100" r="40"
          strokeDasharray="4 6" />
        <circle className="reactor__core" cx="100" cy="100" r="30" fill="url(#core)" />
      </svg>
      <div className="reactor__label">{offline ? "Offline" : LABEL[state]}</div>
    </div>
  );
}
