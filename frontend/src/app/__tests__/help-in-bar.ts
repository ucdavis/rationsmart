import { fireEvent, screen } from "@testing-library/react";
import { expect, type Mock } from "vitest";

/**
 * N23: the screen's ❓ sits in its top bar next to Back (not floated over the
 * bar, which covers it) and opens that screen's help topic.
 */
export function expectHelpInTopBar(screenKey: string, push: Mock) {
  const help = screen.getByRole("button", { name: "How to" });
  const back = screen.getByRole("button", { name: "Back" });
  expect(help.parentElement).toBe(back.parentElement);
  expect(help.style.position).toBe("");
  fireEvent.click(help);
  expect(push).toHaveBeenCalledWith(expect.stringContaining(`screen=${screenKey}`));
}
