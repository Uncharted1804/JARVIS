import { useEffect, useState } from "react";
import type { Capabilities, McpServerInfo, McpStatus } from "../protocol";

export interface CapabilitiesApi {
  load: () => Promise<Capabilities>;
  setServer: (name: string, enabled: boolean) => Promise<void>;
}

interface Props {
  api: CapabilitiesApi;
  onClose: () => void;
}

const STATUS_LABEL: Record<McpStatus, string> = {
  stopped: "Not started (starts on the first file question)",
  starting: "Starting",
  running: "Running",
  restarting: "Restarting",
  failed: "Failed (gave up after 3 restarts)",
  disabled: "Switched off",
};

/** One line about a server: status, pinned version, PID and restarts. */
export function serverLine(s: McpServerInfo): string {
  const parts = [
    STATUS_LABEL[s.status] ?? s.status,
    `${s.package}@${s.version}`,
  ];
  if (s.pid) parts.push(`PID ${s.pid}`);
  if (s.restarts)
    parts.push(`${s.restarts} restart${s.restarts === 1 ? "" : "s"}`);
  return parts.join(" · ");
}

/** The question the switch asks before it changes anything. */
export function confirmText(s: McpServerInfo, enabled: boolean): string {
  return enabled
    ? `Switch on "${s.name}"? JARVIS can then use its tools again (writes still ask you first).`
    : `Switch off "${s.name}"? JARVIS stops it and can't use its tools until you switch it back on.`;
}

/** What JARVIS can do (read-only), with one switch per MCP server. */
export function CapabilitiesPanel({ api, onClose }: Props) {
  const [caps, setCaps] = useState<Capabilities | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [rev, setRev] = useState(0);

  useEffect(() => {
    let live = true;
    api
      .load()
      .then((c) => live && setCaps(c))
      .catch(
        () => live && setError("Couldn't load capabilities from the Bridge."),
      );
    return () => {
      live = false;
    };
  }, [api, rev]);

  const toggle = (s: McpServerInfo, enabled: boolean) => {
    if (!window.confirm(confirmText(s, enabled))) return;
    setError(null);
    api
      .setServer(s.name, enabled)
      .then(() => setRev((r) => r + 1))
      .catch(() => setError("The Bridge didn't accept that. Try again."));
  };

  return (
    <aside className="memory caps" role="dialog" aria-label="Capabilities">
      <div className="memory__head">
        <h2>Capabilities</h2>
        <button
          type="button"
          className="memory__close"
          onClick={onClose}
          aria-label="Close"
        >
          ×
        </button>
      </div>
      <p className="memory__note">
        What JARVIS can use. L1 runs on its own, L2 asks you first, L3 is never
        allowed.
      </p>
      {error && <div className="memory__error">{error}</div>}
      {caps === null && !error && <p className="memory__empty">Loading…</p>}
      {caps && (
        <div className="caps__body">
          <h3>Built-in tools</h3>
          <ul className="caps__list">
            {caps.tools.map((t) => (
              <li key={t.name}>
                <code>{t.name}</code>{" "}
                <span className="approval__kind">{t.level}</span>{" "}
                {t.uses_network ? "uses the internet" : "no network"}
                {!t.enabled && " · off"}
              </li>
            ))}
          </ul>
          <h3>MCP servers</h3>
          {caps.mcp.config_error && (
            <div className="memory__error">
              config/mcp.toml was refused: {caps.mcp.config_error}
            </div>
          )}
          {caps.mcp.servers.length === 0 && (
            <p className="memory__empty">None configured.</p>
          )}
          {caps.mcp.servers.map((s) => (
            <section key={s.name} className="memory__item">
              <label className="memory__pause">
                <input
                  type="checkbox"
                  checked={s.enabled}
                  onChange={(e) => toggle(s, e.target.checked)}
                  aria-label={`Use the ${s.name} server`}
                />
                <strong>{s.name}</strong>
              </label>
              <div className="memory__note">{serverLine(s)}</div>
              {s.sandbox && (
                <div className="memory__note">Folder: {s.sandbox}</div>
              )}
              {s.last_error && (
                <div className="memory__note">Last error: {s.last_error}</div>
              )}
              <ul className="caps__list">
                {s.tools.map((t) => (
                  <li
                    key={t.name}
                    className={t.exposed ? undefined : "caps__hidden"}
                  >
                    <code>{t.name}</code>{" "}
                    {t.level ? (
                      <span className="approval__kind">{t.level}</span>
                    ) : (
                      "hidden"
                    )}
                    {Object.keys(t.annotations).length > 0 && (
                      <span
                        className="caps__ann"
                        title="What the server says about the tool (it never lowers a level)"
                      >
                        {" "}
                        {Object.entries(t.annotations)
                          .filter(([k]) => k.endsWith("_hint"))
                          .map(
                            ([k, v]) =>
                              `${k.replace("_hint", "")}=${String(v)}`,
                          )
                          .join(" ")}
                      </span>
                    )}
                  </li>
                ))}
              </ul>
            </section>
          ))}
          <h3>Not connected yet</h3>
          <ul className="caps__list">
            {caps.integrations.map((i) => (
              <li key={i.key}>
                <strong>{i.name}</strong>{" "}
                {i.connected ? "· connected" : "· not connected"}
                <div className="memory__note">
                  Would let JARVIS {i.can.join("; ")}. Needs{" "}
                  {i.needs.join("; ")}.{" "}
                  <a href={i.setup_url} target="_blank" rel="noreferrer">
                    Setup guide
                  </a>
                  {!i.url_verified && " (unverified)"}
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </aside>
  );
}
