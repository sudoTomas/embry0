import { api } from "./client";
import type { Forge } from "./repos";
import type { RunWith } from "./runWith";

/** What one credential can do at one owner, learned by calling the forge
 * (ADR 0010). `null` means "not probed", never "no". */
export interface OrgAccess {
  identity: string | null;
  owner_kind: string | null;
  read: boolean;
  hooks: boolean | null;
  push: boolean | null;
  repo_count: number | null;
  sample_repo: string | null;
  detail: string;
  /** Where the secret came from: `registry:<label>` or `env:<KEY>`. */
  source?: string;
}

export type OrgStatus = "active" | "paused" | "removed";

export interface Organization {
  owner: string;
  forge: Forge;
  credential_id: string | null;
  display_name: string | null;
  settings: Record<string, unknown>;
  /** Empty until the first probe. */
  access: Partial<OrgAccess>;
  repo_count: number | null;
  discovered_at: string | null;
  status: OrgStatus;
  /** Who registered it; null for someone else unless the caller is an admin (as `GET /audit` shows actors). */
  created_by: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface DiscoveryRun {
  id: string;
  owner: string;
  status: "running" | "done" | "error";
  repos_total: number | null;
  repos_seen: number | null;
  summary: Record<string, number>;
  error: string | null;
  started_at: string | null;
  finished_at: string | null;
}

/** One fact row per repository under the owner. `facts` holds what
 * discovery read; a value the credential could not see is `null`. */
export interface OrgRepoFacts {
  owner: string;
  repo: string;
  run_id: string;
  archived: boolean;
  private: boolean;
  fork: boolean;
  default_branch: string | null;
  language: string | null;
  pushed_at: string | null;
  open_issues: number | null;
  facts: Record<string, unknown>;
  seen_at: string | null;
  /** What it takes embry0 to maintain the repository, in one sentence read
   * from the facts by rules (ADR 0015). Absent from an older server. */
  maintain_hint?: string;
  /** The actions that sentence names, in the order they are taken. */
  maintain_steps?: NeedActionType[];
}

export type NeedActionType =
  | "register"
  | "hook"
  | "onboard"
  | "watch"
  | "deactivate"
  | "setting"
  | "credential"
  | "none";
export type NeedStatus = "open" | "done" | "dismissed";

export interface OrgNeed {
  id: string;
  kind: string;
  title: string;
  detail: string;
  repos: string[];
  action: { type: NeedActionType; params: Record<string, unknown> };
  status: NeedStatus;
  case_id: string | null;
}

export interface OrgNeeds {
  owner: string;
  run_id: string | null;
  needs: OrgNeed[];
  counts: { open: number; done: number; dismissed: number };
}

/** The actions the actions endpoint runs. The other need types are done by hand. */
export type OrgActionName = "register" | "hook" | "onboard" | "watch" | "deactivate";

export interface OrgActionResult {
  repo: string;
  outcome: "done" | "already" | "skipped" | "failed";
  detail: string;
}

export interface OrgActionResponse {
  owner: string;
  action: OrgActionName;
  dry_run: boolean;
  results: OrgActionResult[];
}

export interface OrgProbeBody {
  owner: string;
  forge: Forge;
  /** Absent: the environment token for this owner. */
  credential_id?: string | null;
}

function httpResponse(err: unknown): { status?: unknown; data?: { detail?: unknown } } | undefined {
  if (typeof err !== "object" || err === null || !("response" in err)) return undefined;
  return (err as { response?: { status?: unknown; data?: { detail?: unknown } } }).response;
}

/** What FastAPI itself answers when no route takes a request: 404 for an
 * unknown path, 405 for a known path without that method. */
const ROUTE_MISS: Readonly<Record<number, string>> = { 404: "Not Found", 405: "Method Not Allowed" };

/** True only when the server has no such route: the needs and actions routes
 * ship separately from this page, so an older server answers with FastAPI's
 * own 404 or 405. A route that exists and answers 404 says what is missing in
 * its own words ("no organization acme", "credential not found"), and that is
 * an error to show. */
export function isMissingEndpoint(err: unknown): boolean {
  const response = httpResponse(err);
  const status = response?.status;
  return typeof status === "number" && status in ROUTE_MISS && response?.data?.detail === ROUTE_MISS[status];
}

export async function fetchOrganizations(): Promise<Organization[]> {
  const { data } = await api.get<{ organizations: Organization[] }>("/orgs");
  return data.organizations;
}

export async function fetchOrganization(owner: string): Promise<Organization> {
  const { data } = await api.get<Organization>(`/orgs/${encodeURIComponent(owner)}`);
  return data;
}

/** The settings a PATCH may write; each key left out keeps its stored value. */
export interface OrgSettingsPatch {
  /** Hours between discovery runs, 1 to 168; null takes the owner off the schedule. */
  rediscover_hours?: number | null;
  /** Register a repository under this owner when a webhook delivery names one nobody registered. */
  auto_register?: boolean;
}

/** Change an owner's settings (admin). The server merges them into the stored ones. */
export async function patchOrganization(owner: string, settings: OrgSettingsPatch): Promise<Organization> {
  const { data } = await api.patch<Organization>(
    `/orgs/${encodeURIComponent(owner)}`,
    { settings },
    { suppressValidationToast: true },
  );
  return data;
}

/** Ask the forge what a credential can do at an owner, without storing anything. */
export async function probeOrganization(body: OrgProbeBody): Promise<OrgAccess> {
  const { data } = await api.post<OrgAccess>("/orgs/probe", body, { suppressValidationToast: true });
  return data;
}

/** Register (or update) an owner. The server probes first and refuses an
 * owner the credential cannot list, in the probe's own words. */
export async function registerOrganization(body: OrgProbeBody): Promise<Organization> {
  const { data } = await api.post<Organization>("/orgs", body, { suppressValidationToast: true });
  return data;
}

/** Start a discovery run; it walks the owner in the background (202). */
export async function discoverOrganization(owner: string): Promise<DiscoveryRun> {
  const { data } = await api.post<DiscoveryRun>(`/orgs/${encodeURIComponent(owner)}/discover`);
  return data;
}

/** Discovery runs, newest first. */
export async function fetchOrganizationRuns(owner: string): Promise<DiscoveryRun[]> {
  const { data } = await api.get<{ runs: DiscoveryRun[] }>(`/orgs/${encodeURIComponent(owner)}/runs`);
  return data.runs;
}

export async function fetchOrganizationRepos(owner: string): Promise<OrgRepoFacts[]> {
  const { data } = await api.get<{ repos: OrgRepoFacts[] }>(`/orgs/${encodeURIComponent(owner)}/repos`);
  return data.repos;
}

/** The needs list, or `null` when this server has no needs endpoint yet. */
export async function fetchOrganizationNeeds(owner: string): Promise<OrgNeeds | null> {
  try {
    const { data } = await api.get<OrgNeeds>(`/orgs/${encodeURIComponent(owner)}/needs`);
    return data;
  } catch (err) {
    if (isMissingEndpoint(err)) return null;
    throw err;
  }
}

export async function dismissNeed(owner: string, needId: string): Promise<OrgNeed> {
  const { data } = await api.post<OrgNeed>(
    `/orgs/${encodeURIComponent(owner)}/needs/${encodeURIComponent(needId)}/dismiss`,
  );
  return data;
}

export async function reopenNeed(owner: string, needId: string): Promise<OrgNeed> {
  const { data } = await api.post<OrgNeed>(
    `/orgs/${encodeURIComponent(owner)}/needs/${encodeURIComponent(needId)}/reopen`,
  );
  return data;
}

/** Run one action on a set of repositories. Idempotent on the server: a
 * second identical call answers "already" for every repository. */
export async function runOrganizationAction(
  owner: string,
  body: { action: OrgActionName; repos: string[]; dry_run: boolean; run_with?: RunWith },
): Promise<OrgActionResponse> {
  const { data } = await api.post<OrgActionResponse>(`/orgs/${encodeURIComponent(owner)}/actions`, body, {
    suppressValidationToast: true,
  });
  return data;
}

/** One webhook on the organization, as GitHub reports it; a hook pointing elsewhere is reduced to its origin. */
export interface OrgHook {
  id: number | null;
  url: string;
  events: string[];
  active: boolean;
}

export interface OrgWebhookStatus {
  owner: string;
  installed: boolean;
  hook: OrgHook | null;
  /** Where this deployment's hook points, or null without a public webhook origin. */
  target_url: string | null;
  /** False when the credential cannot list hooks; `hooks` is then empty and says nothing. */
  hooks_visible: boolean;
  hooks: OrgHook[];
}

export interface OrgWebhookInstall {
  owner: string;
  target_url: string;
  outcome: "done" | "already" | "failed";
  hook: OrgHook | null;
  detail: string;
}

/** What PATCH /orgs/{owner} takes: a display name (empty clears it; null keeps
 * the stored one), settings (merged), or both. */
export interface OrgPatch {
  display_name?: string | null;
  settings?: OrgSettingsPatch;
}

/** Ask the forge again what the stored credential can do at this owner (admin). */
export async function reprobeOrganization(owner: string): Promise<Organization> {
  const { data } = await api.post<Organization>(`/orgs/${encodeURIComponent(owner)}/probe`, undefined, { suppressValidationToast: true });
  return data;
}

/** Change the display name or the settings (admin); a refusal is the caller's to show. */
export async function updateOrganization(owner: string, body: OrgPatch): Promise<Organization> {
  const { data } = await api.patch<Organization>(`/orgs/${encodeURIComponent(owner)}`, body, { suppressValidationToast: true });
  return data;
}

export async function setOrganizationStatus(owner: string, status: OrgStatus): Promise<Organization> {
  const { data } = await api.put<Organization>(`/orgs/${encodeURIComponent(owner)}/status`, { status }, { suppressValidationToast: true });
  return data;
}

export async function fetchOrganizationWebhook(owner: string): Promise<OrgWebhookStatus> {
  const { data } = await api.get<OrgWebhookStatus>(`/orgs/${encodeURIComponent(owner)}/webhook`);
  return data;
}

/** Install the organization's one webhook, pointing at this deployment (admin, GitHub only). */
export async function installOrganizationWebhook(owner: string): Promise<OrgWebhookInstall> {
  const { data } = await api.post<OrgWebhookInstall>(`/orgs/${encodeURIComponent(owner)}/webhook`, undefined, { suppressValidationToast: true });
  return data;
}

/**
 * Why the context audit would start a repository's audit now (`first`, `changed`, `aged`), or why not. `held`:
 * its files changed, but its newest audit failed and the wait after that failure is not over. `settling`: its files
 * changed less than `context_audit.settle_minutes` ago.
 */
export type ContextAuditReason = "first" | "changed" | "aged" | "live" | "current" | "held" | "settling" | "off";

/** A repository's newest context-audit job, with what its report counted. */
export interface ContextAuditJob {
  job_id: string;
  status: string;
  created_at: string | null;
  finished_at: string | null;
  total_cost_usd: number | null;
  error_code: string | null;
  /** The pull request it opened from its patch, when its organization has that on. */
  pr_url: string | null;
  /** Outdated claims the report counted; null until the job finished its work (completed, its pull request merged or closed since), or when its report lost the count. */
  stale: number | null;
  /** Instruction files the audit read. */
  files_read: number | null;
}

export interface ContextAuditRepo {
  repo: string;
  /** Instruction files on the default branch (CLAUDE.md, AGENTS.md, skills, rules). */
  files: number;
  fingerprint: string;
  head_sha: string;
  newest_job: ContextAuditJob | null;
  /** When the schedule's last start for it was refused before a job existed. */
  refused_at: string | null;
  due: boolean;
  reason: ContextAuditReason;
  /** While `reason` is `held`, when the wait after its failed audit ends; null otherwise, and while it is held until forced. */
  held_until?: string | null;
  /** While `reason` is `settling`, when it is due: its edits settled, or its change pending `days`, whichever first; null otherwise. */
  settles_at?: string | null;
}

/** What the context audit reads for one owner: each registered repository with instruction files. */
export interface ContextAuditSurvey {
  owner: string;
  context_audit_days: number | null;
  /** When the oldest reading of the default branches was taken. */
  read_at: string | null;
  template: string;
  repos: ContextAuditRepo[];
  /** Repositories the forge did not answer for, with why. */
  unread: { repo: string; detail: string }[];
}

/** The owner's context audit as last read; `refresh` reads every default branch again, which takes longer. */
export async function fetchContextAudit(owner: string, refresh = false): Promise<ContextAuditSurvey> {
  const { data } = await api.get<ContextAuditSurvey>(`/orgs/${encodeURIComponent(owner)}/context-audit`, {
    params: refresh ? { refresh: true } : undefined,
    // A refresh reads every repository's default branch; give it longer than an ordinary call.
    timeout: refresh ? 120_000 : undefined,
  });
  return data;
}
