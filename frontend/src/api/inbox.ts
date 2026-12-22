import { api } from "./client";
import type { Assignee } from "./handoffs";

export type InboxBucket = "unblock_now" | "ready_to_ship" | "offered_work";

export interface InboxPendingQuestion {
  id: string;
  question: string;
  importance: string;
}

export interface InboxItem {
  id: string;
  tier: 0 | 1 | 2;
  bucket: InboxBucket;
  kind: string;
  job_id: string | null;
  issue_id: string | null;
  decision_id: string | null;
  approval_id: string | null;
  repo: string | null;
  title: string;
  summary: string;
  pr_url: string | null;
  assigned_to: Assignee | null;
  can_answer: boolean;
  url: string;
  pending_questions: InboxPendingQuestion[];
  created_at: string | null;
  updated_at: string | null;
}

export interface InboxCounts {
  unblock_now: number;
  ready_to_ship: number;
  offered_work: number;
  total: number;
}

export interface InboxResponse {
  items: InboxItem[];
  counts: InboxCounts;
}

export interface InboxFilters {
  for?: "me" | "all";
  repo?: string;
  limit?: number;
}

export async function fetchInbox(params: InboxFilters = {}): Promise<InboxResponse> {
  const { data } = await api.get<InboxResponse>("/inbox", { params });
  return data;
}

export async function fetchInboxCounts(params: Omit<InboxFilters, "limit"> = {}): Promise<InboxCounts> {
  const { data } = await api.get<InboxCounts>("/inbox/counts", { params, suppressErrorToast: true });
  return data;
}
