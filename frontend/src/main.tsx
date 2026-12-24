import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { App } from "./App";
import { Boot } from "./Boot";
import { inDesktopApp } from "./desktop";
import { Orb } from "./Orb";
import "./styles.css";

// Browser (scripts/start-dev.ps1): the Face. Desktop app: the boot screen, then the Face,
// or the orb in its own small window (the app sets window.__JARVIS_VIEW__ = "orb").
const orb = (window as { __JARVIS_VIEW__?: string }).__JARVIS_VIEW__ === "orb";
const root = !inDesktopApp() ? <App /> : orb ? <Orb /> : <Boot />;

createRoot(document.getElementById("root")!).render(<StrictMode>{root}</StrictMode>);
