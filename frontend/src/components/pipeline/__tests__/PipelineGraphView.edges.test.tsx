import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { render } from "@testing-library/react";
import type { PipelineGraph } from "@/lib/types";

vi.mock("@/hooks/useAgents", () => ({ useAgents: () => ({ data: [], isLoading: false }) }));

import { PipelineGraphView } from "../PipelineGraphView";

// React Flow draws an edge only between nodes it has measured, and jsdom
// has no layout: give every element a size and report it to the observer
// at once, so the map draws its edges as a browser would.
const offsets = ["offsetWidth", "offsetHeight"].map((key) => [key, Object.getOwnPropertyDescriptor(HTMLElement.prototype, key)] as const);
beforeAll(() => {
  vi.stubGlobal(
    "ResizeObserver",
    class {
      constructor(private callback: ResizeObserverCallback) {}
      observe(target: Element) {
        this.callback([{ target, contentRect: { width: 800, height: 600 } } as unknown as ResizeObserverEntry], this as unknown as ResizeObserver);
      }
      unobserve() {}
      disconnect() {}
    },
  );
  for (const [key] of offsets) Object.defineProperty(HTMLElement.prototype, key, { configurable: true, get: () => 100 });
});
afterAll(() => {
  vi.unstubAllGlobals();
  for (const [key, descriptor] of offsets) if (descriptor) Object.defineProperty(HTMLElement.prototype, key, descriptor);
});

const graph: PipelineGraph = {
  graph_id: "g", name: "g",
  nodes: [
    { node_id: "a", agent_type: "triage", position: { x: 0, y: 0 } },
    { node_id: "b", agent_type: "developer", position: { x: 240, y: 0 } },
    { node_id: "c", agent_type: "reviewer", position: { x: 480, y: 0 } },
  ],
  edges: [
    { edge_id: "ab", source: "a", target: "b", edge_type: "flow" },
    { edge_id: "bc", source: "b", target: "c", edge_type: "flow" },
  ],
  metadata: { max_total_budget_usd: 0, max_total_loops: 0, created_by: "manual" },
};

const zIndex = (el: Element | null | undefined) => Number((el as HTMLElement | null)?.style.zIndex || 0);

describe("PipelineGraphView edges", () => {
  // The page selects a node whenever a run is selected. React Flow 13 raises
  // every edge of a selected node over the node tiles unless told not to,
  // so a feedback loop drawn past another tile would cross it.
  it("keeps a selected node's edges under the other tiles", () => {
    const { container } = render(<PipelineGraphView graph={graph} nodeStates={{}} selectedNodeId="b" />);
    for (const [edge, tile] of [["ab", "a"], ["bc", "c"]]) {
      const layer = container.querySelector(`.react-flow__edge[data-id="${edge}"]`)?.closest("svg");
      expect(layer, `edge ${edge} is drawn`).toBeTruthy();
      const other = container.querySelector(`.react-flow__node[data-id="${tile}"]`);
      expect(zIndex(layer), `edge ${edge} over tile ${tile}`).toBeLessThanOrEqual(zIndex(other));
    }
  });
});
