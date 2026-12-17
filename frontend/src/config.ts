// DEV-ONLY token handoff: scripts/start-dev.ps1 reads the Bridge's per-launch token file
// and starts Vite with VITE_JARVIS_TOKEN in that process's environment only. It is never
// written to disk by the frontend. Production packaging (Tauri, see docs/SUGGESTIONS.md S5)
// will replace this with a sidecar handoff.
export const TOKEN: string = import.meta.env.VITE_JARVIS_TOKEN ?? "";
export const BRIDGE_HTTP: string = import.meta.env.VITE_JARVIS_BRIDGE ?? "http://127.0.0.1:8765";
export const BRIDGE_WS: string = BRIDGE_HTTP.replace(/^http/, "ws");
