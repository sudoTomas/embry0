import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import { getViewportForBounds, type ReactFlowProps } from "@xyflow/react";
import type { PipelineGraph } from "@/lib/types";

vi.mock("@/hooks/useAgents", () => ({ useAgents: () => ({ data: [], isLoading: false }) }));

// jsdom has no layout, so the canvas is not drawn: the stand-in keeps the
// props the map hands React Flow, and the fit is worked out from them
// with React Flow's own arithmetic.
const flow: { props?: ReactFlowProps } = {};
vi.mock("@xyflow/react", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@xyflow/react")>()),
  ReactFlow: (props: ReactFlowProps) => {
    flow.props = props;
    return null;
  },
}));

import { PipelineGraphView } from "../PipelineGraphView";

const graph: PipelineGraph = {
  graph_id: "g", name: "g", edges: [],
  nodes: [{ node_id: "d", agent_type: "developer", label: "developer", position: { x: 0, y: 0 } }],
  metadata: { max_total_budget_usd: 0, max_total_loops: 0, created_by: "manual" },
};

describe("PipelineGraphView fit", () => {
  // The map leaves room around the fitted pipeline: React Flow 12 read the
  // padding 0.3 as 0.3 / 2.6 of the canvas on each side, about 11.5%.
  // React Flow 13 reads a bare number as pixels, so 0.3 would fit the
  // pipeline edge to edge.
  it("leaves about a ninth of the canvas on each side of a wide pipeline", () => {
    render(<PipelineGraphView graph={graph} nodeStates={{}} />);
    const { fitView, fitViewOptions, minZoom, maxZoom } = flow.props!;
    expect(fitView).toBe(true);
    // In a 1000 by 400 canvas a pipeline 1200 px wide is bound by the width.
    const canvasWidth = 1000;
    const bounds = { x: 0, y: 0, width: 1200, height: 100 };
    const { x, zoom } = getViewportForBounds(bounds, canvasWidth, 400, minZoom, maxZoom, fitViewOptions?.padding);
    expect(x, "margin left of the pipeline").toBeGreaterThanOrEqual(0.11 * canvasWidth);
    expect(canvasWidth - (x + bounds.width * zoom), "margin right of the pipeline").toBeGreaterThanOrEqual(0.11 * canvasWidth);
  });
});
