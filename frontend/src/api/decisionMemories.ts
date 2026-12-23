import { api } from "./client";
import { repoPath } from "./repoPath";

export type MemoryScope = "all" | "triage" | "developer" | "review" | "scout";
export type MemorySourceKind = "decline_reason" | "send_back" | "ask_answer" | "job_rating" | "operator";
export type MemoryStatus = "active" | "superseded" | "dismissed";

export interface DecisionMemory {
  id: string;
  repo: string;
  area: string | null;
  scope: MemoryScope;
  rule: string;
  source_kind: MemorySourceKind;
  source_id: string;
  created_by: string | null;
  confirmed_count: number;
  status: MemoryStatus;
  created_at: string | null;
  updated_at: string | null;
  last_applied_at: string | null;
}

export interface RepoMemoriesResponse {
  repo: string;
  memories: DecisionMemory[];
}

export interface CreateMemoryPayload {
  rule: string;
  scope?: MemoryScope;
  area?: string | null;
}

export interface PatchMemoryPayload {
  rule?: string;
  scope?: MemoryScope;
  area?: string | null;
  status?: MemoryStatus;
}

export async function fetchRepoMemories(
  fullRepo: string,
  includeInactive = false,
): Promise<RepoMemoriesResponse> {
  const { data } = await api.get<RepoMemoriesResponse>(repoPath(fullRepo, "memories"), {
    params: includeInactive ? { include_inactive: true } : undefined,
  });
  return data;
}

export async function createRepoMemory(
  fullRepo: string,
  payload: CreateMemoryPayload,
): Promise<DecisionMemory> {
  const { data } = await api.post<DecisionMemory>(repoPath(fullRepo, "memories"), payload, {
    suppressValidationToast: true,
  });
  return data;
}

export async function updateRepoMemory(
  fullRepo: string,
  memoryId: string,
  payload: PatchMemoryPayload,
): Promise<DecisionMemory> {
  const { data } = await api.patch<DecisionMemory>(
    repoPath(fullRepo, `memories/${encodeURIComponent(memoryId)}`),
    payload,
    { suppressValidationToast: true },
  );
  return data;
}

export async function deleteRepoMemory(fullRepo: string, memoryId: string): Promise<void> {
  await api.delete(repoPath(fullRepo, `memories/${encodeURIComponent(memoryId)}`), {
    suppressValidationToast: true,
  });
}
