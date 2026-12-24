// The desktop app's side of the Face (Tauri 2, ADR-0012). Every call is a no-op in a
// browser, so the dev path (scripts/start-dev.ps1) is unchanged.
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";
import type { ReactorState } from "./protocol";

export function inDesktopApp(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

/** What the app's Bridge supervisor reports (desktop/src-tauri/src/bridge.rs). */
export interface BridgeStatus {
  state: "starting" | "waiting_ollama" | "ready" | "port_busy" | "failed";
  message: string;
  generation: number; // changes on every Bridge (re)start: the token changes too
}

export function bridgeStatus(): Promise<BridgeStatus> {
  return invoke<BridgeStatus>("bridge_status");
}

export function bridgeConfig(): Promise<{ url: string; token: string }> {
  return invoke<{ url: string; token: string }>("bridge_config");
}

export function restartBridge(): Promise<void> {
  return invoke("restart_bridge");
}

export function showMain(): Promise<void> {
  return invoke("show_main");
}

/** The Face's WebSocket opened or closed (the self-test waits on this). */
export function reportConnected(connected: boolean): void {
  if (inDesktopApp()) void invoke("face_connected", { connected }).catch(() => undefined);
}

/** The reactor's state, for the orb shown while the main window is hidden. */
export function reportState(state: ReactorState): void {
  if (inDesktopApp()) void invoke("face_state", { state }).catch(() => undefined);
}

/** Tray "Mute mic": the Face turns hands-free listening off or on. */
export function onTrayMute(handler: () => void): Promise<UnlistenFn> | null {
  return inDesktopApp() ? listen("tray-mute", handler) : null;
}

export function onOrbState(handler: (state: ReactorState) => void): Promise<UnlistenFn> {
  return listen<ReactorState>("orb-state", (e) => handler(e.payload));
}
