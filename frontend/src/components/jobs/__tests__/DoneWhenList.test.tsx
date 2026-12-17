import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { formatDoneWhenLine, parseDoneWhenLines } from "@/lib/doneWhen";
import type { DoneWhen } from "@/lib/types/jobs";
import { DoneWhenList } from "../DoneWhenList";

const LIST: DoneWhen = {
  items: [
    { id: "d1", done: "The boot failure's cause is logged in full", shown_by: "a test with a bad config" },
    { id: "d2", done: "The cause is written down", shown_by: "a PR section" },
  ],
  out_of_scope: ["Deploy tooling"],
  source: "triage",
  edited_by: null,
  edited_at: null,
  report: {
    items: [
      { id: "d1", met: true, evidence: "test_bad_config passes" },
      { id: "d2", met: false, evidence: "not reported" },
    ],
    unmet: ["d2"],
    reported: true,
    checked_at: "2026-10-26T03:00:00+00:00",
  },
};

describe("DoneWhenList (done when, spec 2026-10-26)", () => {
  it("lists each condition with how it is shown and whether the run met it", () => {
    render(<DoneWhenList doneWhen={LIST} />);
    const [first, second] = screen.getAllByTestId("done-when-item");
    expect(first).toHaveAttribute("data-met", "true");
    expect(first).toHaveTextContent("The boot failure's cause is logged in full — shown by a test with a bad config");
    expect(first).toHaveTextContent("test_bad_config passes");
    expect(second).toHaveAttribute("data-met", "false");
    expect(within(second).getByLabelText("not met")).toBeInTheDocument();
    expect(screen.getByTestId("job-done-when")).toHaveTextContent("drafted by triage");
    expect(screen.getByText("Out of scope (1)")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("edits the list one line per condition and saves it", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<DoneWhenList doneWhen={LIST} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const conditions = screen.getByLabelText("Done-when conditions");
    expect(conditions).toHaveValue(
      "The boot failure's cause is logged in full — a test with a bad config\nThe cause is written down — a PR section",
    );
    await userEvent.clear(conditions);
    await userEvent.type(conditions, "Only the header row -- the CSV test passes");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({
      items: [{ done: "Only the header row", shown_by: "the CSV test passes" }],
      out_of_scope: ["Deploy tooling"],
    });
    expect(screen.queryByTestId("done-when-editor")).toBeNull();
  });

  it("refuses an empty list and shows nothing for a finished job without one", async () => {
    const onSave = vi.fn();
    const { unmount } = render(<DoneWhenList doneWhen={LIST} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    await userEvent.clear(screen.getByLabelText("Done-when conditions"));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).not.toHaveBeenCalled();
    expect(screen.getByText("Add at least one condition.")).toBeInTheDocument();
    unmount();
    const { container } = render(<DoneWhenList doneWhen={null} />);
    expect(container).toBeEmptyDOMElement();
  });
});

describe("DoneWhenList and the verification run's mark (spec 2026-12-10, 9.3)", () => {
  const MARKED: DoneWhen = {
    ...LIST,
    items: [LIST.items[0], { ...LIST.items[1], checked_by: "verification_run" }],
  };

  it("keeps an item the verification run shows marked through an edit", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<DoneWhenList doneWhen={MARKED} onSave={onSave} />);
    const [first, second] = screen.getAllByTestId("done-when-item");
    expect(second).toHaveTextContent("checked by the verification run");
    expect(first).not.toHaveTextContent("checked by the verification run");
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    expect(screen.getByLabelText("Done-when conditions")).toHaveValue(
      "The boot failure's cause is logged in full — a test with a bad config\n" +
        "The cause is written down — a PR section [verification run]",
    );
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({
      items: [
        { done: "The boot failure's cause is logged in full", shown_by: "a test with a bad config" },
        { done: "The cause is written down", shown_by: "a PR section", checked_by: "verification_run" },
      ],
      out_of_scope: ["Deploy tooling"],
    });
  });

  it("lets a person hand an item to the verification run, or take one back", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<DoneWhenList doneWhen={MARKED} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    const conditions = screen.getByLabelText("Done-when conditions");
    await userEvent.clear(conditions);
    await userEvent.click(conditions);
    await userEvent.paste("The gate passes — bash scripts/gate.sh [verification run]\nThe cause is written down — a PR section");
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({
      items: [
        { done: "The gate passes", shown_by: "bash scripts/gate.sh", checked_by: "verification_run" },
        { done: "The cause is written down", shown_by: "a PR section" },
      ],
      out_of_scope: ["Deploy tooling"],
    });
  });
});

describe("DoneWhenList keeps an item's own words that end like the mark", () => {
  const WORDS: DoneWhen = {
    ...LIST,
    items: [
      { id: "d1", done: "The README lists [verification run]", shown_by: "" },
      { id: "d2", done: "CI is green", shown_by: "the job named [Verification Run]" },
      { id: "d3", done: "Docs name [verification run]", shown_by: "", checked_by: "verification_run" },
    ],
    report: null,
  };

  it("saves untouched items as they are, marked or not", async () => {
    const onSave = vi.fn().mockResolvedValue(undefined);
    render(<DoneWhenList doneWhen={WORDS} onSave={onSave} />);
    await userEvent.click(screen.getByRole("button", { name: "Edit" }));
    await userEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(onSave).toHaveBeenCalledWith({
      items: [
        { done: "The README lists [verification run]", shown_by: "" },
        { done: "CI is green", shown_by: "the job named [Verification Run]" },
        { done: "Docs name [verification run]", shown_by: "", checked_by: "verification_run" },
      ],
      out_of_scope: ["Deploy tooling"],
    });
  });

  it("reads a mark typed after the dash as a condition with no way shown", () => {
    expect(parseDoneWhenLines("The gate passes — [verification run]", "").items).toEqual([
      { done: "The gate passes", shown_by: "", checked_by: "verification_run" },
    ]);
    // Only the dash a typed mark leaves goes: an unmarked line keeps its words as they were.
    expect(parseDoneWhenLines("The gate passes —", "").items).toEqual([{ done: "The gate passes —", shown_by: "" }]);
  });
});

describe("the editor's line keeps an item's own ends, saved once or twice", () => {
  type Saved = { done: string; shown_by: string; checked_by?: "verification_run" };
  const save = (item: Saved): Saved | undefined =>
    parseDoneWhenLines(formatDoneWhenLine({ ...item, checked_by: item.checked_by ?? null }), "").items[0];
  const BY_RUN = { checked_by: "verification_run" as const };
  const cases: [string, Saved][] = [
    ["a marked condition ending in a double dash", { done: "The CLI accepts --", shown_by: "", ...BY_RUN }],
    ["a marked way shown ending in an em dash", { done: "Range is open", shown_by: "2020 —", ...BY_RUN }],
    ["a marked way shown that is a dash", { done: "Gate passes", shown_by: "—", ...BY_RUN }],
    ["a condition ending in a pipe before its way shown", { done: "Output goes to |", shown_by: "the log" }],
    ["a marked condition that starts like a list bullet", { done: "- flags are parsed", shown_by: "", ...BY_RUN }],
    ["a condition with the mark's words after backslashes", { done: "Docs show \\[verification run]", shown_by: "" }],
  ];
  for (const [name, item] of cases) {
    it(`${name}: one save keeps it, and a second agrees`, () => {
      const once = save(item);
      expect(once).toEqual(item);
      expect(once && save(once)).toEqual(once);
    });
  }
});

describe("parseDoneWhenLines", () => {
  it("reads the verification run's mark at a line's end, in any case, and only there", () => {
    expect(parseDoneWhenLines("A — b [verification run]\nC [Verification Run]\n[verification run]\nD [verification run] — e", "")).toEqual({
      items: [
        { done: "A", shown_by: "b", checked_by: "verification_run" },
        { done: "C", shown_by: "", checked_by: "verification_run" },
        { done: "D [verification run]", shown_by: "e" },
      ],
      out_of_scope: [],
    });
  });

  it("splits a condition from how it is shown and drops bullets and blank lines", () => {
    expect(parseDoneWhenLines("- A — b\n\nC | d\nE", "  x\n")).toEqual({
      items: [
        { done: "A", shown_by: "b" },
        { done: "C", shown_by: "d" },
        { done: "E", shown_by: "" },
      ],
      out_of_scope: ["x"],
    });
  });
});
