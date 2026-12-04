import { describe, expect, it } from "vitest";
import css from "../../../index.css?raw";
import flowCss from "@xyflow/react/dist/style.css?raw";

/**
 * The canvas controls (zoom, fit, lock) draw their icons in their button's
 * colour: React Flow fills the svg with currentColor, so a fill set on the
 * button never reaches the icon. React Flow takes that colour from
 * --xy-controls-button-color, and its light palette, which both canvases
 * force, puts CanvasText there: black icons on the dark buttons. jsdom
 * leaves layered rules, React Flow's among them, out of its cascade, so
 * these tests read the stylesheets' rules instead of computed styles.
 */

function styleRules(text: string): CSSStyleRule[] {
  const style = document.createElement("style");
  style.textContent = text;
  document.head.appendChild(style);
  const rules = Array.from(style.sheet?.cssRules ?? []);
  style.remove();
  const flat = (list: CSSRule[]): CSSStyleRule[] =>
    list.flatMap((rule) => {
      if (rule instanceof CSSStyleRule) return [rule];
      if (rule instanceof CSSGroupingRule) return flat(Array.from(rule.cssRules));
      return [];
    });
  return flat(rules);
}

const foreground = (percent: number) => `color-mix(in srgb, var(--color-foreground) ${percent}%, transparent)`;

describe("the canvas controls' icons", () => {
  it("are drawn in their button's colour, which React Flow reads from its variables", () => {
    const flow = styleRules(flowCss);
    const rule = (selector: string) => flow.find((r) => r.selectorText === selector);
    expect(rule(".react-flow__controls-button svg")?.style.fill.toLowerCase()).toBe("currentcolor");
    expect(rule(".react-flow__controls-button")?.style.color).toContain("var(--xy-controls-button-color,");
    expect(rule(".react-flow__controls-button:hover")?.style.color).toContain("var(--xy-controls-button-color-hover,");
  });

  it("take the foreground at 50%, and at 80% under the pointer", () => {
    const canvas = styleRules(css).filter((r) => r.selectorText === ".react-flow");
    const value = (name: string) => canvas.map((r) => r.style.getPropertyValue(name).trim()).find(Boolean);
    expect(value("--xy-controls-button-color"), "the icons' colour").toBe(foreground(50));
    expect(value("--xy-controls-button-color-hover"), "the icons' colour under the pointer").toBe(foreground(80));
  });
});
