import { Link, useSearchParams } from "react-router";
import { AlertTriangle, CheckCircle2, ExternalLink, Sparkles } from "lucide-react";
import type { InboxBucket, InboxItem } from "@/api/inbox";
import { PageError } from "@/components/PageError";
import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Skeleton } from "@/components/ui/PageSkeleton";
import { useInbox } from "@/hooks/useInbox";
import { formatDateTime } from "@/lib/utils";

type Scope = "me" | "all";

interface TierMeta {
  bucket: InboxBucket;
  title: string;
  description: string;
  accent: string;
  icon: typeof AlertTriangle;
}

const TIERS: readonly TierMeta[] = [
  {
    bucket: "unblock_now",
    title: "Unblock now",
    description: "Running pipelines waiting on your answer or resume decision.",
    accent: "border-l-warning",
    icon: AlertTriangle,
  },
  {
    bucket: "ready_to_ship",
    title: "Ready to ship",
    description: "Finished jobs and pull requests waiting for merge approval or review.",
    accent: "border-l-success",
    icon: CheckCircle2,
  },
  {
    bucket: "offered_work",
    title: "Offered work",
    description: "Actionable proposals ready to start, defer, or decline.",
    accent: "border-l-border",
    icon: Sparkles,
  },
];

function safeExternalHref(raw: string | null): string | null {
  if (!raw) return null;
  try {
    const parsed = new URL(raw);
    return parsed.protocol === "https:" || parsed.protocol === "http:" ? parsed.toString() : null;
  } catch {
    return null;
  }
}

function safeInternalPath(raw: string | null | undefined): string | null {
  if (!raw || !raw.startsWith("/") || raw.startsWith("//") || raw.startsWith("/\\")) {
    return null;
  }
  try {
    const parsed = new URL(raw, "https://embry0.local");
    return parsed.origin === "https://embry0.local" ? `${parsed.pathname}${parsed.search}${parsed.hash}` : null;
  } catch {
    return null;
  }
}

function InboxRow({ item, accent }: { item: InboxItem; accent: string }) {
  const prHref = safeExternalHref(item.pr_url);
  const internalUrl = safeInternalPath(item.url);
  const questionCount = item.pending_questions?.length ?? 0;
  return (
    <div
      data-testid={`inbox-item-${item.bucket}`}
      className={`flex flex-wrap items-start justify-between gap-3 rounded-lg border border-border border-l-4 ${accent} bg-card p-3.5`}
    >
      <div className="min-w-0 flex-1 space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          {internalUrl ? (
            <Link to={internalUrl} className="font-medium text-fg hover:underline">
              {item.title}
            </Link>
          ) : (
            <span className="font-medium text-fg">{item.title}</span>
          )}
          {item.repo && <Badge tone="neutral">{item.repo}</Badge>}
          {item.can_answer && <Badge tone="info">Actionable</Badge>}
          {item.assigned_to && (
            <Badge tone="neutral">Assigned to {item.assigned_to.name || item.assigned_to.email}</Badge>
          )}
        </div>
        {item.summary && <p className="text-sm text-fg-secondary line-clamp-2">{item.summary}</p>}
        <div className="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
          {item.updated_at && <span>Updated {formatDateTime(item.updated_at)}</span>}
          {questionCount > 1 && <span>{questionCount} blocking questions</span>}
        </div>
      </div>
      <div className="flex items-center gap-2">
        {prHref && (
          <a
            href={prHref}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 rounded-md border border-border px-2.5 py-1 text-xs text-fg-secondary hover:bg-overlay hover:text-fg"
          >
            PR <ExternalLink className="h-3 w-3" aria-hidden="true" />
          </a>
        )}
        {internalUrl && (
          <Link
            to={internalUrl}
            className="inline-flex items-center rounded-md bg-primary px-3 py-1 text-xs font-medium text-primary-foreground hover:opacity-90"
          >
            {item.bucket === "unblock_now" ? "Answer" : item.bucket === "ready_to_ship" ? "Review" : "Open"}
          </Link>
        )}
      </div>
    </div>
  );
}

export function InboxPage() {
  const [params, setParams] = useSearchParams();
  const scope: Scope = params.get("for") === "all" ? "all" : "me";
  const query = useInbox({ for: scope });

  const setScope = (nextScope: Scope) => {
    const next = new URLSearchParams(params);
    if (nextScope === "me") next.delete("for");
    else next.set("for", "all");
    setParams(next, { replace: true });
  };

  const items = query.data?.items ?? [];
  const counts = query.data?.counts;

  return (
    <div className="space-y-5" data-testid="inbox-page">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="space-y-1">
          <h1 className="title-page text-xl font-bold">Inbox</h1>
          <p className="text-sm text-fg-secondary">
            Prioritized human attention queue: unblock running pipelines first, ship ready PRs next, then triage offers.
          </p>
        </div>
        <div className="flex items-center gap-1.5" role="tablist" aria-label="Inbox scope">
          <Button
            role="tab"
            aria-selected={scope === "me"}
            size="sm"
            variant={scope === "me" ? "default" : "ghost"}
            onClick={() => setScope("me")}
          >
            Waiting for me
          </Button>
          <Button
            role="tab"
            aria-selected={scope === "all"}
            size="sm"
            variant={scope === "all" ? "default" : "ghost"}
            onClick={() => setScope("all")}
          >
            Everything
          </Button>
        </div>
      </header>

      {query.isError ? (
        <PageError message="Inbox did not load" onRetry={() => void query.refetch()} />
      ) : !query.data ? (
        <Skeleton className="h-48 w-full" />
      ) : items.length === 0 ? (
        <div className="rounded-lg border border-border bg-card p-6 text-center text-sm text-muted-foreground">
          {scope === "me"
            ? "All clear — nothing needs your attention right now."
            : "All clear — nothing needs attention right now."}
        </div>
      ) : (
        <div className="space-y-6">
          {TIERS.map((tier) => {
            const group = items.filter((item) => item.bucket === tier.bucket);
            if (group.length === 0) return null;
            const Icon = tier.icon;
            const totalForBucket = counts?.[tier.bucket] ?? group.length;
            return (
              <section key={tier.bucket} aria-label={tier.title} className="space-y-2.5">
                <div className="flex items-center gap-2">
                  <Icon className="h-4 w-4 text-fg-muted" aria-hidden="true" />
                  <h2 className="text-sm font-semibold text-fg">
                    {tier.title} <span className="ml-1 text-xs font-normal text-muted-foreground">({totalForBucket})</span>
                  </h2>
                  <span className="text-xs text-muted-foreground">— {tier.description}</span>
                </div>
                <div className="space-y-2">
                  {group.map((item) => (
                    <InboxRow key={item.id} item={item} accent={tier.accent} />
                  ))}
                </div>
              </section>
            );
          })}
        </div>
      )}
    </div>
  );
}
