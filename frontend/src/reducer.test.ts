import { describe, expect, it } from "vitest";
import { parseServerMessage } from "./protocol";
import { initialState, reducer, type AppState } from "./reducer";

const session = { id: "s1", created_at: 0, title: "New chat", message_count: 0, busy: false };

function withSession(): AppState {
  return reducer(initialState, { kind: "sessions", sessions: [session] });
}

describe("reducer", () => {
  it("streams deltas into one assistant message and closes it on done", () => {
    let s = withSession();
    s = reducer(s, { kind: "sent", sessionId: "s1", text: "Good evening" });
    expect(s.busy.s1).toBe(true);
    expect(s.sessions[0]!.title).toBe("Good evening");
    s = reducer(s, { kind: "server", msg: { v: 1, type: "state", state: "thinking", session_id: "s1" } });
    expect(s.reactor).toBe("thinking");
    for (const t of ["Good ", "evening, ", "sir."]) {
      s = reducer(s, { kind: "server", msg: { v: 1, type: "chat.delta", session_id: "s1", text: t } });
    }
    const t = s.transcripts.s1!;
    expect(t).toHaveLength(2);
    expect(t[1]).toMatchObject({ role: "assistant", text: "Good evening, sir.", streaming: true });

    s = reducer(s, {
      kind: "server",
      msg: {
        v: 1, type: "chat.done", session_id: "s1", stop_reason: "end_turn", model: "m",
        usage: { input_tokens: 3000, output_tokens: 500, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 },
        cost_usd: 0.022, today_cost_usd: 0.5, detail: null,
      },
    });
    expect(s.transcripts.s1![1]!.streaming).toBe(false);
    expect(s.transcripts.s1![1]!.meta).toContain("3000 in / 500 out");
    expect(s.todayCost).toBe(0.5);
    expect(s.busy.s1).toBe(false);
  });

  it("marks a cancelled reply as stopped", () => {
    let s = reducer(withSession(), { kind: "sent", sessionId: "s1", text: "x" });
    s = reducer(s, { kind: "server", msg: { v: 1, type: "chat.delta", session_id: "s1", text: "part" } });
    s = reducer(s, {
      kind: "server",
      msg: {
        v: 1, type: "chat.done", session_id: "s1", stop_reason: "cancelled", model: "m",
        usage: null, cost_usd: null, today_cost_usd: 0, detail: "Stopped.",
      },
    });
    const t = s.transcripts.s1!;
    expect(t[1]).toMatchObject({ text: "part", streaming: false, meta: "stopped" });
    expect(t[2]).toMatchObject({ role: "notice", text: "Stopped." });
    expect(s.busy.s1).toBe(false);
  });

  it("shows a no-credential error as a banner and a notice", () => {
    let s = reducer(withSession(), { kind: "sent", sessionId: "s1", text: "hi" });
    s = reducer(s, {
      kind: "server",
      msg: { v: 1, type: "chat.error", session_id: "s1", code: "no_credential", message: "No Claude credential found." },
    });
    expect(s.banner).toBe("No Claude credential found.");
    expect(s.credential).toBe(false);
    expect(s.transcripts.s1!.at(-1)).toMatchObject({ role: "notice", error: true });
    expect(s.busy.s1).toBe(false);
  });

  it("keeps the busy flag on a busy error", () => {
    let s = reducer(withSession(), { kind: "sent", sessionId: "s1", text: "a" });
    s = reducer(s, {
      kind: "server",
      msg: { v: 1, type: "chat.error", session_id: "s1", code: "busy", message: "busy" },
    });
    expect(s.busy.s1).toBe(true);
  });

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
