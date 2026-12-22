import { describe, it, expect, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import Snackbar from "@/components/ui/Snackbar";
import { useStore, type User } from "@/lib/store";

// N28: a server error ends in "· Ref abcd1234". The snackbar translates the
// message and the word "Ref" separately and leaves the code as it is —
// translating the whole string would find no label and show English.
const hindiUser = {
  id: "u-1",
  name: "A",
  email: "a@dg.org",
  country: "India",
  country_id: "1",
  country_code: "IN",
  currency: "INR",
  pin: "123456",
  is_admin: false,
  token: "jwt",
  registered_language: "hi",
  preferred_language: "hi",
} as User;

beforeEach(() => {
  useStore.setState({ user: hindiUser, lastUiLanguage: "hi" });
});

describe("Snackbar — Ref code (N28)", () => {
  it("translates 'Ref' and keeps the code", async () => {
    useStore.setState({
      snackbar: { message: "Upstream timeout · Ref 3f9a1c2e", type: "error", visible: true },
    } as never);
    render(<Snackbar />);
    expect(await screen.findByText(/संदर्भ 3f9a1c2e$/)).toBeInTheDocument();
  });

  it("shows a message without a Ref as before", async () => {
    useStore.setState({
      snackbar: { message: "Upstream timeout", type: "error", visible: true },
    } as never);
    render(<Snackbar />);
    expect(await screen.findByText("Upstream timeout")).toBeInTheDocument();
  });
});
