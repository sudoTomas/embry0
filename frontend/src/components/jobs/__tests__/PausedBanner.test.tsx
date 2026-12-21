import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { PausedBanner } from "../PausedBanner";

describe("PausedBanner title", () => {
  it("says only that the job is paused: the reason is the brief card's (#436)", () => {
    render(<PausedBanner jobId="job-1" onResume={vi.fn()} onDiscard={vi.fn()} />);
    const title = screen.getByText(/^(Paused|Pipeline paused|Max retries)/).textContent;
    expect(title, "the banner's title says more than that the job is paused").toBe("Paused");
  });
});

describe("PausedBanner countdown", () => {
  it("counts down to the instant the API says the pause ends (#471)", () => {
    const expiresAt = new Date(Date.now() + 2 * 3600 * 1000 + 5 * 60 * 1000).toISOString();
    render(<PausedBanner jobId="job-1" expiresAt={expiresAt} onResume={vi.fn()} onDiscard={vi.fn()} />);
    expect(screen.queryByText(/^2h \d+m remaining$/), "the banner does not count down to the pause's end").not.toBeNull();
  });

  it("reads Expired once that instant has passed, and shows no countdown without one", () => {
    const { rerender } = render(
      <PausedBanner jobId="job-1" expiresAt={new Date(Date.now() - 1000).toISOString()} onResume={vi.fn()} onDiscard={vi.fn()} />,
    );
    expect(screen.queryByText("Expired"), "a pause past its end does not read as expired").not.toBeNull();
    rerender(<PausedBanner jobId="job-1" onResume={vi.fn()} onDiscard={vi.fn()} />);
    expect(screen.queryByText(/remaining$|^Expired$/), "a countdown without an end to count to").toBeNull();
  });
});

describe("PausedBanner budget", () => {
  it("says how much more a continue lets a job over its budget spend", async () => {
    const onResume = vi.fn();
    render(
      <PausedBanner
        jobId="job-1"
        budget={{ spent: 11.49, cap: 10, continue_adds: 10 }}
        onResume={onResume}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.getByTestId("paused-budget")).toHaveTextContent(
      "Over budget: $11.49 spent of $10.00. Continue lets it spend $10.00 more.",
    );
    await userEvent.click(screen.getByRole("button", { name: "Continue" }));
    expect(onResume).toHaveBeenCalledWith("continue_retrying", undefined);
  });

  it("shows no budget line for a pause within budget", () => {
    render(
      <PausedBanner
        jobId="job-1"
        onResume={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.queryByTestId("paused-budget")).not.toBeInTheDocument();
  });
});

describe("PausedBanner options (#888)", () => {
  it("hides Continue and Add Guidance when continue_retrying is not offered", () => {
    render(
      <PausedBanner
        jobId="job-1"
        options={["abandon"]}
        onResume={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Continue" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add Guidance" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Discard" })).toBeInTheDocument();
  });

  it("renders Merge as is and PR link when offered", async () => {
    const onResume = vi.fn();
    render(
      <PausedBanner
        jobId="job-1"
        options={["merge_as_is", "abandon"]}
        prUrl="https://github.com/acme/widgets/pull/42"
        onResume={onResume}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Continue" })).not.toBeInTheDocument();
    const prLink = screen.getByRole("link", { name: /pull request/i });
    expect(prLink).toHaveAttribute("href", "https://github.com/acme/widgets/pull/42");
    await userEvent.click(screen.getByRole("button", { name: /Merge as is/i }));
    expect(onResume).toHaveBeenCalledWith("merge_as_is");
  });

  it("omits continue spend copy at ceiling, keeps controls on empty options, and blocks non-http prUrl", () => {
    render(
      <PausedBanner
        jobId="job-1"
        options={["abandon"]}
        budget={{ spent: 20, cap: 20, continue_adds: 0 }}
        prUrl="javascript:alert(1)"
        onResume={vi.fn()}
        onDiscard={vi.fn()}
      />,
    );
    expect(screen.getByTestId("paused-budget")).toHaveTextContent("Over budget: $20.00 spent of $20.00.");
    expect(screen.getByTestId("paused-budget")).not.toHaveTextContent("Continue lets it spend");
    expect(screen.queryByRole("link", { name: /pull request/i })).not.toBeInTheDocument();

    render(<PausedBanner jobId="job-2" options={[]} onResume={vi.fn()} onDiscard={vi.fn()} />);
    expect(screen.getByRole("button", { name: "Continue" })).toBeInTheDocument();
  });
});
