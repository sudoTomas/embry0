import type { DoneWhenEdit, DoneWhenItem } from "@/lib/types/jobs";

/** The separator between a condition and how it is shown, in the editor's lines. */
const SHOWN_SEPARATOR = " — ";

/** What an editor line ends with when the job's verification run shows the item (spec 2026-12-10, 9.3). */
export const RUN_MARK = "[verification run]";

/** The mark at a line's end, not escaped. */
const RUN_MARK_AT_END = /\s*(?<!\\)\[verification run\]\s*$/i;
/** An item's own words ending like the mark, as a line writes them: escaped, so they never read as the mark. */
const WORDS_LIKE_THE_MARK = /(\[verification run\])\s*$/i;
const ESCAPED_WORDS_AT_END = /\\(\[verification run\])\s*$/i;
/** The dash a mark typed after it leaves: "condition — [verification run]" shows the condition no way. */
const DANGLING_SEPARATOR = /\s+(?:—|–|--|\|)$/;

/**
 * An item as one editor line: "condition — how it is shown", then {@link RUN_MARK} when the verification run shows
 * it. Words of the item's own that end like the mark are written `\[verification run]`, read back as themselves.
 */
export function formatDoneWhenLine(item: Pick<DoneWhenItem, "done" | "shown_by" | "checked_by">): string {
  const text = item.shown_by ? `${item.done}${SHOWN_SEPARATOR}${item.shown_by}` : item.done;
  const line = text.replace(WORDS_LIKE_THE_MARK, "\\$1");
  return item.checked_by === "verification_run" ? `${line} ${RUN_MARK}` : line;
}

/**
 * One editor line as a condition and how it is shown: "condition — how", "condition -- how" or "condition | how".
 * A line that ends with {@link RUN_MARK} (in any case) is an item the verification run shows: a person keeps the
 * mark, takes it off or adds it, and an edit never drops it unseen. A line ending `\[verification run]` ends with
 * those words, unmarked: an untouched item saves as it was.
 */
export function parseDoneWhenLines(items: string, scope: string): DoneWhenEdit {
  const lines = (text: string) =>
    text
      .split("\n")
      .map((line) => line.replace(/^\s*(?:[-*]\s+)?/, "").trim())
      .filter(Boolean);
  return {
    items: lines(items).flatMap((raw) => {
      const marked = RUN_MARK_AT_END.test(raw);
      let line = raw.replace(RUN_MARK_AT_END, "").trim();
      if (marked) line = line.replace(DANGLING_SEPARATOR, "").trim();
      line = line.replace(ESCAPED_WORDS_AT_END, "$1");
      if (!line) return [];
      const byRun = marked ? { checked_by: "verification_run" as const } : {};
      const match = line.match(/\s+(?:—|–|--|\|)\s+/);
      if (!match || match.index === undefined) return [{ done: line, shown_by: "", ...byRun }];
      return [
        { done: line.slice(0, match.index).trim(), shown_by: line.slice(match.index + match[0].length).trim(), ...byRun },
      ];
    }),
    out_of_scope: lines(scope),
  };
}
