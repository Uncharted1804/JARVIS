# ADR-0004: Loopback-only Bridge with per-launch token and Origin check

- Status: accepted (2026-12-17)
- Context: The Bridge will eventually execute privileged actions. Any web page in your browser can send requests to localhost.
- Decision: Bind 127.0.0.1; random 32-byte token per launch stored in a user-only file and passed to the UI by the launcher; WebSocket Origin allowlist; `/health` is the only unauthenticated route and returns no secrets.
- Consequences: Remote/phone access needs a separate design (Phase 8).
