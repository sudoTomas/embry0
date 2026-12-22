import { useQuery } from "@tanstack/react-query";
import { isNotFound } from "@/api/errorDetail";
import { fetchInbox, fetchInboxCounts, type InboxFilters } from "@/api/inbox";

export const INBOX_KEY = ["inbox"] as const;

export function useInbox(filters: InboxFilters = {}) {
  return useQuery({
    queryKey: [...INBOX_KEY, "list", filters],
    queryFn: () => fetchInbox(filters),
    refetchInterval: 30_000,
  });
}

export function useInboxCounts(filters: Omit<InboxFilters, "limit"> = {}) {
  return useQuery({
    queryKey: [...INBOX_KEY, "counts", filters],
    queryFn: () => fetchInboxCounts(filters),
    refetchInterval: (query) => (isNotFound(query.state.error) ? false : 30_000),
    retry: false,
  });
}
