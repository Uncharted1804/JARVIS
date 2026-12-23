import { describe, expect, it } from "vitest";
import { confirmText, serverLine } from "./components/CapabilitiesPanel";
import type { McpServerInfo } from "./protocol";

const files = (over: Partial<McpServerInfo> = {}): McpServerInfo => ({
  name: "files",
  status: "running",
  enabled: true,
  transport: "stdio",
  package: "@modelcontextprotocol/server-filesystem",
  version: "2.5.0",
  server_version: "2.5.0",
  pid: 4916,
  restarts: 0,
  last_error: null,
  sandbox: "C:\\Users\\me\\JARVIS-Files",
  tools: [],
  ...over,
});

describe("capabilities panel (Phase 5a)", () => {
  it("shows status, pinned version, PID and restarts", () => {
    expect(serverLine(files())).toBe(
      "Running · @modelcontextprotocol/server-filesystem@2.5.0 · PID 4916",
    );
    expect(
      serverLine(files({ status: "failed", pid: null, restarts: 3 })),
    ).toBe(
      "Failed (gave up after 3 restarts) · @modelcontextprotocol/server-filesystem@2.5.0 · 3 restarts",
    );
    expect(
      serverLine(files({ status: "stopped", pid: null, restarts: 1 })),
    ).toContain("1 restart");
  });

  it("asks before switching a server", () => {
    expect(confirmText(files(), false)).toMatch(/^Switch off "files"\?/);
    expect(confirmText(files(), true)).toMatch(/writes still ask you first/);
  });
});
