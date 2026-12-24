import { describe, expect, it } from "vitest";
import { parseServerMessage, type ServerMessage } from "./protocol";
import {
  FETCH_VOICE_MODELS,
  initialState,
  llmBannerFor,
  NO_CREDENTIAL,
  NO_SPEECH,
  OLLAMA_DOWN,
  reactorView,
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
  it("shows a model-load failure until a chat works again", () => {
    const failed = "Ollama couldn't load the model on the GPU. Try again; if it keeps happening, restart Ollama.";
    expect(
      llmBannerFor({ provider: "ollama", model: "qwen3:8b", reachable: true, model_present: true, load_error: failed }),
    ).toBe(failed);
  });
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

describe("voice (Phase 2a)", () => {
  it("turns a transcript into the user's message and marks the session busy", () => {
    let s = server(withSession(), { v: 1, type: "state", state: "listening", session_id: "s1" });
    expect(s.reactor).toBe("listening");
    s = server(s, { v: 1, type: "voice.level", rms: 0.2 });
    expect(s.level).toBe(0.2);
    s = server(s, { v: 1, type: "state", state: "transcribing", session_id: "s1" });
    s = server(s, {
      v: 1, type: "voice.transcript", session_id: "s1", text: "Good evening JARVIS", stt_ms: 280,
    });
    expect(s.transcripts.s1).toEqual([
      expect.objectContaining({ role: "user", text: "Good evening JARVIS" }),
    ]);
    expect(s.busy.s1).toBe(true);
    expect(s.sessions[0]!.title).toBe("Good evening JARVIS");
  });

  it("shows 'Didn't catch that' for an empty transcript and sends nothing", () => {
    const s = server(withSession(), {
      v: 1, type: "voice.transcript", session_id: "s1", text: "", stt_ms: 0,
    });
    expect(s.transcripts.s1).toEqual([expect.objectContaining({ role: "notice", text: NO_SPEECH })]);
    expect(s.busy.s1).toBeUndefined();
  });

  it("keeps the reactor speaking while audio plays after the text is done", () => {
    let s = server(withSession(), { v: 1, type: "voice.speaking", active: true, session_id: "s1",
      release_to_audio_ms: 1234 });
    s = server(s, { v: 1, type: "state", state: "idle", session_id: "s1" });
    expect(s.reactor).toBe("idle");
    expect(reactorView(s)).toBe("speaking");
    expect(s.lastReleaseToAudioMs).toBe(1234);
    s = server(s, { v: 1, type: "voice.speaking", active: false, session_id: "s1" });
    expect(reactorView(s)).toBe("idle");
    expect(s.level).toBe(0);
    // listening wins over leftover speech
    s = server(server(s, { v: 1, type: "voice.speaking", active: true }),
      { v: 1, type: "state", state: "listening", session_id: "s1" });
    expect(reactorView(s)).toBe("listening");
  });

  it("clamps the level", () => {
    expect(server(withSession(), { v: 1, type: "voice.level", rms: 3 }).level).toBe(1);
    expect(server(withSession(), { v: 1, type: "voice.level", rms: -1 }).level).toBe(0);
  });

  it("puts mic and model problems in the voice banner, other errors in the chat", () => {
    let s = server(withSession(), {
      v: 1, type: "voice.error", session_id: "s1", code: "mic_unavailable",
      message: "Couldn't open the microphone. Check Windows Settings > Privacy & security > Microphone",
    });
    expect(s.voiceBanner).toMatch(/Privacy & security/);
    expect(s.transcripts.s1).toBeUndefined();
    // a successful transcript proves the mic works again
    s = server(s, { v: 1, type: "voice.transcript", session_id: "s1", text: "hi", stt_ms: 1 });
    expect(s.voiceBanner).toBeNull();

    s = server(s, { v: 1, type: "voice.error", session_id: "s1", code: "stt_failed",
      message: "Speech recognition failed." });
    expect(s.transcripts.s1!.at(-1)).toMatchObject({ role: "notice", error: true });
    expect(s.voiceBanner).toBeNull();
  });

  it("shows the fetch command when health reports missing models, and clears it", () => {
    const llm = { provider: "ollama" as const, model: "qwen3:8b", reachable: true, model_present: true };
    const voice = {
      enabled: true, models_present: false,
      stt: { model: "small", device: "cuda", loaded: false }, tts: { voice: "bm_george", loaded: false },
    };
    let s = reducer(withSession(), { kind: "health", llm, voice });
    expect(s.voiceBanner).toBe(FETCH_VOICE_MODELS);
    expect(s.voiceBanner).toContain("fetch-voice-models.ps1");
    s = reducer(s, { kind: "health", llm, voice: { ...voice, models_present: true } });
    expect(s.voiceBanner).toBeNull();
    s = reducer(s, { kind: "health", llm, voice: { ...voice, enabled: false } });
    expect(s.voiceEnabled).toBe(false);
    expect(s.voiceBanner).toBeNull();
  });

  it("switches mode and stops showing speech when the connection drops", () => {
    let s = reducer(withSession(), { kind: "voiceMode", mode: "text" });
    expect(s.voiceMode).toBe("text");
    s = server(s, { v: 1, type: "voice.speaking", active: true });
    s = reducer(s, { kind: "conn", conn: "closed" });
    expect(s.speaking).toBe(false);
  });

  it("parses voice messages", () => {
    for (const type of ["voice.transcript", "voice.speaking", "voice.level", "voice.error"]) {
      expect(parseServerMessage(JSON.stringify({ v: 1, type }))).not.toBeNull();
    }
  });
});

describe("hands-free (Phase 2b)", () => {
  it("is off until the Bridge says otherwise, and follows listening_mode", () => {
    let s = withSession();
    expect(s.alwaysOn).toBe(false);
    s = server(s, { v: 1, type: "voice.listening_mode", always_on: true });
    expect(s.alwaysOn).toBe(true);
    s = server(s, { v: 1, type: "voice.listening_mode", always_on: false });
    expect(s.alwaysOn).toBe(false);
  });

  it("drops the listening indicator when the connection drops", () => {
    let s = server(withSession(), { v: 1, type: "voice.listening_mode", always_on: true });
    s = reducer(s, { kind: "conn", conn: "closed" });
    expect(s.alwaysOn).toBe(false);
  });

  it("counts wake words (the Reactor flashes) and records wake-to-audio", () => {
    let s = withSession();
    s = server(s, { v: 1, type: "voice.wake", score: 0.93, session_id: "s1" });
    s = server(s, { v: 1, type: "voice.wake", score: 0.88 });
    expect(s.wakeCount).toBe(2);
    s = server(s, {
      v: 1, type: "voice.speaking", active: true, session_id: "s1",
      release_to_audio_ms: 950, wake_to_audio_ms: 2400,
    });
    expect(s.lastWakeToAudioMs).toBe(2400);
    expect(s.lastReleaseToAudioMs).toBe(950);
  });

  it("takes the hotkeys from health", () => {
    const hotkeys = {
      enabled: true, running: true, push_to_talk: "ctrl+alt+j", stop: "ctrl+alt+k",
      toggle_listening: "ctrl+alt+m", error: null,
    };
    const s = reducer(withSession(), {
      kind: "health",
      llm: { provider: "ollama", model: "qwen3:8b", reachable: true, model_present: true },
      voice: {
        enabled: true, stt: { model: "small", device: "cuda", loaded: true },
        tts: { voice: "bm_george", loaded: true }, models_present: true, hotkeys,
      },
    });
    expect(s.hotkeys).toEqual(hotkeys);
  });

  it("parses the new messages", () => {
    expect(parseServerMessage('{"v":1,"type":"voice.wake","score":0.9}')).not.toBeNull();
    expect(
      parseServerMessage('{"v":1,"type":"voice.listening_mode","always_on":true}'),
    ).not.toBeNull();
  });
});

describe("tools (Phase 3a)", () => {
  const started: ServerMessage = {
    v: 1, type: "tool_started", session_id: "s1", call_id: "c1", tool: "web_search",
    label: "Searching the web: dune 3 leaks",
  };
  const finished: ServerMessage = {
    v: 1, type: "tool_finished", session_id: "s1", call_id: "c1", tool: "web_search",
    decision: "allowed", summary: "Searched: dune 3 leaks", error: false, duration_ms: 900,
  };
  const approval: ServerMessage = {
    v: 1, type: "approval_request", id: "a1", session_id: "s1", tool: "open_url", level: "L2",
    args: { url: "https://youtube.com" }, after_untrusted: true, timeout_s: 60,
  };

  it("shows an activity line while a tool runs, then a compact tool note", () => {
    let s = reducer(withSession(), { kind: "sent", sessionId: "s1", text: "any dune 3 leaks?" });
    s = server(s, started);
    expect(s.activity.s1).toBe("Searching the web: dune 3 leaks");
    s = server(s, finished);
    expect(s.activity.s1).toBeNull();
    expect(s.transcripts.s1!.at(-1)).toMatchObject({ role: "tool", text: "Searched: dune 3 leaks" });
  });

  it("attaches sources to the answer", () => {
    let s = reducer(withSession(), { kind: "sent", sessionId: "s1", text: "q" });
    s = server(s, { v: 1, type: "chat.delta", session_id: "s1", text: "Variety says so." });
    s = server(s, {
      v: 1, type: "sources", session_id: "s1",
      sources: [{ title: "Variety", url: "https://variety.com/x" }],
    });
    s = server(s, {
      v: 1, type: "chat.done", session_id: "s1", stop_reason: "end_turn", model: "qwen3:8b",
      prompt_tokens: 1, output_tokens: 1, detail: null,
    });
    const last = s.transcripts.s1!.at(-1)!;
    expect(last.role).toBe("assistant");
    expect(last.sources).toEqual([{ title: "Variety", url: "https://variety.com/x" }]);
    expect(last.streaming).toBe(false);
  });

  it("holds an approval card until answered, finished, or disconnected", () => {
    let s = server(withSession(), approval);
    expect(s.approvals).toHaveLength(1);
    expect(s.approvals[0]).toMatchObject({
      id: "a1", afterUntrusted: true, privateData: false, timeoutS: 60,
    });
    const priv = server(withSession(), { ...approval, id: "a2", private_data: true });
    expect(priv.approvals[0]).toMatchObject({ id: "a2", privateData: true, reason: null });
    const mem = server(withSession(), { ...approval, id: "a3", reason: "memory_text" });
    expect(mem.approvals[0]).toMatchObject({ id: "a3", reason: "memory_text" });
    expect(s.activity.s1).toBe("Waiting for your approval…");
    expect(reducer(s, { kind: "approvalAnswered", id: "a1" }).approvals).toHaveLength(0);
    const denied = server(s, { ...finished, tool: "open_url", decision: "timeout", error: true });
    expect(denied.approvals).toHaveLength(0);
    expect(denied.transcripts.s1!.at(-1)).toMatchObject({ text: "open_url: not approved in time" });
    expect(reducer(s, { kind: "conn", conn: "closed" }).approvals).toHaveLength(0);
  });

  it("clears activity and approvals when the turn ends", () => {
    let s = server(server(withSession(), started), approval);
    s = server(s, {
      v: 1, type: "chat.done", session_id: "s1", stop_reason: "cancelled", model: "qwen3:8b",
      prompt_tokens: null, output_tokens: null, detail: "Stopped.",
    });
    expect(s.activity.s1).toBeNull();
    expect(s.approvals).toHaveLength(0);
  });

  it("parses tool messages", () => {
    for (const m of [started, finished, approval]) {
      expect(parseServerMessage(JSON.stringify(m))).not.toBeNull();
    }
    expect(parseServerMessage('{"v":1,"type":"sources","session_id":"s1","sources":[]}')).not.toBeNull();
  });
});

describe("source links", () => {
  it("only renders http(s) links", async () => {
    const { safeHref } = await import("./components/Chat");
    expect(safeHref("https://variety.com/x")).toBe("https://variety.com/x");
    expect(safeHref("javascript:alert(1)")).toBeNull();
    expect(safeHref("data:text/html,hi")).toBeNull();
    expect(safeHref("not a url")).toBeNull();
  });

  it("counts down approvals", async () => {
    const { secondsLeft } = await import("./components/ApprovalCard");
    const a = {
      id: "a", sessionId: "s1", tool: "open_url", level: "L2" as const, args: {},
      afterUntrusted: false, privateData: false, reason: null, timeoutS: 60, receivedAt: 1_000,
    };
    expect(secondsLeft(a, 1_000)).toBe(60);
    expect(secondsLeft(a, 31_500)).toBe(30);
    expect(secondsLeft(a, 99_000)).toBe(0);
  });
});

describe("desktop app (Phase 5c)", () => {
  it("shows the Bridge's system notice as a banner", () => {
    const raw = JSON.stringify({
      v: 1,
      type: "system_notice",
      code: "memory_unload",
      message: "Freed memory by unloading the model. The next reply will be a bit slower.",
    });
    const msg = parseServerMessage(raw);
    expect(msg?.type).toBe("system_notice");
    const s = server(withSession(), msg!);
    expect(s.banner).toBe("Freed memory by unloading the model. The next reply will be a bit slower.");
  });
});
