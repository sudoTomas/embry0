import { useState, type FormEvent } from "react";
import { toast } from "sonner";
import { apiErrorMessage } from "@/api/errorDetail";
import { toastApiError } from "@/api/errorToast";
import type { MemoryScope } from "@/api/decisionMemories";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Label } from "@/components/ui/Label";
import { Skeleton } from "@/components/ui/PageSkeleton";
import { Switch } from "@/components/ui/Switch";
import {
  useCreateRepoMemory,
  useDeleteRepoMemory,
  useRepoMemories,
  useUpdateRepoMemory,
} from "@/hooks/useDecisionMemories";
import { useCanOperate } from "@/stores/authStore";

const SCOPES: { value: MemoryScope; label: string }[] = [
  { value: "all", label: "All agents" },
  { value: "triage", label: "Triage" },
  { value: "developer", label: "Developer" },
  { value: "review", label: "Review" },
  { value: "scout", label: "Scout" },
];

export function RepoMemoriesSection({ repo }: { repo: string }) {
  const [showDismissed, setShowDismissed] = useState(false);
  const [rule, setRule] = useState("");
  const [scope, setScope] = useState<MemoryScope>("all");
  const [area, setArea] = useState("");

  const memories = useRepoMemories(repo, showDismissed);
  const create = useCreateRepoMemory(repo);
  const update = useUpdateRepoMemory(repo);
  const remove = useDeleteRepoMemory(repo);
  const canOperate = useCanOperate();

  const handleAdd = (e: FormEvent) => {
    e.preventDefault();
    const trimmed = rule.trim();
    if (!trimmed) return;
    create.mutate(
      { rule: trimmed, scope, area: area.trim() || null },
      {
        onSuccess: () => {
          setRule("");
          setArea("");
          toast.success("Rule saved to repository decision memory.");
        },
        onError: (err) => toastApiError(err, "Could not save rule"),
      },
    );
  };

  if (memories.isLoading) return <Skeleton className="h-24 w-full" />;
  if (!memories.data) {
    return (
      <div className="space-y-2" data-testid="repo-memories-error">
        <p role="alert" className="text-sm text-warning">
          Decision memories could not be loaded{memories.error ? `: ${apiErrorMessage(memories.error)}` : "."}
        </p>
        <Button size="sm" variant="secondary" disabled={memories.isFetching} onClick={() => void memories.refetch()}>
          Try again
        </Button>
      </div>
    );
  }

  const rows = memories.data.memories;

  return (
    <div className="space-y-4" data-testid="repo-memories">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-muted-foreground">
          Up to 12 active rules per agent scope are injected into triage, developer, review, and scout prompts.
        </p>
        <div className="flex items-center gap-2">
          <Switch id="repo-memories-show-dismissed" checked={showDismissed} onCheckedChange={setShowDismissed} />
          <Label htmlFor="repo-memories-show-dismissed" className="text-xs">
            Show dismissed
          </Label>
        </div>
      </div>

      {rows.length === 0 ? (
        <p className="text-sm text-muted-foreground" data-testid="repo-memories-empty">
          No decision memory rules stored for this repository yet.
        </p>
      ) : (
        <ul className="space-y-2" data-testid="repo-memories-list">
          {rows.map((m) => (
            <li
              key={m.id}
              data-testid="repo-memory-row"
              className="flex flex-wrap items-start justify-between gap-3 rounded-md border border-border px-3 py-2.5"
            >
              <div className="min-w-0 flex-1 space-y-1">
                <p className={m.status === "active" ? "text-sm" : "text-sm text-muted-foreground line-through"}>
                  {m.rule}
                </p>
                <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                  <Badge tone="neutral">{m.scope}</Badge>
                  {m.area && <Badge tone="info">{m.area}</Badge>}
                  {m.status !== "active" && <Badge tone="warning">{m.status}</Badge>}
                  {m.confirmed_count > 1 && <span>confirmed {m.confirmed_count}×</span>}
                  <span>source: {m.source_kind.replace("_", " ")}</span>
                </div>
              </div>
              {canOperate && (
                <div className="flex items-center gap-1.5">
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={update.isPending}
                    onClick={() =>
                      update.mutate(
                        { id: m.id, payload: { status: m.status === "active" ? "dismissed" : "active" } },
                        { onError: (err) => toastApiError(err, "Could not update rule") },
                      )
                    }
                  >
                    {m.status === "active" ? "Dismiss" : "Restore"}
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={remove.isPending}
                    onClick={() =>
                      remove.mutate(m.id, {
                        onError: (err) => toastApiError(err, "Could not delete rule"),
                      })
                    }
                  >
                    Delete
                  </Button>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}

      {canOperate ? (
        <form onSubmit={handleAdd} className="space-y-2 rounded-md border border-border p-3" data-testid="repo-memory-form">
          <div className="grid gap-2 sm:grid-cols-[1fr_auto_auto]">
            <input
              type="text"
              value={rule}
              onChange={(e) => setRule(e.target.value)}
              maxLength={240}
              placeholder="Add a concise rule (e.g. Never propose refactors under migrations/)"
              aria-label="Decision memory rule"
              className="rounded-md border border-border bg-transparent px-2.5 py-1.5 text-sm"
            />
            <select
              value={scope}
              onChange={(e) => setScope(e.target.value as MemoryScope)}
              aria-label="Agent scope"
              className="rounded-md border border-border bg-surface px-2.5 py-1.5 text-sm"
            >
              {SCOPES.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
            <input
              type="text"
              value={area}
              onChange={(e) => setArea(e.target.value)}
              maxLength={120}
              placeholder="Area (optional)"
              aria-label="Area"
              className="rounded-md border border-border bg-transparent px-2.5 py-1.5 text-sm sm:w-36"
            />
          </div>
          <Button type="submit" size="sm" disabled={!rule.trim() || create.isPending}>
            Add rule
          </Button>
        </form>
      ) : (
        <p className="text-xs text-muted-foreground" data-testid="repo-memories-read-only">
          Adding, dismissing, or deleting decision memories requires an operate key.
        </p>
      )}
    </div>
  );
}
