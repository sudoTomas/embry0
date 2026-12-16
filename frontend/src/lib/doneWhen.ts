import type { DoneWhenEdit, DoneWhenItem } from "@/lib/types/jobs";

/** The separator between a condition and how it is shown, in the editor's lines. */
const SHOWN_SEPARATOR = " — ";

/** What an editor line ends with when the job's verification run shows the item (spec 2026-12-10, 9.3). */
export const RUN_MARK = "[verification run]";

const RUN_MARK_AT_END = /\s*\[verification run\]\s*$/i;

/** An item as one editor line: "condition — how it is shown", then {@link RUN_MARK} when the verification run shows it. */
export function formatDoneWhenLine(item: Pick<DoneWhenItem, "done" | "shown_by" | "checked_by">): string {
  const line = item.shown_by ? `${item.done}${SHOWN_SEPARATOR}${item.shown_by}` : item.done;
  return item.checked_by === "verification_run" ? `${line} ${RUN_MARK}` : line;
}

/**
 * One editor line as a condition and how it is shown: "condition — how", "condition -- how" or "condition | how".
 * A line that ends with {@link RUN_MARK} (in any case) is an item the verification run shows: a person keeps the
 * mark, takes it off or adds it, and an edit never drops it unseen.
 */
export function parseDoneWhenLines(items: string, scope: string): DoneWhenEdit {
  const lines = (text: string) =>
    text
      .split("\n")
      .map((line) => line.replace(/^\s*(?:[-*]\s+)?/, "").trim())
      .filter(Boolean);
  return {
    items: lines(items).flatMap((marked) => {
      const line = marked.replace(RUN_MARK_AT_END, "").trim();
      if (!line) return [];
      const byRun = line !== marked ? { checked_by: "verification_run" as const } : {};
      const match = line.match(/\s+(?:—|–|--|\|)\s+/);
      if (!match || match.index === undefined) return [{ done: line, shown_by: "", ...byRun }];
      return [
        { done: line.slice(0, match.index).trim(), shown_by: line.slice(match.index + match[0].length).trim(), ...byRun },
      ];
    }),
    out_of_scope: lines(scope),
  };
}
