import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { useState } from "react";

const {
  getFeedTypes,
  getFeedCategories,
  getFeedSubCategories,
  updateCustomFeed,
  insertCustomFeed,
  checkInsertOrUpdate,
  getFeedDetails,
} = vi.hoisted(() => ({
  getFeedTypes: vi.fn(),
  getFeedCategories: vi.fn(),
  getFeedSubCategories: vi.fn(),
  updateCustomFeed: vi.fn(),
  insertCustomFeed: vi.fn(),
  checkInsertOrUpdate: vi.fn(),
  getFeedDetails: vi.fn(),
}));

vi.mock("@/lib/api", async () => {
  const actual = await vi.importActual<typeof import("@/lib/api")>("@/lib/api");
  return {
    ...actual,
    getFeedTypes,
    getFeedCategories,
    getFeedSubCategories,
    updateCustomFeed,
    insertCustomFeed,
    checkInsertOrUpdate,
    getFeedDetails,
  };
});

import FeedRow from "@/components/FeedRow";
import { taxonomyId } from "@/lib/taxonomy-id";
import type { FeedItem } from "@/lib/api";
import { useStore, type User } from "@/lib/store";

// --- fixtures --------------------------------------------------------

function makeItem(over: Partial<FeedItem> = {}): FeedItem {
  return {
    id: "row-1",
    feed_type_id: null,
    feed_type_name: "",
    category_id: null,
    category_name: "",
    sub_category_id: null,
    sub_category_name: "",
    feed_uuid: null,
    display_name: null,
    price_per_kg: null,
    quantity_kg: null,
    inclusion_limits_enabled: false,
    min_kg_per_day: null,
    max_kg_per_day: null,
    ...over,
  };
}

function seedUser(over: Partial<User> = {}): User {
  return {
    id: "u-1",
    name: "Aiyappa Test",
    email: "aiyappa@dg.org",
    country: "India",
    country_id: "1",
    country_code: "IN",
    currency: "INR",
    pin: "123456",
    is_admin: false,
    token: "jwt",
    registered_language: "en",
    preferred_language: "en",
    ...over,
  };
}

beforeEach(() => {
  vi.resetAllMocks();
  // Persistent, harmless defaults — individual tests override with
  // mockResolvedValueOnce for the specific call(s) they care about.
  getFeedTypes.mockResolvedValue({ data: [] });
  getFeedCategories.mockResolvedValue({ data: [] });
  getFeedSubCategories.mockResolvedValue({ data: { standard_feeds: [], custom_feeds: [] } });
  checkInsertOrUpdate.mockResolvedValue({ data: { action: "update", feed_id: "u1" } });
  getFeedDetails.mockResolvedValue({ data: {} });
  // The real reply: the new feed flat at the top level (N2).
  insertCustomFeed.mockResolvedValue({
    data: { success: true, feed_id: "copy-uuid", fd_name: "Aiyappa-Copy" },
  });
  updateCustomFeed.mockResolvedValue({ data: {} });

  useStore.setState({
    user: seedUser(),
    cattleInfo: null,
    feedSelectionType: "recommendation",
    feedSelections: [],
    reportData: null,
    dietLimits: {},
    snackbar: null,
  } as never);
});

// --- 1. default first row ---------------------------------------------
// The FEED 1 → "Forage" auto-default was removed in commit 614bcf9
// ("Auto-default-to-Forage on FEED 1 removed by request"); CLAUDE.md §6 now
// says so. No row auto-selects a feed type.
describe("default first row (no auto-selected feed type)", () => {
  it("index 0 with empty feed_type_name does NOT auto-select Forage", async () => {
    const onUpdate = vi.fn();
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    render(
      <FeedRow
        item={makeItem()}
        index={0}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await screen.findByText("Forage");
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ feed_type_name: "Forage" })
    );
  });
});

// --- 2. feedTypeLocked prop --------------------------------------------
describe("feedTypeLocked prop", () => {
  it("disables every Feed Type radio and blocks onUpdate when clicked", async () => {
    const onUpdate = vi.fn();
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    render(
      <FeedRow
        item={makeItem({ feed_type_id: 1, feed_type_name: "Forage" })}
        index={0}
        showQuantity={false}
        feedTypeLocked
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    const concentrateBtn = await screen.findByRole("button", { name: "Concentrate" });
    const forageBtn = screen.getByRole("button", { name: "Forage" });

    expect(concentrateBtn).toBeDisabled();
    expect(forageBtn).toBeDisabled();

    // Mount settles with its own (harmless) cascade-driven onUpdate calls
    // for the empty category/sub-category fields — clear those before
    // isolating the click-specific assertion below.
    onUpdate.mockClear();
    fireEvent.click(concentrateBtn);
    expect(onUpdate).not.toHaveBeenCalled();
  });
});

// --- 3. cascade fetch order ---------------------------------------------
describe("cascade fetch order", () => {
  it("fetches categories only after feed_type_name is set, sub-categories only once both type+category are set", async () => {
    const onUpdate = vi.fn();
    const { rerender } = render(
      <FeedRow
        item={makeItem()}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedTypes).toHaveBeenCalledTimes(1));
    expect(getFeedCategories).not.toHaveBeenCalled();
    expect(getFeedSubCategories).not.toHaveBeenCalled();

    getFeedCategories.mockResolvedValueOnce({ data: ["Cat1", "Cat2"] });
    rerender(
      <FeedRow
        item={makeItem({ feed_type_name: "Concentrate" })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedCategories).toHaveBeenCalledWith("Concentrate", "1", "u-1"));
    expect(getFeedSubCategories).not.toHaveBeenCalled();

    getFeedSubCategories.mockResolvedValueOnce({ data: { standard_feeds: [], custom_feeds: [] } });
    rerender(
      <FeedRow
        item={makeItem({ feed_type_name: "Concentrate", category_name: "Cat1" })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedSubCategories).toHaveBeenCalledTimes(1));
    expect(getFeedSubCategories).toHaveBeenCalledWith("Concentrate", "Cat1", "1", "u-1");
  });
});

// --- 4. cascade-reset rule (§10.10) --------------------------------------
describe("cascade-reset rule (§10.10)", () => {
  it("preserves a restored category_name that IS present in the freshly fetched list", async () => {
    const onUpdate = vi.fn();
    getFeedCategories.mockResolvedValueOnce({
      data: [
        { category_name: "Preserved", display_category: "Preserved" },
        { category_name: "Other", display_category: "Other" },
      ],
    });
    render(
      <FeedRow
        item={makeItem({
          feed_type_name: "Concentrate",
          category_id: 1,
          category_name: "Preserved",
        })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedCategories).toHaveBeenCalled());
    // The stored name is kept, and an id saved by an older build (a list
    // position) is re-synced to the stable, name-derived id (audit B-24).
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledWith("row-1", { category_id: taxonomyId("Preserved") })
    );
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ category_name: "" })
    );
  });

  it("clears a restored category_name that is NOT present in the freshly fetched list (no feed_uuid to lean on)", async () => {
    const onUpdate = vi.fn();
    getFeedCategories.mockResolvedValueOnce({
      data: [{ category_name: "Other", display_category: "Other" }],
    });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Concentrate", category_name: "Ghost", feed_uuid: null })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() =>
      expect(onUpdate).toHaveBeenCalledWith("row-1", {
        category_id: null,
        category_name: "",
        sub_category_id: null,
        sub_category_name: "",
        feed_uuid: null,
      })
    );
  });
});

// --- 5. delete button visibility ----------------------------------------
describe("delete button visibility", () => {
  it("is NOT rendered for index 0", async () => {
    render(
      <FeedRow
        item={makeItem()}
        index={0}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    expect(screen.queryByRole("button", { name: "Remove feed" })).not.toBeInTheDocument();
    // Let the (harmless) cascade effects settle before the test unmounts,
    // so their state updates land inside act() rather than after.
    await waitFor(() => expect(getFeedTypes).toHaveBeenCalledTimes(1));
  });

  it("is rendered and calls onDelete for index > 0", async () => {
    const onDelete = vi.fn();
    render(
      <FeedRow
        item={makeItem()}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={onDelete}
      />
    );
    const btn = screen.getByRole("button", { name: "Remove feed" });
    fireEvent.click(btn);
    expect(onDelete).toHaveBeenCalledWith("row-1");
    await waitFor(() => expect(getFeedTypes).toHaveBeenCalledTimes(1));
  });
});

// --- 6 & 7. Edit dialog insert / update paths ----------------------------
describe("edit dialog — insert path (§10.8 regression guard)", () => {
  it("calls insertCustomFeed and the new feed becomes the SELECTED option, not a placeholder fallback", async () => {
    const initialItem = makeItem({
      feed_type_name: "Concentrate",
      category_id: 1,
      category_name: "Grain",
      feed_uuid: "old-uuid",
      sub_category_id: 1,
      sub_category_name: "Old Feed",
    });
    getFeedTypes.mockResolvedValueOnce({
      data: [{ type_name: "Concentrate", display_type: "Concentrate" }],
    });
    getFeedCategories.mockResolvedValueOnce({
      data: [{ category_name: "Grain", display_category: "Grain" }],
    });
    getFeedSubCategories.mockResolvedValueOnce({
      data: { standard_feeds: [{ feed_id: "old-uuid", fd_name: "Old Feed" }], custom_feeds: [] },
    });
    checkInsertOrUpdate.mockResolvedValueOnce({
      data: { insert_feed: true, feed_details: { feed_name: "Old Feed" } },
    });
    insertCustomFeed.mockResolvedValueOnce({
      data: { success: true, feed_id: "brand-new-uuid", fd_name: "Aiyappa-NewCustomFeed" },
    });

    let latest = initialItem;
    function Wrapper() {
      const [item, setItem] = useState(initialItem);
      latest = item;
      return (
        <FeedRow
          item={item}
          index={1}
          showQuantity={false}
          onUpdate={(_id, updates) => setItem((p) => ({ ...p, ...updates }))}
          onDelete={() => {}}
        />
      );
    }
    const { container } = render(<Wrapper />);

    // Row is fully hydrated (Feed dropdown shows the existing selection).
    await screen.findByRole("button", { name: "Old Feed" });

    fireEvent.click(screen.getByRole("button", { name: "Edit feed nutritional values" }));
    await screen.findByText("Add Custom Feed");

    const nameInput = container.querySelector('input[type="text"]') as HTMLInputElement;
    expect(nameInput).not.toBeDisabled();
    fireEvent.change(nameInput, { target: { value: "NewCustomFeed" } });

    fireEvent.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() => expect(insertCustomFeed).toHaveBeenCalledTimes(1));
    const body = insertCustomFeed.mock.calls[0][0];
    expect(body.feed_insert).toBe(true);
    expect(body.feed_details.feed_name).toBe("Aiyappa-NewCustomFeed");

    // The exact §10.8 regression: after insert, the new feed_uuid must be
    // selectable immediately — no fallback to "Select feed".
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "Aiyappa-NewCustomFeed" })).toBeInTheDocument();
    });
    expect(screen.queryByText("Select feed")).not.toBeInTheDocument();
    // N2: the card is bound to the copy, so the next run uses the edited values.
    expect(latest.feed_uuid).toBe("brand-new-uuid");
    expect(useStore.getState().snackbar).toMatchObject({
      message: "Custom feed saved",
      type: "success",
    });
  });

  it("says so when the save returns no feed id, and keeps the original feed (N2)", async () => {
    const initialItem = makeItem({
      feed_type_name: "Concentrate",
      category_id: 1,
      category_name: "Grain",
      feed_uuid: "old-uuid",
      sub_category_id: 1,
      sub_category_name: "Old Feed",
    });
    getFeedTypes.mockResolvedValueOnce({
      data: [{ type_name: "Concentrate", display_type: "Concentrate" }],
    });
    getFeedCategories.mockResolvedValueOnce({
      data: [{ category_name: "Grain", display_category: "Grain" }],
    });
    getFeedSubCategories.mockResolvedValueOnce({
      data: { standard_feeds: [{ feed_id: "old-uuid", fd_name: "Old Feed" }], custom_feeds: [] },
    });
    checkInsertOrUpdate.mockResolvedValueOnce({
      data: { insert_feed: true, feed_details: { feed_name: "Old Feed" } },
    });
    insertCustomFeed.mockResolvedValueOnce({ data: { success: true } });
    const onUpdate = vi.fn();
    const { container } = render(
      <FeedRow
        item={initialItem}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={() => {}}
      />
    );
    await screen.findByRole("button", { name: "Old Feed" });
    fireEvent.click(screen.getByRole("button", { name: "Edit feed nutritional values" }));
    await screen.findByText("Add Custom Feed");
    const nameInput = container.querySelector('input[type="text"]') as HTMLInputElement;
    fireEvent.change(nameInput, { target: { value: "NewCustomFeed" } });
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() =>
      expect(useStore.getState().snackbar).toMatchObject({
        message: "Saved, but the copy could not be selected. Pick it from the feed list.",
        type: "error",
      })
    );
    expect(onUpdate).not.toHaveBeenCalledWith(
      initialItem.id,
      expect.objectContaining({ feed_uuid: expect.anything() })
    );
  });
});

describe("edit dialog — update path", () => {
  it("calls updateCustomFeed; Feed Name input is disabled so the stored name survives unchanged", async () => {
    const initialItem = makeItem({
      feed_type_name: "Forage",
      category_id: 1,
      category_name: "Green Fodder",
      feed_uuid: "existing-uuid",
      sub_category_id: 1,
      sub_category_name: "John-MyFeed",
    });
    getFeedTypes.mockResolvedValueOnce({ data: [{ type_name: "Forage", display_type: "Forage" }] });
    getFeedCategories.mockResolvedValueOnce({
      data: [{ category_name: "Green Fodder", display_category: "Green Fodder" }],
    });
    getFeedSubCategories.mockResolvedValueOnce({
      data: {
        standard_feeds: [],
        custom_feeds: [{ feed_id: "existing-uuid", fd_name: "John-MyFeed" }],
      },
    });
    checkInsertOrUpdate.mockResolvedValueOnce({
      data: { insert_feed: false, feed_details: { feed_name: "John-MyFeed" } },
    });
    updateCustomFeed.mockResolvedValueOnce({ data: {} });

    function Wrapper() {
      const [item, setItem] = useState(initialItem);
      return (
        <FeedRow
          item={item}
          index={1}
          showQuantity={false}
          onUpdate={(_id, updates) => setItem((p) => ({ ...p, ...updates }))}
          onDelete={() => {}}
        />
      );
    }
    const { container } = render(<Wrapper />);
    await screen.findByRole("button", { name: "John-MyFeed" });

    fireEvent.click(screen.getByRole("button", { name: "Edit feed nutritional values" }));
    await screen.findByText("Edit Nutritional Information");

    // The title shows before the dialog has the check-insert answer that fills
    // and locks the name field; under a loaded CI run reading it at once raced.
    const nameInput = await waitFor(() => {
      const input = container.querySelector('input[type="text"]') as HTMLInputElement | null;
      expect(input?.value).toBe("John-MyFeed");
      return input as HTMLInputElement;
    });
    // Current code disables the name field whenever editIsInsert is false
    // (disabled={!editIsInsert}) — the user cannot actually rename a feed
    // from the update path via this UI. See final report: this contradicts
    // CLAUDE.md §6's "if the feed name changed, also patch..." framing.
    expect(nameInput).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() => expect(updateCustomFeed).toHaveBeenCalledTimes(1));
    const body = updateCustomFeed.mock.calls[0][0];
    expect(body.feed_id).toBe("existing-uuid");
    expect(body.feed_insert).toBe(false);
    expect(body.feed_details.feed_name).toBe("John-MyFeed");

    await waitFor(() =>
      expect(screen.queryByText("Edit Nutritional Information")).not.toBeInTheDocument()
    );
    expect(screen.getByRole("button", { name: "John-MyFeed" })).toBeInTheDocument();
  });
});

// --- 8. Feed-name prefix logic (N22) ---------------------------------------
// The user's own feed keeps its stored name on every edit; only a copy of a
// library feed gets the "<first name>-" prefix.
async function saveOwnFeedEdit(storedName: string) {
  const item = makeItem({
    feed_type_name: "Forage",
    category_name: "Green Fodder",
    feed_uuid: "u1",
    sub_category_name: storedName,
  });
  checkInsertOrUpdate.mockResolvedValueOnce({ data: { action: "update", feed_id: "u1" } });
  // Name prefills from getFeedDetails (fd_name), not the check response.
  getFeedDetails.mockResolvedValueOnce({ data: { fd_name: storedName, fd_cp: 30 } });
  const { container } = render(
    <FeedRow item={item} index={1} showQuantity={false} onUpdate={vi.fn()} onDelete={vi.fn()} />
  );
  // Edit is disabled while the row's own cascade is still resolving
  // (rowLoading) — wait for it to settle before interacting.
  await waitFor(() =>
    expect(screen.getByRole("button", { name: "Edit feed nutritional values" })).not.toBeDisabled()
  );
  fireEvent.click(screen.getByRole("button", { name: "Edit feed nutritional values" }));
  await screen.findByText("Edit Nutritional Information");
  const nameInput = await waitFor(() => {
    const input = container.querySelector('input[type="text"]') as HTMLInputElement | null;
    expect(input?.value).toBe(storedName);
    return input as HTMLInputElement;
  });
  expect(nameInput).toBeDisabled();
  // No prefix chip in front of the user's own feed.
  expect(screen.queryByText("Aiyappa-")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Submit" }));
  await waitFor(() => expect(updateCustomFeed).toHaveBeenCalledTimes(1));
  return updateCustomFeed.mock.calls[0][0].feed_details.feed_name as string;
}

describe("edit dialog — feed name prefix logic (N22)", () => {
  it.each([
    ["a prefixed name", "Aiyappa-Protein cake"],
    ["a name with several dashes", "John-MyFeed-Extra"],
    ["an older name without a dash", "PlainName"],
    ["an older name with ' - '", "Maize - local"],
  ])("an edit of %s keeps the stored name", async (_case, storedName) => {
    expect(await saveOwnFeedEdit(storedName)).toBe(storedName);
  });

  it("a copy of a library feed is saved under the user's prefix", async () => {
    const item = makeItem({
      feed_type_name: "Concentrate",
      category_name: "Grain",
      feed_uuid: "lib-uuid",
      sub_category_name: "Wheat - Bran",
    });
    checkInsertOrUpdate.mockResolvedValueOnce({ data: { action: "insert", feed_id: "lib-uuid" } });
    getFeedDetails.mockResolvedValueOnce({ data: { fd_name: "Wheat - Bran" } });
    insertCustomFeed.mockResolvedValueOnce({ data: { success: true, feed_id: "copy-uuid" } });
    render(
      <FeedRow item={item} index={1} showQuantity={false} onUpdate={vi.fn()} onDelete={vi.fn()} />
    );
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Edit feed nutritional values" })
      ).not.toBeDisabled()
    );
    fireEvent.click(screen.getByRole("button", { name: "Edit feed nutritional values" }));
    await screen.findByText("Add Custom Feed");
    // seeded user.name = "Aiyappa Test" -> first word + "-"
    expect(await screen.findByText("Aiyappa-")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(insertCustomFeed).toHaveBeenCalledTimes(1));
    expect(insertCustomFeed.mock.calls[0][0].feed_details.feed_name).toBe("Aiyappa-Wheat - Bran");
  });
});

// --- 9. Nutrient field layout by category ---------------------------------
describe("edit dialog — nutrient field layout by category", () => {
  const cases: Array<[string, number, boolean]> = [
    ["Additive", 13, true],
    ["Mineral", 4, false],
    ["Minerals", 4, false],
    ["Roughage", 12, false],
  ];

  it.each(cases)(
    "category=%s renders %i nutrient fields (NPN present=%s)",
    async (category, count, hasNpn) => {
      const item = makeItem({ feed_type_name: "Forage", category_name: category, feed_uuid: "u1" });
      checkInsertOrUpdate.mockResolvedValueOnce({
        data: { insert_feed: false, feed_details: { feed_name: "SomeFeed" } },
      });
      const { container } = render(
        <FeedRow item={item} index={1} showQuantity={false} onUpdate={vi.fn()} onDelete={vi.fn()} />
      );
      await waitFor(() =>
        expect(
          screen.getByRole("button", { name: "Edit feed nutritional values" })
        ).not.toBeDisabled()
      );
      fireEvent.click(screen.getByRole("button", { name: "Edit feed nutritional values" }));
      await screen.findByText("Edit Nutritional Information");

      // The field grid renders once the edit check has answered.
      await waitFor(() =>
        expect(container.querySelector(".grid.grid-cols-2.gap-3.mb-5")).not.toBeNull()
      );
      const grid = container.querySelector(".grid.grid-cols-2.gap-3.mb-5") as HTMLElement;
      expect(grid.querySelectorAll("input")).toHaveLength(count);

      if (hasNpn) {
        expect(within(grid).getByText("NPN")).toBeInTheDocument();
      } else {
        expect(within(grid).queryByText("NPN")).not.toBeInTheDocument();
      }
    }
  );
});

// --- 10. Bare single-object response handling ------------------------------
// Some backend responses come back as a single bare object instead of a
// 1-item array when exactly one result matches (a common REST quirk).
// Regression coverage for the "for few category even though data present
// empty shown" report — the extractors must wrap a bare object rather than
// silently producing an empty option list.
describe("bare single-object cascade responses (singleton REST quirk)", () => {
  it("wraps a bare feed-type object instead of showing an empty list", async () => {
    getFeedTypes.mockResolvedValueOnce({ data: { type_name: "Forage" } });
    render(
      <FeedRow
        item={makeItem()}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await screen.findByText("Forage");
  });

  it("wraps a bare category object instead of showing an empty dropdown", async () => {
    getFeedCategories.mockResolvedValueOnce({ data: { category_name: "Mineral" } });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage" })}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedCategories).toHaveBeenCalled());
    // Open the Category CustomSelect popup and confirm the singleton
    // category made it into the options list instead of being dropped.
    fireEvent.click(await screen.findByRole("button", { name: "Select" }));
    expect(await screen.findByText("Mineral")).toBeInTheDocument();
  });

  it("wraps a bare sub-category (feed) object instead of showing an empty Feed dropdown", async () => {
    getFeedSubCategories.mockResolvedValueOnce({ data: { feed_id: "u9", fd_name: "Solo Feed" } });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage", category_name: "Green Fodder" })}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedSubCategories).toHaveBeenCalled());
  });
});

// --- 11. Parse-error isolation ----------------------------------------------
// If the cascade's success handler throws while parsing an unexpected shape,
// that must NOT surface the "Could not load X" toast — the request itself
// succeeded, so showing a load-failure message is misleading. Regression
// coverage for the "even though api success it shows snackbar could not
// load data" report.
describe("parse-error isolation (success handler throws ≠ load failure)", () => {
  it("a malformed feed-types response does not show the 'Could not load feed types' toast", async () => {
    // Array.isArray(null) is false and none of the wrapper-object checks
    // match null, but a hostile shape reaching into extractOptions'
    // .map/.filter chain differently could still throw — simulate that by
    // returning a value whose `feed_types` getter throws mid-access.
    const hostile = {
      get feed_types() {
        throw new Error("boom");
      },
    };
    getFeedTypes.mockResolvedValueOnce({ data: hostile });
    render(
      <FeedRow
        item={makeItem()}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedTypes).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(useStore.getState().snackbar).toBeNull();
  });

  it("a malformed categories response does not show the 'Could not load categories' toast", async () => {
    const hostile = {
      get categories() {
        throw new Error("boom");
      },
    };
    getFeedCategories.mockResolvedValueOnce({ data: hostile });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage" })}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedCategories).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(useStore.getState().snackbar).toBeNull();
  });

  it("a malformed sub-categories response does not show the 'Could not load sub-categories' toast", async () => {
    const hostile = {
      get standard_feeds() {
        throw new Error("boom");
      },
    };
    getFeedSubCategories.mockResolvedValueOnce({ data: hostile });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage", category_name: "Green Fodder" })}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedSubCategories).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 0));
    expect(useStore.getState().snackbar).toBeNull();
  });

  it("a genuine network failure on feed types (no stored value) still shows the toast", async () => {
    getFeedTypes.mockRejectedValueOnce(new Error("Network Error"));
    render(
      <FeedRow
        item={makeItem()}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => {
      expect(useStore.getState().snackbar?.message).toBe("Could not load feed types");
    });
  });
});

// --- 12. Loading shimmer on the real elements, not a separate skeleton ----
// Matches the cattle-info page's pattern: while a cascade is in flight,
// the SAME field markup (radio grid / FieldBox+CustomSelect) renders,
// just shimmering and non-interactive, instead of being swapped for a
// bare placeholder div — so there's no layout drift once data arrives.
describe("loading shimmer uses the real elements (not a separate skeleton div)", () => {
  it("Feed Type: shows a 3-radio shimmer placeholder (same grid) while loadingTypes, then the real Forage/Concentrate/Complete diet radios", async () => {
    let resolveTypes!: (v: { data: string[] }) => void;
    getFeedTypes.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveTypes = resolve;
      })
    );
    const { container } = render(
      <FeedRow
        item={makeItem()}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );

    expect(screen.queryByText("Forage")).not.toBeInTheDocument();
    const grid = container.querySelector<HTMLElement>(".grid.gap-3.ml-1");
    expect(grid).not.toBeNull();
    expect(grid!.querySelectorAll(".shimmer").length).toBe(3);

    resolveTypes({ data: ["Forage", "Concentrate", "Complete diet"] });
    await screen.findByText("Forage");
    expect(screen.getByText("Concentrate")).toBeInTheDocument();
    expect(screen.getByText("Complete diet")).toBeInTheDocument();
    // All three sit in one row, one column each.
    const loaded = container.querySelector<HTMLElement>(".grid.gap-3.ml-1");
    expect(loaded!.style.gridTemplateColumns).toBe("repeat(3, auto)");
    expect(container.querySelectorAll(".grid.gap-3.ml-1 .shimmer").length).toBe(0);
  });

  it("Feed Category: shimmers the same FieldBox+CustomSelect in place while loadingCats, then shows the real dropdown", async () => {
    let resolveCats!: (v: { data: { category_name: string; display_category: string }[] }) => void;
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage"] });
    getFeedCategories.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveCats = resolve;
      })
    );
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage" })}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedCategories).toHaveBeenCalled());

    // Label cutout is hidden while shimmering (see FieldBox), but the
    // trigger button (real CustomSelect) is present, disabled.
    const triggers = screen
      .getAllByRole("button")
      .filter((b) => b.className.includes("w-full flex items-center justify-between"));
    expect(triggers.length).toBeGreaterThan(0);
    triggers.forEach((t) => expect(t).toBeDisabled());

    resolveCats({ data: [{ category_name: "Green Fodder", display_category: "Green Fodder" }] });
    await screen.findByText("Feed Category");
    fireEvent.click(screen.getByRole("button", { name: "Select" }));
    expect(await screen.findByText("Green Fodder")).toBeInTheDocument();
  });

  // Regression coverage: Price/Quantity/Cost/inclusion-limits/Edit are
  // only gated on item.feed_uuid, not on the cascade — so a RESTORED
  // row (simulation history) that already has real values in all of
  // these would show them immediately while Type/Category/Feed were
  // still shimmering next to them. rowLoading now covers the whole row.
  it("a restored row with real Price/Quantity/inclusion-limits values shimmers ALL of them while its cascade re-verifies, not just Type/Category/Feed", async () => {
    let resolveSubs!: (v: { data: { standard_feeds: unknown[]; custom_feeds: unknown[] } }) => void;
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage"] });
    getFeedCategories.mockResolvedValueOnce({
      data: [{ category_name: "Green Fodder", display_category: "Green Fodder" }],
    });
    getFeedSubCategories.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveSubs = resolve;
      })
    );

    const restoredItem = makeItem({
      feed_type_name: "Forage",
      category_id: 1,
      category_name: "Green Fodder",
      feed_uuid: "restored-uuid",
      sub_category_name: "Restored Feed",
      price_per_kg: 12.5,
      quantity_kg: 3,
      inclusion_limits_enabled: true,
      min_kg_per_day: 1,
      max_kg_per_day: 5,
    });
    const { container } = render(
      <FeedRow item={restoredItem} index={1} showQuantity onUpdate={vi.fn()} onDelete={vi.fn()} />
    );
    await waitFor(() => expect(getFeedSubCategories).toHaveBeenCalled());

    // While the sub-categories cascade is still in flight: Price,
    // Quantity, Cost, Min/Max, the inclusion-limits toggle, and the
    // Edit button are all disabled/shimmering — not showing their real
    // restored values as if the row were fully settled.
    const priceInput = screen.getByDisplayValue("12.5") as HTMLInputElement;
    expect(priceInput).toBeDisabled();
    const quantityInput = screen.getByDisplayValue("3") as HTMLInputElement;
    expect(quantityInput).toBeDisabled();
    const minInput = screen.getByDisplayValue("1") as HTMLInputElement;
    expect(minInput).toBeDisabled();
    const maxInput = screen.getByDisplayValue("5") as HTMLInputElement;
    expect(maxInput).toBeDisabled();
    const inclusionCheckbox = container.querySelector('input[type="checkbox"]') as HTMLInputElement;
    expect(inclusionCheckbox).toBeDisabled();
    expect(screen.getByRole("button", { name: "Edit feed nutritional values" })).toBeDisabled();
    expect(container.querySelectorAll(".shimmer").length).toBeGreaterThan(3);

    resolveSubs({
      data: {
        standard_feeds: [{ feed_id: "restored-uuid", fd_name: "Restored Feed" }],
        custom_feeds: [],
      },
    });

    await waitFor(() => expect(priceInput).not.toBeDisabled());
    expect(quantityInput).not.toBeDisabled();
    expect(minInput).not.toBeDisabled();
    expect(maxInput).not.toBeDisabled();
    expect(inclusionCheckbox).not.toBeDisabled();
    expect(screen.getByRole("button", { name: "Edit feed nutritional values" })).not.toBeDisabled();
  });
});

// --- UI-label i18n — per-simulation language override -------------------
//
// FeedRow resolves display language from cattleInfo.simulation_language
// (COMMITTED store value) ahead of user.preferred_language — the exact
// same priority chain feed-data i18n's langProvider already uses (see
// src/lib/store.ts). This is distinct from cattle-info/page.tsx, which
// resolves against a live form-pending value instead.
describe("UI-label i18n — simulation_language override", () => {
  it("renders literal UI chrome (FEED N header, Feed Type label) in Hindi when cattleInfo.simulation_language is 'hi', even though user.preferred_language stays 'en'", async () => {
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    useStore.setState({
      cattleInfo: { simulation_language: "hi" } as never,
      user: seedUser({ preferred_language: "en" }),
    });
    render(
      <FeedRow
        item={makeItem()}
        index={0}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    // "FEED ${N}" -> "FEED 1" is a literal-placeholder key with no Hindi
    // digit substitution — the dictionary keeps "FEED" as-is per the
    // sheet (loanword), so we assert on a translated label instead that
    // has an unambiguous Hindi rendering.
    await screen.findByText("आहार प्रकार"); // "Feed Type"
    expect(screen.queryByText("Feed Type")).not.toBeInTheDocument();
  });

  it("falls back to user.preferred_language when cattleInfo has no simulation_language override", async () => {
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    useStore.setState({
      cattleInfo: { simulation_language: null } as never,
      user: seedUser({ preferred_language: "hi" }),
    });
    render(
      <FeedRow
        item={makeItem()}
        index={0}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await screen.findByText("आहार प्रकार"); // "Feed Type"
  });

  it("the inclusion-limits toggle label translates to Hindi", async () => {
    getFeedTypes.mockResolvedValueOnce({ data: [] });
    useStore.setState({
      cattleInfo: { simulation_language: "hi" } as never,
      user: seedUser({ preferred_language: "en" }),
    });
    render(
      <FeedRow
        item={makeItem({ feed_uuid: "uuid-1" })}
        index={0}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await screen.findByText("समावेशन सीमाएं सेट करें"); // "Set inclusion limits"
  });
});

// --- stale non-English identity (historical ?lang= bug) --------------
// A row saved while an earlier build briefly sent ?lang= to
// unique-feed-type/unique-feed-category has the TRANSLATED string baked
// in as feed_type_name/category_name instead of the English identity.
// getFeedTypes/getFeedCategories are English-only now, so that value
// never matches — these tests lock in "clear and let the user re-pick"
// (not "render the foreign-script string forever") for any language,
// not just the one static Forage/Roughage alias table covers.
describe("stale non-ASCII feed_type_name / category_name self-heal", () => {
  it("clears a corrupted Hindi feed_type_name that isn't a Forage/Roughage alias (e.g. stale 'Concentrate')", async () => {
    const onUpdate = vi.fn();
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    render(
      <FeedRow
        item={makeItem({
          feed_type_id: 2,
          feed_type_name: "सांद्र आहार (दाना)",
          category_name: "Grain",
        })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalledWith(
        "row-1",
        expect.objectContaining({ feed_type_name: "", category_name: "", feed_uuid: null })
      );
    });
  });

  it("still recognises a stale Hindi Forage value via the static alias table (does not clear it)", async () => {
    const onUpdate = vi.fn();
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "चारा" })}
        index={0}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalledWith("row-1", { feed_type_name: "Forage" });
    });
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ feed_type_name: "" })
    );
  });

  it("clears a corrupted non-ASCII category_name that doesn't match the freshly fetched English categories", async () => {
    const onUpdate = vi.fn();
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    getFeedCategories.mockResolvedValueOnce({ data: ["Grain", "By-Product/Other"] });
    render(
      <FeedRow
        item={makeItem({
          feed_type_name: "Concentrate",
          category_id: 3,
          category_name: "घास/फलीदार (दलहनी) चारा",
          feed_uuid: "uuid-stale",
        })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => {
      expect(onUpdate).toHaveBeenCalledWith(
        "row-1",
        expect.objectContaining({ category_name: "", sub_category_name: "", feed_uuid: null })
      );
    });
  });

  it("leaves a legitimate ASCII category unmatched-but-preserved (still injects verbatim, not cleared)", async () => {
    const onUpdate = vi.fn();
    getFeedTypes.mockResolvedValueOnce({ data: ["Forage", "Concentrate"] });
    getFeedCategories.mockResolvedValueOnce({ data: ["Grain"] });
    render(
      <FeedRow
        item={makeItem({
          feed_type_name: "Concentrate",
          category_id: 9,
          category_name: "Legacy Category",
          feed_uuid: "uuid-legacy",
        })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
      />
    );
    await screen.findByText("Legacy Category");
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ category_name: "" })
    );
  });
});

describe("feed swap resets the old feed's values (audit B-12)", () => {
  const props = (item: FeedItem, onUpdate: (id: string, updates: Partial<FeedItem>) => void) => ({
    item,
    index: 0,
    showQuantity: true,
    onUpdate,
    onDelete: vi.fn(),
  });

  it("clears price, quantity and bounds when one feed is swapped for another", () => {
    const onUpdate = vi.fn();
    const first = makeItem({
      feed_uuid: "feed-a",
      price_per_kg: 12,
      quantity_kg: 3,
      inclusion_limits_enabled: true,
      max_kg_per_day: 2,
    });
    const { rerender } = render(<FeedRow {...props(first, onUpdate)} />);
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ price_per_kg: null })
    );
    rerender(<FeedRow {...props({ ...first, feed_uuid: "feed-b" }, onUpdate)} />);
    expect(onUpdate).toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({
        price_per_kg: null,
        quantity_kg: null,
        inclusion_limits_enabled: false,
        max_kg_per_day: null,
      })
    );
  });

  it("keeps a typed price when the first feed is picked", () => {
    const onUpdate = vi.fn();
    const empty = makeItem({ price_per_kg: 12 });
    const { rerender } = render(<FeedRow {...props(empty, onUpdate)} />);
    rerender(<FeedRow {...props({ ...empty, feed_uuid: "feed-a" }, onUpdate)} />);
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ price_per_kg: null })
    );
  });
});

describe("loading state without user fields (audit B-03)", () => {
  it("reports 'not loading' instead of loading forever when the user has no country", async () => {
    useStore.setState({ user: seedUser({ country_id: "" }) } as never);
    const onCascadeLoading = vi.fn();
    render(
      <FeedRow
        item={makeItem()}
        index={0}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
        onCascadeLoading={onCascadeLoading}
      />
    );
    await waitFor(() => expect(onCascadeLoading).toHaveBeenLastCalledWith("row-1", false));
    expect(getFeedTypes).not.toHaveBeenCalled();
  });
});

describe("stable taxonomy ids (audit B-24)", () => {
  it("are derived from the English name, so reordering can't change them", () => {
    expect(taxonomyId("Forage")).toBe(taxonomyId("Forage"));
    expect(taxonomyId("Forage")).not.toBe(taxonomyId("Concentrate"));
    expect(taxonomyId("Forage")).toBeGreaterThan(0);
  });
});

describe("free feed — price 0 (F36 / W1)", () => {
  // No country → the cascade stays idle, so only the price decides whether
  // Quantity is open.
  const renderEval = (price_per_kg: number | null) => {
    useStore.setState({ user: seedUser({ country_id: "" }) } as never);
    render(
      <FeedRow
        item={makeItem({ feed_uuid: "f-1", price_per_kg, quantity_kg: 4 })}
        index={0}
        showQuantity
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
  };

  it("a price of 0 unlocks Quantity and costs 0", async () => {
    renderEval(0);
    await waitFor(() => expect(screen.getByLabelText("Quantity")).not.toBeDisabled());
    // No currency prop here, so the row shows its default "$" suffix.
    expect(screen.getByLabelText("Cost")).toHaveValue("0 $");
  });

  it("no price keeps Quantity locked", async () => {
    renderEval(null);
    await waitFor(() => expect(screen.getByLabelText("Quantity")).toBeDisabled());
  });
});

describe("simulation country (N5)", () => {
  it("fetches the cascade for the Cattle Info country, not the profile's", async () => {
    useStore.setState({ cattleInfo: { country: "Ethiopia", country_id: "9" } } as never);
    getFeedCategories.mockResolvedValueOnce({ data: ["Cat1"] });
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage", category_name: "Cat1" })}
        index={1}
        showQuantity={false}
        onUpdate={vi.fn()}
        onDelete={vi.fn()}
      />
    );
    await waitFor(() => expect(getFeedTypes).toHaveBeenCalledWith("9", "u-1"));
    await waitFor(() => expect(getFeedCategories).toHaveBeenCalledWith("Forage", "9", "u-1"));
    await waitFor(() =>
      expect(getFeedSubCategories).toHaveBeenCalledWith("Forage", "Cat1", "9", "u-1")
    );
  });
});

describe("one feed per card", () => {
  async function renderPicker(isFeedTaken: (feedUuid: string, rowId: string) => boolean) {
    getFeedTypes.mockResolvedValueOnce({ data: [{ type_name: "Forage", display_type: "Forage" }] });
    getFeedCategories.mockResolvedValueOnce({
      data: [{ category_name: "Grass", display_category: "Grass" }],
    });
    getFeedSubCategories.mockResolvedValueOnce({
      data: {
        standard_feeds: [
          { feed_id: "napier", fd_name: "Napier" },
          { feed_id: "maize", fd_name: "Maize" },
        ],
        custom_feeds: [],
      },
    });
    const onUpdate = vi.fn();
    render(
      <FeedRow
        item={makeItem({ feed_type_name: "Forage", category_name: "Grass" })}
        index={1}
        showQuantity={false}
        onUpdate={onUpdate}
        onDelete={vi.fn()}
        isFeedTaken={isFeedTaken}
      />
    );
    await waitFor(() => expect(getFeedSubCategories).toHaveBeenCalled());
    fireEvent.click(await screen.findByRole("button", { name: "Select feed" }));
    fireEvent.click(await screen.findByRole("option", { name: "Napier" }));
    return onUpdate;
  }

  it("refuses a feed another card already holds and says so", async () => {
    const isFeedTaken = vi.fn((uuid: string) => uuid === "napier");
    const onUpdate = await renderPicker(isFeedTaken);
    expect(isFeedTaken).toHaveBeenCalledWith("napier", "row-1");
    expect(onUpdate).not.toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ feed_uuid: "napier" })
    );
    expect(useStore.getState().snackbar).toMatchObject({
      message: "Already this feed is selected",
      type: "error",
    });
  });

  it("takes a feed no other card holds", async () => {
    const onUpdate = await renderPicker(() => false);
    expect(onUpdate).toHaveBeenCalledWith(
      "row-1",
      expect.objectContaining({ feed_uuid: "napier" })
    );
    expect(useStore.getState().snackbar).toBeNull();
  });
});
