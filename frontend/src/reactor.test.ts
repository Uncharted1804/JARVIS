import { describe, expect, it } from "vitest";
import { reactorClass, SETTLE_MS } from "./components/Reactor";

describe("the reactor settles when idle", () => {
  it("only idle and online settles", () => {
    expect(reactorClass("idle", false, false, true)).toBe("idle reactor--settled");
    expect(reactorClass("idle", false, false, false)).toBe("idle");
    expect(reactorClass("thinking", false, false, true)).toBe("thinking");
    expect(reactorClass("idle", true, false, true)).toBe("offline");
  });

  it("a wake flash is never settled", () => {
    expect(reactorClass("idle", false, true, true)).toBe("idle reactor--wake");
  });

  it("waits a while first", () => {
    expect(SETTLE_MS).toBeGreaterThanOrEqual(10_000);
  });
});
