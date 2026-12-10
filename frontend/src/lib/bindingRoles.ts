import type { BindingRole, CredentialKind, ScopeKind } from "./types/credentials";

/**
 * The roles a credential binds with, by its kind, the one the drawer offers
 * first leading, and the scopes each role is looked up at: KIND_FOR_ROLE and
 * SCOPES_FOR_ROLE in embry0/storage/repositories/credentials.py, which refuse
 * any other pair with 422. lib/__tests__/bindingRoleParity.test.ts pins both
 * to the backend. A forge token binds as forge, or as verify: the token
 * embry0 dispatches and reads verification runs with, a repository's or its
 * owner's only.
 */
export const ROLES_FOR_KIND: Record<CredentialKind, readonly BindingRole[]> = {
  forge_token: ["forge", "verify"],
  llm_oauth: ["llm"],
  llm_api_key: ["llm"],
  ssh_key: ["deploy"],
  tailnet_api_key: ["tailnet"],
};

export const SCOPES_FOR_ROLE: Record<BindingRole, readonly ScopeKind[]> = {
  forge: ["repo", "owner", "host", "global"],
  llm: ["repo", "owner", "global"],
  deploy: ["host"],
  tailnet: ["global"],
  verify: ["repo", "owner"],
};
