// The desktop app's entry (ADR-0012): wait for the Bridge the app supervises, take its
// address and token through the `bridge_config` command, then show the Face. If the
// Bridge stops (or is restarting), the status screen comes back; a new Bridge has a new
// token, so the Face is mounted afresh for each one.
import { useEffect, useState } from "react";
import { invoke } from "@tauri-apps/api/core";
import { App } from "./App";
import { setBridge } from "./config";
import { type BridgeStatus, bridgeConfig, bridgeStatus, restartBridge } from "./desktop";

const POLL_MS = 500;

function isTyping(t: EventTarget | null): boolean {
  const el = t as HTMLElement | null;
  return !!el && (el.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName));
}

export function Boot() {
  const [status, setStatus] = useState<BridgeStatus>({
    state: "starting",
    message: "Starting JARVIS…",
    generation: 0,
  });
  const [loaded, setLoaded] = useState<number | null>(null); // the generation configured

  useEffect(() => {
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const poll = async () => {
      try {
        const s = await bridgeStatus();
        if (stopped) return;
        setStatus(s);
        if (s.state === "ready") {
          setLoaded((have) => {
            if (have !== s.generation) {
              void bridgeConfig().then((c) => {
                setBridge(c.url, c.token);
                if (!stopped) setLoaded(s.generation);
              });
            }
            return have;
          });
        }
      } catch {
        // the app is still setting up its state: try again
      }
      if (!stopped) timer = setTimeout(() => void poll(), POLL_MS);
    };
    void poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, []);

  // Esc (when it didn't just stop speech, and not while typing): full screen <-> window.
  useEffect(() => {
    const down = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented || isTyping(e.target)) return;
      void invoke("toggle_fullscreen").catch(() => undefined);
    };
    window.addEventListener("keydown", down);
    return () => window.removeEventListener("keydown", down);
  }, []);

  if (status.state === "ready" && loaded === status.generation) {
    return <App key={status.generation} />;
  }
  const failed = status.state === "failed" || status.state === "port_busy";
  return (
    <div className="boot" role="status" aria-live="polite">
      <div className={`boot__orb boot__orb--${status.state}`} aria-hidden="true" />
      <p className="boot__message">{status.message}</p>
      {failed && (
        <button type="button" className="boot__retry" onClick={() => void restartBridge()}>
          Restart Bridge
        </button>
      )}
    </div>
  );
}
