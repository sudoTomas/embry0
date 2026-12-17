import type { DoneWhenEdit, DoneWhenItem } from "@/lib/types/jobs";

/** The separator between a condition and how it is shown, in the editor's lines. */
const SHOWN_SEPARATOR = " — ";

/** What an editor line ends with when the job's verification run shows the item (spec 2026-12-10, 9.3). */
export const RUN_MARK = "[verification run]";

/** The mark at a line's end, not escaped. */
const RUN_MARK_AT_END = /\s*(?<!\\)\[verification run\]\s*$/i;
/** A dash typed right before a typed mark: "condition — [verification run]" shows the condition no way. */
const TYPED_SEPARATOR = /\s+(?:—|–|--|\|)$/;

/**
 * An item's own ending a line could misread, escaped with one more backslash: the mark's words (after any
 * backslashes), so they never read as the mark, and a separator after a space or standing alone (after any
 * backslashes), so it never reads as a dash typed before the mark. {@link unescapeEnding} takes the backslash off again, so every item's text
 * comes back as it was, and a line the editor wrote is never read as one a person typed.
 */
function escapeEnding(text: string): string {
  if (/\\*\[verification run\]$/i.test(text)) return text.replace(/(\\*\[verification run\])$/i, "\\$1");
  return text.replace(/(^|\s)(\\*(?:—|–|--|\|))$/, "$1\\$2");
}

function unescapeEnding(line: string): string {
  if (/\\+\[verification run\]$/i.test(line)) return line.replace(/\\(\\*\[verification run\])$/i, "$1");
  return line.replace(/(^|\s)\\(\\*(?:—|–|--|\|))$/, "$1$2");
}

/** A condition's own start a line could misread as a list bullet ("- " or "* "), escaped the same way. */
function escapeStart(text: string): string {
  return text.replace(/^(\\*[-*])(?=\s|$)/, "\\$1");
}

function unescapeStart(text: string): string {
  return text.replace(/^\\(\\*[-*])(?=\s|$)/, "$1");
}

/**
 * An item as one editor line: "condition — how it is shown", then {@link RUN_MARK} when the verification run shows
 * it. An ending of the item's own that a save could misread (the mark's words, or a dash after a space) is written
 * with a backslash before it, and read back as itself.
 */
export function formatDoneWhenLine(item: Pick<DoneWhenItem, "done" | "shown_by" | "checked_by">): string {
  // Each part's ending is escaped on its own (the condition's ends where the separator begins), and the
  // condition's start where a bullet would be: parseDoneWhenLines takes each back after the split.
  const done = escapeStart(escapeEnding(item.done));
  const line = item.shown_by ? `${done}${SHOWN_SEPARATOR}${escapeEnding(item.shown_by)}` : done;
  return item.checked_by === "verification_run" ? `${line} ${RUN_MARK}` : line;
}

/**
 * One editor line as a condition and how it is shown: "condition — how", "condition -- how" or "condition | how".
 * A line that ends with {@link RUN_MARK} (in any case) is an item the verification run shows: a person keeps the
 * mark, takes it off or adds it, and an edit never drops it unseen. A dash typed right before a typed mark goes
 * with it. A backslash before a line's own ending keeps that ending as written: an untouched item saves as it was.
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
      if (marked) line = line.replace(TYPED_SEPARATOR, "").trim();
      if (!line) return [];
      const byRun = marked ? { checked_by: "verification_run" as const } : {};
      const match = line.match(/\s+(?:—|–|--|\|)\s+/);
      const split = match && match.index !== undefined;
      const done = split ? line.slice(0, match.index).trim() : line;
      const shown = split ? line.slice((match.index ?? 0) + match[0].length).trim() : "";
      return [{ done: unescapeStart(unescapeEnding(done)), shown_by: unescapeEnding(shown), ...byRun }];
    }),
    out_of_scope: lines(scope),
  };
}
