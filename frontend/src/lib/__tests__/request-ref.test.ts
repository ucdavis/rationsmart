import { describe, it, expect } from "vitest";
import { splitRef, withRef } from "@/lib/request-ref";

describe("request Ref (N28)", () => {
  it("withRef keeps the first 8 characters of the ID", () => {
    expect(withRef("Upstream timeout", "3f9a1c2e-7b41-4d0e")).toBe(
      "Upstream timeout · Ref 3f9a1c2e"
    );
  });

  it("splitRef returns the message and the code, so each can be translated on its own", () => {
    expect(splitRef("Upstream timeout · Ref 3f9a1c2e")).toEqual({
      text: "Upstream timeout",
      ref: "3f9a1c2e",
    });
  });

  it("splitRef leaves a message without a Ref untouched", () => {
    expect(splitRef("Profile updated!")).toEqual({ text: "Profile updated!", ref: null });
  });
});
