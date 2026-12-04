import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router";

vi.mock("@/hooks/usePipelines", () => ({
  useRenameTemplate: () => ({ mutate: vi.fn(), isPending: false }),
  useCreateTemplate: () => ({ mutate: vi.fn(), isPending: false }),
  useTemplates: () => ({ data: [], isLoading: false }),
  useTemplate: () => ({ data: undefined, isLoading: false }),
  useDeleteTemplate: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("@/hooks/useAgents", () => ({ useAgents: () => ({ data: [], isLoading: false }) }));

import { PipelineEditor } from "../PipelineEditor";

describe("PipelineEditor canvas colour", () => {
  // The editor is drawn against React Flow's light palette: a clear pane
  // and light grey edges on the dark canvas. Without the class, React
  // Flow 13 follows the system's colour scheme, and its dark palette paints
  // the pane #141414 and the edges #3e3e3e, which the canvas barely shows.
  it("keeps React Flow's light palette whatever the system colour scheme", () => {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter>
          <PipelineEditor mode="page" />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    const canvas = document.querySelector(".react-flow");
    expect(canvas, "the canvas renders").not.toBeNull();
    expect(canvas).toHaveClass("light");
  });
});
