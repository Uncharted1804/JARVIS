import { describe, expect, it } from "vitest";
import { cleanForDisplay } from "./display";

describe("cleanForDisplay", () => {
  it("strips markdown emphasis, headings, links and bullets", () => {
    const md = "## Update\n**Bitcoin** is *down*, per [Fortune](https://fortune.com).\n- one\n1. two";
    expect(cleanForDisplay(md)).toBe("Update\nBitcoin is down, per Fortune.\n• one\n1. two");
  });

  it("drops a Sources line and everything after it", () => {
    expect(cleanForDisplay("Answer here.\n\n**Sources:**\n- https://a.test\n- b")).toBe(
      "Answer here.",
    );
  });

  it("drops a Sources sentence at the end of a line", () => {
    expect(cleanForDisplay("No big features. Sources: TechRepublic, Engadget.")).toBe(
      "No big features.",
    );
  });

  it("leaves plain text and code alone", () => {
    expect(cleanForDisplay("Plain 3*4 = 12 and snake_case_name.")).toBe(
      "Plain 3*4 = 12 and snake_case_name.",
    );
    expect(cleanForDisplay("```\n**x**\n```")).toBe("**x**");
  });
});
