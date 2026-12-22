import { create } from "zustand";

/**
 * Auth gate state (RAV-1058 A1; SSO added in RAV-1069).
 *
 * - `checking`: initial probe in flight — render nothing yet.
 * - `authenticated`: probe succeeded (valid key, an SSO session with an
 *   embry0 role, or the backend runs with auth disabled) — render the app.
 * - `prompt`: the backend rejected our credentials (or we have none) —
 *   redirect to the IdP login (SSO deployments) or render the neutral
 *   API-key form (SSO-less deployments).
 * - `denied`: a VALID Auth0 session whose account carries no embry0 role
 *   (default-deny gate) — render access-denied, not the login prompt;
 *   retrying login can't fix a missing role.
 *
 * The axios 401 interceptor flips any live session back to `prompt`, so a
 * key revoked mid-session re-prompts instead of degrading every tile to
 * "Unavailable".
 */
export type AuthStatus = "checking" | "authenticated" | "prompt" | "denied";

export type AuthMode = "key" | "session";

export interface SsoUser {
  /** The address the identity provider verified; "" when it did not. */
  email: string;
  /** What the server records this session's actions as: the verified address, else `user:<id>`. Absent from an
   *  older backend. */
  actor?: string;
  /** Every address the answer rule counts as this session's: its verified address and its people's. Absent from an
   *  older backend. */
  addresses?: string[];
  name: string;
  tier: string;
}

/**
 * The `by` the dashboard sends with an answer, a mark or a send: the address, else "dashboard" (a session without a
 * verified address, or no SSO user: a key or auth off). The server records a signed-in user as themselves whatever
 * `by` says, so it names nobody else; it is never empty, which the routes that take it refuse, and never a `user:`
 * name, which is embry0's own form.
 */
export function byOf(user: SsoUser | null | undefined): string {
  return user?.email || "dashboard";
}

/** Whose marks and answers are "mine": what the server records the session as, else what it sends as `by`. */
export function actorOf(user: SsoUser | null | undefined): string {
  return user?.actor || byOf(user);
}

/** The addresses a decision handed to one of is "mine": the session's own and its people's. */
export function addressesOf(user: SsoUser | null | undefined): string[] {
  const listed = user?.addresses?.length ? user.addresses : user?.email ? [user.email] : [];
  return listed.map((a) => a.toLowerCase());
}

interface AuthState {
  status: AuthStatus;
  /** Whether the prompt is showing because a previously-working key got rejected. */
  sessionExpired: boolean;
  /** How the current session authenticated (null until authenticated). */
  authMode: AuthMode | null;
  /** SSO identity when authMode === "session". */
  user: SsoUser | null;
  /** The API key's tier when authMode === "key", as `/auth/check` reports
   *  it (`admin` for the master key, else the key scope's tier). `null`
   *  when the backend saw no valid key (the probe then only succeeds on a
   *  server that runs with auth off); `undefined` when it did not report
   *  the field (an older backend). */
  keyTier: string | null | undefined;
  /** Whether the backend reports SSO configured: the prompt then redirects
   *  to the identity provider instead of showing a form. */
  ssoEnabled: boolean;
  /** Whether the API-key entry form may be shown (false on the public
   *  SSO-only origin, where the prompt shows a sign-in-unavailable note
   *  instead; bearer-header API auth is unaffected). */
  apiKeyLogin: boolean;
  markAuthenticated: (opts?: {
    mode?: AuthMode;
    user?: SsoUser | null;
    keyTier?: string | null;
  }) => void;
  requirePrompt: (opts?: { sessionExpired?: boolean }) => void;
  markDenied: (user: SsoUser | null) => void;
  setSsoEnabled: (enabled: boolean) => void;
  setApiKeyLogin: (enabled: boolean) => void;
}

export const useAuthStore = create<AuthState>()((set) => ({
  status: "checking",
  sessionExpired: false,
  authMode: null,
  user: null,
  keyTier: undefined,
  ssoEnabled: false,
  apiKeyLogin: true,
  markAuthenticated: (opts) => {
    const mode = opts?.mode ?? "key";
    set({
      status: "authenticated",
      sessionExpired: false,
      authMode: mode,
      user: opts?.user ?? null,
      keyTier: mode === "key" ? opts?.keyTier : undefined,
    });
  },
  requirePrompt: (opts) =>
    set((s) => ({
      status: "prompt",
      authMode: null,
      user: null,
      keyTier: undefined,
      // Only an authenticated session "expires"; the initial probe failing
      // is just a first visit. A failed retry while already prompting keeps
      // the existing flag so the "session expired" note doesn't vanish.
      sessionExpired:
        opts?.sessionExpired ?? (s.status === "authenticated" ? true : s.sessionExpired),
    })),
  markDenied: (user) => set({ status: "denied", authMode: "session", user }),
  setSsoEnabled: (enabled) => set({ ssoEnabled: enabled }),
  setApiKeyLogin: (enabled) => set({ apiKeyLogin: enabled }),
}));

/**
 * Whether this session may use the API's admin-only routes (require_admin):
 * a key session does when the key's tier is admin (the master key, or an
 * admin-scope key), and an SSO user does when their tier is admin. Controls
 * for those routes read this, so an operator is never offered a click that
 * can only fail with 403 (#101).
 *
 * A backend that does not report the key's tier (`keyTier` undefined) keeps
 * the old behaviour, every key is admin, so a new dashboard on an old API
 * never hides controls. A reported `null` (no valid key, yet the probe
 * succeeded) means the server runs with auth off and skips its admin gate
 * too, so that session is admin as well: only a reported non-admin tier
 * withholds the controls.
 */
export function useIsAdmin(): boolean {
  return useAuthStore((s) =>
    s.authMode === "key" ? s.keyTier == null || s.keyTier === "admin" : s.user?.tier === "admin",
  );
}

/**
 * Whether this session may use the API's operate routes: an operator's or an admin's, by key or by SSO. Read the
 * same way as {@link useIsAdmin}: an unreported tier (an older backend) or auth off keeps the controls, so only a
 * reported read tier withholds them, and a read key is never offered a click that can only fail with 403.
 */
export function useCanOperate(): boolean {
  return useAuthStore((s) => {
    const tier = s.authMode === "key" ? s.keyTier : s.user?.tier;
    if (s.authMode === "key" && tier == null) return true;
    return tier === "admin" || tier === "operator";
  });
}
