import { describe, it, expect } from "vitest";
import { readdirSync, readFileSync } from "node:fs";
import { join, relative } from "node:path";

// N23: jsdom has no layout, so a click in a render test reaches a ❓ that a
// real screen covers. This guard reads the source instead: a floating ❓ is
// pinned at the top-right corner, so the screen must not have a top bar
// (sticky header or Back button) for it to sit under.
const APP = join(__dirname, "..");

function pages(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const path = join(dir, e.name);
    if (e.isDirectory()) return e.name === "__tests__" ? [] : pages(path);
    return e.name.endsWith(".tsx") ? [path] : [];
  });
}

const withHelp = pages(APP)
  .map((path) => ({ file: relative(APP, path), src: readFileSync(path, "utf8") }))
  .filter(({ src }) => src.includes("<HelpButton"));

describe("❓ placement (N23)", () => {
  it("finds the screens that show a ❓", () => {
    // Sanity check, so a moved folder can't make the guard pass on nothing.
    expect(withHelp.map((p) => p.file)).toEqual(
      expect.arrayContaining(["login/page.tsx", "register/page.tsx", "set-new-pin/page.tsx"])
    );
  });

  it.each(withHelp.filter(({ src }) => /<HelpButton[^>]*\bfloating\b/.test(src)))(
    "$file floats the ❓ only because it has no top bar",
    ({ src }) => {
      expect(src).not.toMatch(/position:\s*"sticky"/);
      expect(src).not.toContain("<IcBack");
      expect(src).not.toContain("<Toolbar");
    }
  );

  it.each(withHelp.filter(({ src }) => /<IcBack|<Toolbar/.test(src)))(
    "$file puts the ❓ inside its top bar",
    ({ src }) => {
      expect(src).not.toMatch(/<HelpButton[^>]*\bfloating\b/);
    }
  );
});
