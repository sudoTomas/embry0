import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { InboxResponse } from "@/api/inbox";

const mockUseInbox = vi.fn();
vi.mock("@/hooks/useInbox", () => ({
  useInbox: (filters: unknown) => mockUseInbox(filters),
}));

import { InboxPage } from "../InboxPage";

const SAMPLE: InboxResponse = {
  counts: { unblock_now: 1, ready_to_ship: 1, offered_work: 1, total: 3 },
  items: [
    {
      id: "job:j-blocked",
      tier: 0,
      bucket: "unblock_now",
      kind: "awaiting_input",
      job_id: "j-blocked",
      issue_id: "iss-1",
      decision_id: null,
      approval_id: null,
      repo: "acme/web",
      title: "Fix auth retry",
      summary: "Which region should I target?",
      pr_url: null,
      assigned_to: null,
      can_answer: true,
      url: "/jobs/j-blocked",
      pending_questions: [{ id: "inp-1", question: "Which region should I target?", importance: "blocking" }],
      created_at: "2026-12-20T10:00:00Z",
      updated_at: "2026-12-20T10:05:00Z",
    },
    {
      id: "done:j-ready",
      tier: 1,
      bucket: "ready_to_ship",
      kind: "merge_approval",
      job_id: "j-ready",
      issue_id: null,
      decision_id: "done:j-ready",
      approval_id: "ma-1",
      repo: "acme/web",
      title: "Add rate limiter",
      summary: "Checks passing",
      pr_url: "https://github.com/acme/web/pull/12",
      assigned_to: null,
      can_answer: true,
      url: "/jobs/j-ready",
      pending_questions: [],
      created_at: "2026-12-20T09:00:00Z",
      updated_at: "2026-12-20T09:30:00Z",
    },
    {
      id: "offer:crack:1",
      tier: 2,
      bucket: "offered_work",
      kind: "proposal",
      job_id: null,
      issue_id: null,
      decision_id: "offer:crack:1",
      approval_id: null,
      repo: "acme/api",
      title: "Tighten idle timeout",
      summary: "Reduce socket timeout",
      pr_url: "javascript:alert(1)",
      assigned_to: null,
      can_answer: false,
      url: "/decisions",
      pending_questions: [],
      created_at: "2026-12-20T08:00:00Z",
      updated_at: "2026-12-20T08:00:00Z",
    },
  ],
};

function mount(path = "/inbox") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <InboxPage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  mockUseInbox.mockReset();
  mockUseInbox.mockReturnValue({ data: SAMPLE, isError: false, refetch: vi.fn() });
});

describe("InboxPage", () => {
  it("renders all three priority tiers and rejects unsafe pr_url schemes", () => {
    mount();
    expect(screen.getByRole("region", { name: "Unblock now" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Ready to ship" })).toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Offered work" })).toBeInTheDocument();

    const tier1 = screen.getByTestId("inbox-item-ready_to_ship");
    expect(within(tier1).getByRole("link", { name: /PR/ })).toHaveAttribute(
      "href",
      "https://github.com/acme/web/pull/12",
    );
    const tier2 = screen.getByTestId("inbox-item-offered_work");
    expect(within(tier2).queryByRole("link", { name: /PR/ })).toBeNull();
  });

  it("toggles between Waiting for me and Everything scopes", async () => {
    const user = userEvent.setup();
    mount();
    expect(mockUseInbox).toHaveBeenCalledWith({ for: "me" });
    await user.click(screen.getByRole("tab", { name: "Everything" }));
    expect(mockUseInbox).toHaveBeenCalledWith({ for: "all" });
  });

  it("shows empty state when nothing needs attention", () => {
    mockUseInbox.mockReturnValue({
      data: { items: [], counts: { unblock_now: 0, ready_to_ship: 0, offered_work: 0, total: 0 } },
      isError: false,
      refetch: vi.fn(),
    });
    mount();
    expect(screen.getByText(/All clear/)).toBeInTheDocument();
  });

  it("refuses unsafe internal item.url values and data:/protocol-relative pr_url", () => {
    mockUseInbox.mockReturnValue({
      data: {
        counts: { unblock_now: 1, ready_to_ship: 0, offered_work: 0, total: 1 },
        items: [
          {
            ...SAMPLE.items[0],
            url: "https://evil.example/phish",
            pr_url: "//evil.example/pr",
          },
        ],
      },
      isError: false,
      refetch: vi.fn(),
    });
    mount();
    const row = screen.getByTestId("inbox-item-unblock_now");
    expect(within(row).getByText("Fix auth retry")).toBeInTheDocument();
    expect(within(row).queryAllByRole("link")).toHaveLength(0);
  });

  it("renders error state with retry action", async () => {
    const refetch = vi.fn();
    mockUseInbox.mockReturnValue({ data: undefined, isError: true, refetch });
    mount();
    expect(screen.getByText("Inbox did not load")).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});
