import { useState, useEffect } from "react";
import { Pause, Play, MessageSquare, Trash2, GitMerge, ExternalLink } from "lucide-react";
import { Button } from "@/components/ui/Button";
import type { PauseBudget } from "@/lib/types";

/**
 * A paused job's controls. Why it paused and what comes next is the brief card's "Now" line
 * (`status_words`, one sentence for every pause stage, from embry0/services/job_status_words.py), so the
 * banner does not say it again (#436): it holds what only it has, how long the pause lasts, the review's
 * feedback, the budget, and the ways to go on.
 */
interface PausedBannerProps {
  jobId: string;
  latestReview?: string;
  /** A job over its budget: a continue lets it spend `continue_adds` more. */
  budget?: PauseBudget;
  /** Choices offered by the pause interrupt (`continue_retrying`, `merge_as_is`, `abandon`). */
  options?: string[];
  prUrl?: string;
  /** When the paused-job expiry ends this pause (`pause_expires_at` on the job, #471): the backend's own instant,
   * counted from the pause itself, so a job that paused again shows its full time. */
  expiresAt?: string;
  onResume: (choice: string, guidance?: string) => void;
  onDiscard: () => void;
}

export function PausedBanner({
  latestReview,
  budget,
  options,
  prUrl,
  expiresAt,
  onResume,
  onDiscard,
}: PausedBannerProps) {
  const [showGuidance, setShowGuidance] = useState(false);
  const [guidance, setGuidance] = useState("");
  const [timeRemaining, setTimeRemaining] = useState("");

  const hasOptions = Boolean(options && options.length > 0);
  const canContinue = !hasOptions || options!.includes("continue_retrying");
  const canMergeAsIs = Boolean(hasOptions && options!.includes("merge_as_is"));
  const canDiscard = !hasOptions || options!.includes("abandon");
  const safePrUrl = prUrl && /^https?:\/\//i.test(prUrl) ? prUrl : undefined;

  useEffect(() => {
    if (!expiresAt) {
      setTimeRemaining("");
      return;
    }
    const update = () => {
      const remaining = new Date(expiresAt).getTime() - Date.now();
      if (remaining <= 0) {
        setTimeRemaining("Expired");
        return;
      }
      const hours = Math.floor(remaining / 3600000);
      const mins = Math.floor((remaining % 3600000) / 60000);
      setTimeRemaining(`${hours}h ${mins}m remaining`);
    };
    update();
    const interval = setInterval(update, 60000);
    return () => clearInterval(interval);
  }, [expiresAt]);

  return (
    <div className="rounded-lg border border-amber-500/20 bg-amber-500/[0.06] overflow-hidden">
      {/* Header */}
      <div className="px-4 py-3 flex items-center gap-3">
        <Pause className="w-4 h-4 text-amber-400" />
        <div className="flex-1">
          <div className="text-sm font-medium text-amber-300">Paused</div>
          {timeRemaining && (
            <div className="text-xs text-amber-400/60 mt-0.5">{timeRemaining}</div>
          )}
        </div>
        {safePrUrl && (
          <a
            href={safePrUrl}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 text-xs text-amber-300 hover:text-amber-200 underline"
          >
            Pull request <ExternalLink className="w-3 h-3" aria-hidden="true" />
          </a>
        )}
      </div>

      {budget && (
        <div className="px-4 pb-3 text-xs text-amber-200/80" data-testid="paused-budget">
          Over budget: ${budget.spent.toFixed(2)} spent of ${budget.cap.toFixed(2)}.
          {canContinue && budget.continue_adds > 0
            ? ` Continue lets it spend $${budget.continue_adds.toFixed(2)} more.`
            : ""}
        </div>
      )}

      {/* Review feedback if available */}
      {latestReview && (
        <div className="px-4 pb-3 text-xs text-white/50 leading-relaxed border-t border-amber-500/10 pt-2">
          <div className="font-medium text-white/60 mb-1">Review feedback:</div>
          <div className="whitespace-pre-wrap max-h-32 overflow-y-auto">{latestReview.slice(0, 500)}</div>
        </div>
      )}

      {/* Actions */}
      <div className="px-4 py-3 flex items-center gap-2 border-t border-amber-500/10 bg-amber-500/[0.03]">
        {canContinue && (
          <>
            <Button
              size="sm"
              onClick={() => onResume("continue_retrying", guidance || undefined)}
              className="gap-1.5"
            >
              <Play className="w-3 h-3" /> Continue
            </Button>
            <Button
              variant="ghost"
              size="sm"
              onClick={() => setShowGuidance(!showGuidance)}
              className="gap-1.5 text-white/60"
            >
              <MessageSquare className="w-3 h-3" /> Add Guidance
            </Button>
          </>
        )}
        {canMergeAsIs && (
          <Button
            variant={canContinue ? "outline" : "default"}
            size="sm"
            onClick={() => onResume("merge_as_is")}
            className="gap-1.5"
          >
            <GitMerge className="w-3 h-3" /> Merge as is
          </Button>
        )}
        <div className="flex-1" />
        {canDiscard && (
          <Button
            variant="ghost"
            size="sm"
            onClick={onDiscard}
            className="gap-1.5 text-destructive/60 hover:text-destructive"
          >
            <Trash2 className="w-3 h-3" /> Discard
          </Button>
        )}
      </div>

      {/* Guidance input */}
      {canContinue && showGuidance && (
        <div className="px-4 pb-3">
          <textarea
            value={guidance}
            onChange={(e) => setGuidance(e.target.value)}
            placeholder="e.g., Focus on the factorial edge case, ignore the README for now..."
            className="w-full bg-black/30 border border-white/10 rounded-md px-3 py-2 text-sm text-white/80 placeholder:text-white/20 resize-none h-20 focus:outline-none focus:border-primary/50"
          />
          <div className="flex justify-end mt-2">
            <Button
              size="sm"
              onClick={() => onResume("continue_retrying", guidance)}
              className="gap-1.5"
            >
              <Play className="w-3 h-3" /> Resume with Guidance
            </Button>
          </div>
        </div>
      )}
    </div>
  );
}
