import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";
import { fireEvent, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";
import type { PipelineGraph } from "@/lib/types";

vi.mock("@/hooks/usePipelines", () => ({
  useRenameTemplate: () => ({ mutate: vi.fn(), isPending: false }),
  useCreateTemplate: () => ({ mutate: vi.fn(), isPending: false }),
  useTemplates: () => ({ data: [], isLoading: false }),
  useTemplate: () => ({ data: undefined, isLoading: false }),
  useDeleteTemplate: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useAgents", () => ({ useAgents: () => ({ data: [], isLoading: false }) }));

import { PipelineEditor } from "../PipelineEditor";

// React Flow draws an edge only between nodes it has measured, and jsdom
// has no layout: give every element a size and report it to the observer
// at once, so the canvas draws its edges as a browser would.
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
  graph_id: "g1",
  name: "quick-fix",
  nodes: [
    { node_id: "triage", agent_type: "triage", position: { x: 0, y: 0 } },
    { node_id: "developer", agent_type: "developer", position: { x: 240, y: 0 } },
  ],
  edges: [{ edge_id: "e1", source: "triage", target: "developer", edge_type: "flow" }],
  metadata: { max_total_budget_usd: 10, max_total_loops: 3, created_by: "manual" },
};

const zIndex = (el: Element | null | undefined) => Number((el as HTMLElement | null)?.style.zIndex || 0);

describe("the pipeline editor's edges", () => {
  // React Flow 13 raises every edge of a selected node over the node tiles
  // unless told not to; the editor reconnects no edge, which raising is for.
  it("stay under the other tiles when a node is selected", () => {
    const { container } = render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <PipelineEditor mode="page" initialGraph={graph} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const developer = container.querySelector('.react-flow__node[data-id="developer"]')!;
    fireEvent.click(developer);
    expect(developer, "the click selects the node").toHaveClass("selected");

    const layer = container.querySelector('.react-flow__edge[data-id="e1"]')?.closest("svg");
    expect(layer, "the edge is drawn").toBeTruthy();
    const triage = container.querySelector('.react-flow__node[data-id="triage"]');
    expect(zIndex(layer), "the selected node's edge over the triage tile").toBeLessThanOrEqual(zIndex(triage));
  });
});
