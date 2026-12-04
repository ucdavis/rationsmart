import { describe, it, expect } from "vitest";
import { userFeedNamePrefix } from "@/lib/feed-name";

describe("userFeedNamePrefix", () => {
  it("is the first name and a dash", () => {
    expect(userFeedNamePrefix("Demo Farmer")).toBe("Demo-");
    expect(userFeedNamePrefix("  Satish   Kumar ")).toBe("Satish-");
    expect(userFeedNamePrefix("Asha")).toBe("Asha-");
  });

  it("is empty without a name", () => {
    expect(userFeedNamePrefix("")).toBe("");
    expect(userFeedNamePrefix("   ")).toBe("");
    expect(userFeedNamePrefix(undefined)).toBe("");
    expect(userFeedNamePrefix(null)).toBe("");
  });
});
