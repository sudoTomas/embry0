// The role the bindings drawer binds each credential kind with, and the scopes
// each role is offered at, pinned to the rules PUT /credentials/bindings
// enforces: a pair the backend refuses (an LLM key at role forge, role llm at
// host scope) fails here instead of on save.
import { describe, expect, it } from "vitest";
import credentialsPy from "../../../../embry0/storage/repositories/credentials.py?raw";
import { ROLES_FOR_KIND, SCOPES_FOR_ROLE, rolesFor } from "../bindingRoles";

/** A `NAME: dict[str, set[str]] = {...}` table of embry0/storage/repositories/credentials.py, values sorted. */
function backendTable(name: string): Record<string, string[]> {
  const body = new RegExp(`^${name}: dict\\[str, set\\[str\\]\\] = \\{\\n([\\s\\S]*?)\\n\\}`, "m").exec(credentialsPy)?.[1];
  if (body === undefined) throw new Error(`${name} not found in embry0/storage/repositories/credentials.py`);
  const rows = [...body.matchAll(/^\s+"([a-z_]+)": \{([^}]*)\},$/gm)];
  expect(rows.length).toBeGreaterThan(0);
  return Object.fromEntries(rows.map((row) => [row[1], [...row[2].matchAll(/"([a-z_]+)"/g)].map((m) => m[1]).sort()]));
}

describe("binding roles match the backend", () => {
  it("binds each credential kind with exactly the roles the backend takes it at", () => {
    const backend: Record<string, string[]> = {};
    for (const [role, kinds] of Object.entries(backendTable("KIND_FOR_ROLE"))) {
      for (const kind of kinds) (backend[kind] ??= []).push(role);
    }
    const frontend = Object.fromEntries(
      Object.entries(ROLES_FOR_KIND).map(([kind, roles]) => [kind, [...roles].sort()]),
    );
    expect(frontend).toEqual(Object.fromEntries(Object.entries(backend).map(([kind, roles]) => [kind, roles.sort()])));
  });

  it("binds a Teams app and a signing key with no role, as the backend takes neither", () => {
    const bound = Object.values(backendTable("KIND_FOR_ROLE")).flat();
    for (const kind of ["bot_app", "signing_key"] as const) {
      expect(bound).not.toContain(kind);
      expect(rolesFor(kind)).toEqual([]);
    }
    expect(rolesFor("forge_token")).toEqual(ROLES_FOR_KIND.forge_token);
  });

  it("gives each role exactly the scopes the backend takes it at", () => {
    const frontend = Object.fromEntries(
      Object.entries(SCOPES_FOR_ROLE).map(([role, scopes]) => [role, [...scopes].sort()]),
    );
    expect(frontend).toEqual(backendTable("SCOPES_FOR_ROLE"));
  });
});
