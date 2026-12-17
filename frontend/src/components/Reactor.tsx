import type { ReactorState } from "../protocol";

const LABEL: Record<ReactorState, string> = {
  idle: "Standing by",
  thinking: "Thinking",
  speaking: "Responding",
  error: "Error",
};

export function Reactor({ state, offline }: { state: ReactorState; offline: boolean }) {
  const cls = offline ? "offline" : state;
  return (
    <div className={`reactor reactor--${cls}`} role="status" aria-live="polite">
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
