import { describe, expect, it } from "vitest";
import { parseServerMessage, type ServerMessage } from "./protocol";
import {
  initialState,
  llmBannerFor,
  NO_CREDENTIAL,
  OLLAMA_DOWN,
  reducer,
  type AppState,
} from "./reducer";

const session = { id: "s1", created_at: 0, title: "New chat", message_count: 0, busy: false };

function withSession(): AppState {
  return reducer(initialState, { kind: "sessions", sessions: [session] });
}

function server(s: AppState, msg: ServerMessage): AppState {
  return reducer(s, { kind: "server", msg });
}

describe("reducer (Ollama, free provider)", () => {
  it("streams deltas, closes on done, records tokens/s and never shows cost", () => {
    let s = server(withSession(), {
      v: 1, type: "hello", model: "qwen3:8b", provider: "ollama", paid: false,
    });
    expect(s.paid).toBe(false);
    s = reducer(s, { kind: "sent", sessionId: "s1", text: "Good evening" });
    expect(s.busy.s1).toBe(true);
    expect(s.sessions[0]!.title).toBe("Good evening");
    s = server(s, { v: 1, type: "state", state: "thinking", session_id: "s1" });
    expect(s.reactor).toBe("thinking");
    for (const t of ["Good ", "evening, ", "sir."]) {
      s = server(s, { v: 1, type: "chat.delta", session_id: "s1", text: t });
    }
    expect(s.transcripts.s1![1]).toMatchObject({
      role: "assistant", text: "Good evening, sir.", streaming: true,
    });

    s = server(s, {
      v: 1, type: "chat.done", session_id: "s1", stop_reason: "end_turn", done_reason: "stop",
      model: "qwen3:8b", prompt_tokens: 285, output_tokens: 40, tokens_per_s: 41.7, detail: null,
    });
    const reply = s.transcripts.s1![1]!;
    expect(reply.streaming).toBe(false);
    expect(reply.meta).toBe("285 in / 40 out · 41.7 tok/s");
    expect(reply.meta).not.toContain("$");
    expect(s.lastTokensPerS).toBe(41.7);
    expect(s.busy.s1).toBe(false);
  });

  it("marks a cancelled reply as stopped and keeps the last speed", () => {
    let s: AppState = { ...withSession(), lastTokensPerS: 30 };
    s = reducer(s, { kind: "sent", sessionId: "s1", text: "x" });
    s = server(s, { v: 1, type: "chat.delta", session_id: "s1", text: "part" });
    s = server(s, {
      v: 1, type: "chat.done", session_id: "s1", stop_reason: "cancelled", done_reason: null,
      model: "qwen3:8b", prompt_tokens: null, output_tokens: null, tokens_per_s: null,
      detail: "Stopped.",
    });
    const t = s.transcripts.s1!;
    expect(t[1]).toMatchObject({ text: "part", streaming: false, meta: "stopped" });
    expect(t[2]).toMatchObject({ role: "notice", text: "Stopped." });
    expect(s.busy.s1).toBe(false);
    expect(s.lastTokensPerS).toBe(30);
  });

  it("shows the Ollama-down banner from health and from a chat error, and clears it", () => {
    let s = reducer(withSession(), {
      kind: "health",
      llm: { provider: "ollama", model: "qwen3:8b", reachable: false, model_present: null },
    });
    expect(s.llmBanner).toBe(OLLAMA_DOWN);
    s = reducer(s, {
      kind: "health",
      llm: { provider: "ollama", model: "qwen3:8b", reachable: true, model_present: true },
    });
    expect(s.llmBanner).toBeNull();

    s = reducer(s, { kind: "sent", sessionId: "s1", text: "hi" });
    s = server(s, {
      v: 1, type: "chat.error", session_id: "s1", code: "llm_unavailable", message: OLLAMA_DOWN,
    });
    expect(s.llmBanner).toBe(OLLAMA_DOWN);
    expect(s.transcripts.s1!.at(-1)).toMatchObject({ role: "notice", error: true });
    expect(s.busy.s1).toBe(false);
  });

  it("keeps the busy flag on a busy error", () => {
    let s = reducer(withSession(), { kind: "sent", sessionId: "s1", text: "a" });
    s = server(s, { v: 1, type: "chat.error", session_id: "s1", code: "busy", message: "busy" });
    expect(s.busy.s1).toBe(true);
    expect(s.llmBanner).toBeNull();
  });
});

describe("llmBannerFor", () => {
  it("covers Ollama down, model missing, ready, and Claude credential", () => {
    expect(
      llmBannerFor({ provider: "ollama", model: "qwen3:8b", reachable: false, model_present: null }),
    ).toBe(OLLAMA_DOWN);
    expect(
      llmBannerFor({ provider: "ollama", model: "does-not-exist", reachable: true, model_present: false }),
    ).toBe("Model does-not-exist isn't downloaded. Run: ollama pull does-not-exist");
    expect(
      llmBannerFor({ provider: "ollama", model: "qwen3:8b", reachable: true, model_present: true }),
    ).toBeNull();
    expect(
      llmBannerFor({
        provider: "claude", model: "claude-opus-5-5", reachable: null, model_present: null,
        credential_present: false,
      }),
    ).toBe(NO_CREDENTIAL);
    expect(
      llmBannerFor({
        provider: "claude", model: "claude-opus-5-5", reachable: null, model_present: null,
        credential_present: true,
      }),
    ).toBeNull();
  });
});

describe("reducer (Claude, paid provider)", () => {
  it("tracks today's cost and shows it in the reply meta", () => {
    let s = server(withSession(), {
      v: 1, type: "hello", model: "claude-opus-5-5", provider: "claude", paid: true,
      today_cost_usd: 0.1, daily_cap_usd: 5,
    });
    expect(s.paid).toBe(true);
    expect(s.dailyCap).toBe(5);
    s = reducer(s, { kind: "sent", sessionId: "s1", text: "x" });
    s = server(s, { v: 1, type: "chat.delta", session_id: "s1", text: "hi" });
    s = server(s, {
      v: 1, type: "chat.done", session_id: "s1", stop_reason: "end_turn", model: "claude-opus-5-5",
      prompt_tokens: 3000, output_tokens: 500, detail: null,
      usage: { input_tokens: 3000, output_tokens: 500, cache_read_input_tokens: 0,
               cache_creation_input_tokens: 0 },
      cost_usd: 0.022, today_cost_usd: 0.122,
    });
    expect(s.todayCost).toBe(0.122);
    expect(s.transcripts.s1![1]!.meta).toBe("3000 in / 500 out · $0.02");
  });
});

describe("session list", () => {
  it("selects another session after deleting the active one", () => {
    let s = reducer(initialState, {
      kind: "sessions",
      sessions: [session, { ...session, id: "s2" }],
    });
    s = reducer(s, { kind: "select", id: "s2" });
    s = reducer(s, { kind: "deleted", id: "s2" });
    expect(s.activeId).toBe("s1");
  });
});

describe("parseServerMessage", () => {
  it("rejects unknown versions, types and junk", () => {
    expect(parseServerMessage("nope")).toBeNull();
    expect(parseServerMessage(JSON.stringify({ v: 2, type: "state", state: "idle" }))).toBeNull();
    expect(parseServerMessage(JSON.stringify({ v: 1, type: "evil" }))).toBeNull();
    expect(parseServerMessage(JSON.stringify({ v: 1, type: "state", state: "idle" }))).not.toBeNull();
  });
});
