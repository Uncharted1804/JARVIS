// Where the Bridge is, and the per-launch token.
// - Desktop app (Tauri, ADR-0012): the Rust side starts the Bridge, reads its token file
//   and hands both over through the `bridge_config` command (desktop.ts). The token is
//   never in the bundle or a URL.
// - Browser (scripts/start-dev.ps1): VITE_JARVIS_TOKEN in the Vite process's environment
//   only. It is never written to disk by the frontend.
export interface BridgeConfig {
  http: string;
  ws: string;
  token: string;
}

const http = import.meta.env.VITE_JARVIS_BRIDGE ?? "http://127.0.0.1:8765";

/** The current Bridge address and token (replaced by the desktop app's at boot). */
export const bridge: BridgeConfig = {
  http,
  ws: http.replace(/^http/, "ws"),
  token: import.meta.env.VITE_JARVIS_TOKEN ?? "",
};

export function setBridge(url: string, token: string): void {
  bridge.http = url;
  bridge.ws = url.replace(/^http/, "ws");
  bridge.token = token;
}
