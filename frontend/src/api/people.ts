import { api } from "./client";

/** The kinds of identity a person may have: a login on a forge, or a handle in a chat (#179). */
export const FORGE_KINDS = ["github", "gitlab"] as const;
export const CHAT_KINDS = ["telegram", "slack", "teams", "discord"] as const;
export const IDENTITY_KINDS = [...FORGE_KINDS, ...CHAT_KINDS] as const;
export type IdentityKind = (typeof IDENTITY_KINDS)[number];

export interface Identity {
  kind: IdentityKind;
  value: string;
}

/**
 * A person of the people directory (#179): who embry0 asks and names as an owner, whether or not they sign in.
 * Not the hand-off list's `Person` (api/handoffs.ts), which is a user who signs in.
 */
export interface DirectoryPerson {
  id: string;
  name: string;
  email: string | null;
  /** The users id they sign in as, when they do. */
  user_id: string | null;
  /** IANA time zone; null reads their organization's. */
  timezone: string | null;
  /** "09-17"; null reads their organization's. */
  hours: string | null;
  /** "mon-fri"; null reads their organization's. */
  weekdays: string | null;
  disabled: boolean;
  identities: Identity[];
  /** The version a change names in If-Match. */
  updated_at: string | null;
}

/** What a write sends: every field, null clearing an optional one, and the identities made exactly the person's. */
export interface PersonWrite {
  name: string;
  email: string | null;
  user_id: string | null;
  timezone: string | null;
  hours: string | null;
  weekdays: string | null;
  disabled: boolean;
  identities: Identity[];
}

/** Someone who could be added (GET /people/suggestions): a user who signs in with no person. */
export interface SuggestedUser {
  user_id: string;
  email: string;
  name: string;
}

/** An owner login no person holds, on its repository's organization's forge, with the repositories naming it. */
export interface SuggestedOwner {
  forge: string;
  login: string;
  repos: string[];
}

/** A Teams account the app is installed for that no person holds: its email and name as Teams gave them. */
export interface UnlinkedTeamsAccount {
  conversation_ref: string;
  entra_object_id: string | null;
  email: string | null;
  name: string | null;
  /** The directory's role for the account: a member's (`user`) or a guest's. */
  role: "user" | "guest" | null;
  /** False when the chat is not the account's personal chat with the bot by its id: nothing links it. */
  personal_chat?: boolean;
  installed_at: string | null;
}

/** Why an install embry0 asked for has not arrived, when the platform said. */
export type InstallProblem =
  | "unavailable"
  | "user_not_found"
  | "forbidden"
  | "bad_request"
  | "not_configured"
  | "no_address"
  | "installed_without_event"
  | "account_declined";

/** A person not reachable in Teams: the install was refused, or asked for an hour ago or more and never arrived. */
export interface UnreachableInTeams {
  person_id: string;
  name: string;
  email: string | null;
  asked_at: string | null;
  problem: InstallProblem | null;
}

export interface TeamsSuggestions {
  unlinked: UnlinkedTeamsAccount[];
  unreachable: UnreachableInTeams[];
  /** Where a person opens the app to install it themselves; null until the app's catalog id is set. */
  install_link: string | null;
}

export interface PeopleSuggestions {
  users: SuggestedUser[];
  owners: SuggestedOwner[];
  /** Absent from an orchestrator older than question cards' identity mapping. */
  teams?: TeamsSuggestions;
}

export async function fetchDirectory(includeDisabled: boolean): Promise<DirectoryPerson[]> {
  const { data } = await api.get<{ people: DirectoryPerson[] }>("/people", {
    params: includeDisabled ? { include_disabled: true } : {},
  });
  return data.people;
}

export async function fetchSuggestions(): Promise<PeopleSuggestions> {
  const { data } = await api.get<PeopleSuggestions>("/people/suggestions");
  return data;
}

export async function createPerson(body: PersonWrite): Promise<DirectoryPerson> {
  const { data } = await api.post<DirectoryPerson>("/people", body, { suppressValidationToast: true });
  return data;
}

/** Change a person, guarded by the version read (If-Match: the API refuses a change made blind, 428, and one made
 * over a newer version, 409). */
export async function updatePerson(person: DirectoryPerson, body: PersonWrite): Promise<DirectoryPerson> {
  const { data } = await api.patch<DirectoryPerson>(`/people/${encodeURIComponent(person.id)}`, body, {
    headers: { "If-Match": `"${person.updated_at ?? ""}"` },
    suppressValidationToast: true,
  });
  return data;
}

export async function removePerson(personId: string): Promise<void> {
  await api.delete(`/people/${encodeURIComponent(personId)}`);
}
