// Which verdict on a part is the viewer's: marks are recorded as the server records the session (its verified address,
// else user:<id> for a user whose address is not verified), whatever `by` the page sends ("dashboard" for such a user).
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router";

import { useAuthStore } from "@/stores/authStore";

const part = vi.hoisted(() => ({
  current: {
    map: { slug: "shop", owner: "acme", title: "Shop", repo: "acme/shop" },
    node: { id: "script:probe.mjs", label: "probe.mjs", kind: "file", signals: [] } as unknown,
    repo: "acme/shop",
    removable: true,
    detail: null as unknown,
    marks: [
      { by: "user:usr-1", verdict: "keep", note: "", at: "2026-12-22T10:00:00+00:00" },
      { by: "dashboard", verdict: "bloat", note: "", at: "2026-12-22T10:00:00+00:00" },
    ],
    work: null,
    lead: null,
  },
}));
vi.mock("@/hooks/useMaps", () => ({
  usePart: () => ({ data: part.current, isLoading: false, isError: false }),
  useMarkPart: () => ({ mutate: vi.fn(), isPending: false }),
  useSendParts: () => ({ mutate: vi.fn(), isPending: false }),
}));

import { PartPanel } from "../PartPanel";

function renderPanel(by: string) {
  return render(
    <MemoryRouter>
      <PartPanel slug="shop" owner="acme" nodeId="script:probe.mjs" by={by} canSend={false} onClose={() => {}} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  useAuthStore.setState({ user: null });
});

describe("PartPanel — the viewer's own verdict", () => {
  it("is the mark recorded as the session's actor, not the `by` the page sends", () => {
    useAuthStore.setState({ user: { email: "", actor: "user:usr-1", name: "Una", tier: "operator" } });
    renderPanel("dashboard");
    expect(screen.getByRole("button", { name: "Keep" }), "Una's own mark is the one recorded as user:usr-1").toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(screen.getByRole("button", { name: "Bloat" })).toHaveAttribute("aria-pressed", "false");
  });

  it("is the mark recorded as `by` when no user is signed in (a key)", () => {
    renderPanel("dashboard");
    expect(screen.getByRole("button", { name: "Bloat" })).toHaveAttribute("aria-pressed", "true");
  });
});
