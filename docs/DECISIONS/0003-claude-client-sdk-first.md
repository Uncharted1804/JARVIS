# ADR-0003: Use the Anthropic client SDK (Messages API) for Phase 1; evaluate the Agent SDK later

- Status: accepted (2026-12-17)
- Context: Options are the client SDK (we own the loop), the Claude Agent SDK (Claude Code as a library: built-in tools, hooks, MCP, permission callbacks), and Managed Agents (cloud sandbox). JARVIS must act on the local laptop under our own permission engine. Both SDKs need Console/API credentials; Anthropic does not allow claude.ai subscription login for products built on the Agent SDK unless approved.
- Decision: Phase 1 uses `anthropic` with streaming, behind a minimal `LLMProvider` protocol. Default model `claude-opus-5-5`, effort set explicitly, configurable in `config/jarvis.toml`. Spike the Agent SDK in Phase 3 for a coding/file agent, routing its permission callback into our engine. Managed Agents rejected for the core (runs in the cloud, not on the laptop).
- Consequences: JARVIS runtime is pay-per-token on a Console account. We own tool-loop code in Phase 3, which gives full control of approvals and audit.
