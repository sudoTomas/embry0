import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RepoMemoriesSection } from "../RepoMemoriesSection";

vi.mock("@/api/decisionMemories", () => ({
  fetchRepoMemories: vi.fn(),
  createRepoMemory: vi.fn(),
  updateRepoMemory: vi.fn(),
  deleteRepoMemory: vi.fn(),
}));

vi.mock("@/stores/authStore", () => ({
  useCanOperate: vi.fn(() => true),
}));

import {
  createRepoMemory,
  deleteRepoMemory,
  fetchRepoMemories,
  updateRepoMemory,
} from "@/api/decisionMemories";
import { useCanOperate } from "@/stores/authStore";

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("RepoMemoriesSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useCanOperate).mockReturnValue(true);
  });

  it("lists active rules and submits a new operator rule", async () => {
    vi.mocked(fetchRepoMemories).mockResolvedValue({
      repo: "acme/widgets",
      memories: [
        {
          id: "mem-1",
          repo: "acme/widgets",
          area: "api",
          scope: "developer",
          rule: "Keep endpoints backwards compatible.",
          source_kind: "send_back",
          source_id: "job-1",
          created_by: "alice",
          confirmed_count: 2,
          status: "active",
          created_at: "2026-12-22T00:00:00Z",
          updated_at: "2026-12-22T00:00:00Z",
          last_applied_at: null,
        },
      ],
    });
    vi.mocked(createRepoMemory).mockResolvedValue({
      id: "mem-2",
      repo: "acme/widgets",
      area: null,
      scope: "scout",
      rule: "Skip generated files.",
      source_kind: "operator",
      source_id: "",
      created_by: "alice",
      confirmed_count: 1,
      status: "active",
      created_at: "2026-12-23T00:00:00Z",
      updated_at: "2026-12-23T00:00:00Z",
      last_applied_at: null,
    });

    wrap(<RepoMemoriesSection repo="acme/widgets" />);

    expect(await screen.findByText("Keep endpoints backwards compatible.")).toBeInTheDocument();
    expect(screen.getByText("confirmed 2×")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Decision memory rule"), {
      target: { value: "Skip generated files." },
    });
    fireEvent.change(screen.getByLabelText("Agent scope"), {
      target: { value: "scout" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Add rule" }));

    await waitFor(() => {
      expect(createRepoMemory).toHaveBeenCalledWith("acme/widgets", {
        rule: "Skip generated files.",
        scope: "scout",
        area: null,
      });
    });
  });

  it("dismisses and deletes rules when operator", async () => {
    vi.mocked(fetchRepoMemories).mockResolvedValue({
      repo: "acme/widgets",
      memories: [
        {
          id: "mem-1",
          repo: "acme/widgets",
          area: null,
          scope: "all",
          rule: "Prefer explicit SQL.",
          source_kind: "operator",
          source_id: "",
          created_by: null,
          confirmed_count: 1,
          status: "active",
          created_at: "2026-12-22T00:00:00Z",
          updated_at: "2026-12-22T00:00:00Z",
          last_applied_at: null,
        },
      ],
    });
    vi.mocked(updateRepoMemory).mockResolvedValue({
      id: "mem-1",
      repo: "acme/widgets",
      area: null,
      scope: "all",
      rule: "Prefer explicit SQL.",
      source_kind: "operator",
      source_id: "",
      created_by: null,
      confirmed_count: 1,
      status: "dismissed",
      created_at: "2026-12-22T00:00:00Z",
      updated_at: "2026-12-22T00:00:00Z",
      last_applied_at: null,
    });
    vi.mocked(deleteRepoMemory).mockResolvedValue(undefined);

    wrap(<RepoMemoriesSection repo="acme/widgets" />);

    expect(await screen.findByText("Prefer explicit SQL.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    await waitFor(() => {
      expect(updateRepoMemory).toHaveBeenCalledWith("acme/widgets", "mem-1", { status: "dismissed" });
    });

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(deleteRepoMemory).toHaveBeenCalledWith("acme/widgets", "mem-1");
    });
  });

  it("hides mutation controls when caller cannot operate", async () => {
    vi.mocked(useCanOperate).mockReturnValue(false);
    vi.mocked(fetchRepoMemories).mockResolvedValue({ repo: "acme/widgets", memories: [] });

    wrap(<RepoMemoriesSection repo="acme/widgets" />);

    expect(await screen.findByTestId("repo-memories-read-only")).toBeInTheDocument();
    expect(screen.queryByTestId("repo-memory-form")).not.toBeInTheDocument();
  });
});
