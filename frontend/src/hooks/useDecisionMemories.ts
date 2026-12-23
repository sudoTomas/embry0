import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  createRepoMemory,
  deleteRepoMemory,
  fetchRepoMemories,
  updateRepoMemory,
  type CreateMemoryPayload,
  type PatchMemoryPayload,
} from "@/api/decisionMemories";

const memoriesKey = (repo: string, includeInactive: boolean) =>
  ["repos", "memories", repo, includeInactive] as const;

export function useRepoMemories(repo: string, includeInactive = false) {
  return useQuery({
    queryKey: memoriesKey(repo, includeInactive),
    queryFn: () => fetchRepoMemories(repo, includeInactive),
  });
}

export function useCreateRepoMemory(repo: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (payload: CreateMemoryPayload) => createRepoMemory(repo, payload),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["repos", "memories", repo] });
    },
  });
}

export function useUpdateRepoMemory(repo: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, payload }: { id: string; payload: PatchMemoryPayload }) =>
      updateRepoMemory(repo, id, payload),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["repos", "memories", repo] });
    },
  });
}

export function useDeleteRepoMemory(repo: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => deleteRepoMemory(repo, id),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["repos", "memories", repo] });
    },
  });
}
