import { describe, expect, it } from "vitest";
import { formatDay } from "./components/MemoryPanel";
import { DELETE_NOTE } from "./components/SessionList";
import { type MemoryItem, parseServerMessage, type ServerMessage } from "./protocol";
import { type AppState, initialState, reducer } from "./reducer";

const session = { id: "s1", created_at: 0, title: "Pune", message_count: 2, busy: false };

function server(s: AppState, msg: ServerMessage): AppState {
  return reducer(s, { kind: "server", msg });
}

function base(): AppState {
  return reducer(initialState, { kind: "sessions", sessions: [session] });
}

const mem = (id: number, text: string): MemoryItem => ({
  id,
  kind: "preference",
  text,
  source: "user_said",
  session_id: "s1",
  created_at: 1_766_400_000,
  updated_at: 1_766_400_000,
  pinned: false,
  superseded_by: null,
});

describe("memory (Phase 4)", () => {
  it("parses the memory messages", () => {
    for (const type of ["memory.saved", "memory.not_saved", "memory.deleted", "memory.paused"]) {
      expect(parseServerMessage(JSON.stringify({ v: 1, type }))).not.toBeNull();
    }
  });

  it("hello carries memory status; an old Bridge without it means off", () => {
    let s = server(base(), {
      v: 1, type: "hello", model: "qwen3:8b", provider: "ollama", paid: false,
      memory: { enabled: true, paused: true },
    });
    expect([s.memoryEnabled, s.memoryPaused]).toEqual([true, true]);
    s = server(s, { v: 1, type: "hello", model: "qwen3:8b", provider: "ollama", paid: false });
    expect([s.memoryEnabled, s.memoryPaused]).toEqual([false, false]);
  });

  it("a save shows a chip between the tool line and the answer, and Undo marks it", () => {
    let s = reducer(base(), { kind: "sent", sessionId: "s1", text: "I prefer Celsius" });
    s = server(s, {
      v: 1, type: "memory.saved", session_id: "s1", memory: mem(7, "Prefers Celsius"),
      superseded: [],
    });
    s = server(s, { v: 1, type: "chat.delta", session_id: "s1", text: "Got it." });
    const t = s.transcripts.s1!;
    expect(t.map((m) => m.role)).toEqual(["user", "memory", "assistant"]);
    expect(t[1]).toMatchObject({ text: "Prefers Celsius", memoryId: 7 });
    const rev = s.memoryRev;
    s = server(s, { v: 1, type: "memory.deleted", ids: [7] });
    expect(s.transcripts.s1![1]!.undone).toBe(true);
    expect(s.memoryRev).toBe(rev + 1);
  });

  it("a remember request that wasn't kept shows a Not saved chip without Undo", () => {
    let s = reducer(base(), { kind: "sent", sessionId: "s1", text: "Remember my PIN is 4821" });
    s = server(s, { v: 1, type: "chat.delta", session_id: "s1", text: "I can't keep that." });
    s = server(s, {
      v: 1, type: "memory.not_saved", session_id: "s1",
      reason: "it looks like a password, PIN or account number",
    });
    const t = s.transcripts.s1!;
    expect(t.map((m) => m.role)).toEqual(["user", "assistant", "memory"]);
    expect(t[2]).toMatchObject({
      text: "it looks like a password, PIN or account number", notSaved: true,
    });
    expect(t[2]!.memoryId).toBeUndefined();
  });

  it("pause from any client updates the header state", () => {
    const s = server(base(), { v: 1, type: "memory.paused", paused: true });
    expect(s.memoryPaused).toBe(true);
    expect(reducer(s, { kind: "memoryPaused", paused: false }).memoryPaused).toBe(false);
  });

  it("loads a stored chat after a restart but never over a live one", () => {
    let s = reducer(base(), {
      kind: "history",
      sessionId: "s1",
      messages: [
        { role: "user", text: "Weather in Pune?" },
        { role: "assistant", text: "" },
        { role: "assistant", text: "Warm." },
      ],
    });
    expect(s.transcripts.s1!.map((m) => [m.role, m.text])).toEqual([
      ["user", "Weather in Pune?"],
      ["assistant", "Warm."],
    ]);
    s = reducer(s, { kind: "history", sessionId: "s1", messages: [{ role: "user", text: "x" }] });
    expect(s.transcripts.s1).toHaveLength(2);
  });

  it("renames a session", () => {
    const s = reducer(base(), { kind: "renamed", session: { ...session, title: "Trip" } });
    expect(s.sessions[0]!.title).toBe("Trip");
  });

  it("says that deleting a chat keeps its summary", () => {
    expect(DELETE_NOTE).toMatch(/summary .* stays in Memory/);
  });

  it("formats memory dates", () => {
    expect(formatDay(1_766_400_000)).toMatch(/2025/);
  });
});
