// The small always-on-top orb (ADR-0012): shown by the app only while the main window is
// hidden and JARVIS is listening, thinking or speaking. The state arrives as a Rust-side
// event; a click shows the main window. The window is not focusable.
import { useEffect, useState } from "react";
import { onOrbState, showMain } from "./desktop";
import type { ReactorState } from "./protocol";

export function Orb() {
  const [state, setState] = useState<ReactorState>("idle");
  useEffect(() => {
    document.body.classList.add("orb-page");
    const off = onOrbState(setState);
    return () => void off.then((f) => f());
  }, []);
  return (
    <button
      type="button"
      className={`orb orb--${state} reactor reactor--${state}`}
      aria-label={`JARVIS is ${state}. Show JARVIS.`}
      onClick={() => void showMain()}
      tabIndex={-1}
    >
      <span className="orb__core reactor__core" />
    </button>
  );
}
