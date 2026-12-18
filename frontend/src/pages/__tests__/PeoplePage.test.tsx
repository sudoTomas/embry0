import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router";
import { useAuthStore } from "@/stores/authStore";

const mockDirectory = vi.fn();
const mockSuggestions = vi.fn();
const create = vi.fn();
const update = vi.fn();
const remove = vi.fn();
vi.mock("@/hooks/usePeopleDirectory", () => ({
  usePeopleDirectory: (includeDisabled: boolean) => mockDirectory(includeDisabled),
  usePeopleSuggestions: () => mockSuggestions(),
  useCreatePerson: () => ({ mutate: create, isPending: false }),
  useUpdatePerson: () => ({ mutate: update, isPending: false }),
  useRemovePerson: () => ({ mutate: remove, isPending: false }),
}));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() } }));

import { PeoplePage } from "../PeoplePage";

const ADA = {
  id: "per-ada",
  name: "Ada",
  email: "ada@example.test",
  user_id: "usr-ada",
  timezone: "Europe/London",
  hours: "09-17",
  weekdays: null,
  disabled: false,
  identities: [
    { kind: "github", value: "ada-l" },
    { kind: "telegram", value: "ada_tg" },
  ],
  updated_at: "2026-11-25T09:00:00+00:00",
};
const PAT = { ...ADA, id: "per-pat", name: "Pat", email: null, user_id: null, timezone: null, hours: null, identities: [] };
const SUGGESTED = {
  users: [{ user_id: "usr-bo", email: "bo@example.test", name: "Bo" }],
  owners: [{ forge: "gitlab", login: "cy", repos: ["acme/web", "acme/api"] }],
};

function ready<T>(data: T) {
  return { data, isPending: false, isError: false, refetch: vi.fn() };
}

function renderPage() {
  return render(
    <MemoryRouter>
      <PeoplePage />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  [create, update, remove].forEach((m) => m.mockReset());
  mockDirectory.mockReset().mockReturnValue(ready([ADA, PAT]));
  mockSuggestions.mockReset().mockReturnValue(ready(SUGGESTED));
  useAuthStore.setState({ authMode: "key", user: null });
});

describe("PeoplePage", () => {
  it("lists each person with their identities, their hours and whether they sign in", () => {
    renderPage();
    const rows = screen.getAllByTestId("person-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("GitHub ada-l")).toBeInTheDocument();
    expect(within(rows[0]).getByText("Telegram ada_tg")).toBeInTheDocument();
    expect(within(rows[0]).getByText("09-17 · Europe/London")).toBeInTheDocument();
    expect(within(rows[0]).getAllByRole("cell")[3]).toHaveTextContent(/^Yes$/);
    expect(within(rows[1]).getByText("No email")).toBeInTheDocument();
    expect(within(rows[1]).getByText("Their organization's")).toBeInTheDocument();
  });

  it("lets a long name or email wrap, so a phone keeps each row's Actions on screen", () => {
    renderPage();
    const rows = screen.getAllByTestId("person-row");
    for (const row of rows) {
      const cell = (row as HTMLTableRowElement).cells[0];
      expect(cell.className, "the name cell never holds a long name or email on one line").not.toMatch(/nowrap/);
      expect(cell.className, "the name cell breaks an email with no spaces anywhere").toContain("[overflow-wrap:anywhere]");
    }
  });

  it("shows the disabled people on request, through the hook", async () => {
    renderPage();
    expect(mockDirectory).toHaveBeenLastCalledWith(false);
    await userEvent.click(screen.getByRole("switch", { name: "Show disabled" }));
    expect(mockDirectory).toHaveBeenLastCalledWith(true);
  });

  it("starts a person from a user who signs in, with their sign-in, for an admin to give their logins", async () => {
    renderPage();
    await userEvent.click(within(screen.getByTestId("suggested-user")).getByRole("button", { name: "Add Bo" }));
    expect(screen.getByLabelText("Name")).toHaveValue("Bo");
    expect(screen.getByLabelText("Email")).toHaveValue("bo@example.test");
    expect(screen.getByLabelText("Signs in as")).toHaveValue("usr-bo");
    expect(screen.queryByLabelText("Identity 1 value"), "a user has no login of their own to start from").toBeNull();
  });

  it("starts a person from an owner login on its own forge", async () => {
    renderPage();
    const owner = screen.getByTestId("suggested-owner");
    expect(within(owner).getByText("Owner of acme/web, acme/api")).toBeInTheDocument();
    await userEvent.click(within(owner).getByRole("button", { name: "Add gitlab cy" }));
    expect(screen.getByLabelText("Identity 1 kind")).toHaveValue("gitlab");
    expect(screen.getByLabelText("Identity 1 value")).toHaveValue("cy");
  });

  it("starts a person from a Teams account no person holds, with its email and its Teams identity", async () => {
    mockSuggestions.mockReturnValue(
      ready({
        ...SUGGESTED,
        teams: {
          unlinked: [
            {
              conversation_ref: "chat-0123456789ab",
              entra_object_id: "00000000-aaaa-bbbb-cccc-000000000001",
              email: "dee@example.test",
              name: "Dee",
              role: "user",
              installed_at: "2026-12-15T09:00:00+00:00",
            },
          ],
          unreachable: [],
          install_link: null,
        },
      }),
    );
    renderPage();
    expect(
      screen.queryByTestId("suggested-teams-account"),
      "the People page lists a Teams account no person holds",
    ).not.toBeNull();
    const account = screen.getByTestId("suggested-teams-account");
    expect(account).toHaveTextContent("Teams account dee@example.test, installed the app, linked to no person");
    await userEvent.click(within(account).getByRole("button", { name: "Add Dee" }));
    expect(screen.getByLabelText("Identity 1 kind")).toHaveValue("teams");
    expect(screen.getByLabelText("Identity 1 value")).toHaveValue("00000000-aaaa-bbbb-cccc-000000000001");
  });

  it("says when a Teams account's chat is not a personal one by its id", () => {
    mockSuggestions.mockReturnValue(
      ready({
        ...SUGGESTED,
        teams: {
          unlinked: [
            {
              conversation_ref: "chat-0123456789ab",
              entra_object_id: "00000000-aaaa-bbbb-cccc-000000000001",
              email: "dee@example.test",
              name: "Dee",
              role: "user",
              personal_chat: false,
              installed_at: null,
            },
          ],
          unreachable: [],
          install_link: null,
        },
      }),
    );
    renderPage();
    expect(
      screen.queryByTestId("not-a-personal-chat"),
      "the People page says an account's chat is not a personal one",
    ).not.toBeNull();
  });

  it("tells an admin to give someone an account was taken from their own Teams identity", () => {
    mockSuggestions.mockReturnValue(
      ready({
        ...SUGGESTED,
        teams: {
          unlinked: [],
          unreachable: [
            { person_id: "per-pat", name: "Pat", email: "pat@example.test", asked_at: null, problem: "account_declined" },
          ],
          install_link: null,
        },
      }),
    );
    renderPage();
    expect(
      screen.queryByTestId("unreachable-in-teams"),
      "the People page lists someone an account was taken from as not reachable",
    ).not.toBeNull();
    expect(screen.getByTestId("unreachable-in-teams")).toHaveTextContent("Give them their own Teams identity.");
    expect(
      screen.getByTestId("unreachable-in-teams"),
      "the section's lead covers someone embry0 will not install for, not only an install that never arrived",
    ).toHaveTextContent("it will not install for them until an admin acts");
  });

  it("lists who is not reachable in Teams, with the app's install link", () => {
    mockSuggestions.mockReturnValue(
      ready({
        ...SUGGESTED,
        teams: {
          unlinked: [],
          unreachable: [
            { person_id: "per-ada", name: "Ada", email: "ada@example.test", asked_at: null, problem: "forbidden" },
          ],
          install_link: "https://teams.microsoft.com/l/app/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        },
      }),
    );
    renderPage();
    expect(
      screen.queryByTestId("unreachable-in-teams"),
      "the People page lists who is not reachable in Teams",
    ).not.toBeNull();
    const section = screen.getByTestId("unreachable-in-teams");
    expect(section).toHaveTextContent("Not reachable in Teams");
    expect(within(section).getByText("Ada")).toBeInTheDocument();
    expect(section).toHaveTextContent("Teams refused the install: a policy may block the app for them.");
    expect(within(section).getByRole("link", { name: "this link" })).toHaveAttribute(
      "href",
      "https://teams.microsoft.com/l/app/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    );
  });

  it("removes a person after asking", async () => {
    remove.mockImplementation((_id: unknown, opts: { onSuccess: () => void }) => opts.onSuccess());
    renderPage();
    await userEvent.click(screen.getByRole("button", { name: "Actions for Ada" }));
    await userEvent.click(screen.getByRole("menuitem", { name: "Remove" }));
    await userEvent.click(screen.getByRole("button", { name: "Remove" }));
    expect(remove).toHaveBeenCalledWith("per-ada", expect.anything());
  });

  it("offers every change disabled to an operator, who still reads everyone", async () => {
    useAuthStore.setState({ authMode: "session", user: { email: "ops@example.test", name: "Ops", tier: "operator" } });
    renderPage();
    expect(screen.getAllByTestId("person-row")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Add person" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add Bo" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Add gitlab cy" })).toBeDisabled();
    await userEvent.click(screen.getByRole("button", { name: "Actions for Ada" }));
    expect(screen.getByRole("menuitem", { name: "Edit" })).toBeDisabled();
    expect(screen.getByRole("menuitem", { name: "Remove" })).toBeDisabled();
  });

  it("says when everyone embry0 meets is a person", () => {
    mockSuggestions.mockReturnValue(ready({ users: [], owners: [] }));
    renderPage();
    expect(screen.getByText("Everyone embry0 meets is a person.")).toBeInTheDocument();
  });
});
