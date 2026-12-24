import { afterEach, describe, expect, it } from "vitest";
import { bridge, setBridge } from "./config";
import { inDesktopApp, reportConnected, reportState } from "./desktop";

describe("desktop bridge config", () => {
  afterEach(() => setBridge("http://127.0.0.1:8765", ""));

  it("is not the desktop app in a test or browser", () => {
    expect(inDesktopApp()).toBe(false);
    // and the reports are no-ops there
    expect(() => reportConnected(true)).not.toThrow();
    expect(() => reportState("idle")).not.toThrow();
  });

  it("takes the app's url and token, the WebSocket address follows", () => {
    setBridge("http://127.0.0.1:8765", "launch-token");
    expect(bridge).toEqual({
      http: "http://127.0.0.1:8765",
      ws: "ws://127.0.0.1:8765",
      token: "launch-token",
    });
  });
});
