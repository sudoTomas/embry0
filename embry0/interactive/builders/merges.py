"""A merge approval as a card (spec 2026-12-10, section 5.3).

Merge, Hold and Reject, Merge recommended when the ask's recommendation is to
merge. The facts are what the merge sweep's ask already holds: CI, the
review's verdict, the diff's size, the paths on the merge denylist and the
head commit the approval is for.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from embry0.interactive.builders import BuiltCard, Meaning, dashboard_link, mapping, path_part
from embry0.interactive.card import Card, CardFact, CardLink, CardOption, Level

#: A recommendation's verdict (``merge_recommendation.Verdict``), as how much a card asks for attention.
_LEVELS: dict[str, Level] = {"merge": "success", "review_first": "warning", "dont_merge": "attention"}


@dataclass(frozen=True)
class MergeAsk:
    """A posted merge approval: a ``merge_approvals`` row and the ask its sweep wrote."""

    approval_id: str
    repo: str
    pr_number: int
    pr_url: str
    head_sha: str
    title: str = ""
    summary: str = ""
    #: CI in words, as the sweep read it when it posted the ask.
    checks: str = ""
    review_verdict: str = ""
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0
    #: Each denylist category the pull request touches, and how many of its paths.
    denylisted: Mapping[str, int] | None = None
    #: The recommendation's verdict (merge, review_first, dont_merge) and its reasons.
    recommendation: str = ""
    reasons: tuple[str, ...] = ()
    job_id: str | None = None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> MergeAsk:
        """From a ``merge_approvals`` row as its repository reads it, ``ask`` included."""
        ask = mapping(row.get("ask"))
        recommendation = mapping(ask.get("recommendation"))
        review = mapping(ask.get("review"))
        denylisted = mapping(ask.get("denylisted"))
        return cls(
            approval_id=str(row["id"]),
            repo=str(row["repo"]),
            pr_number=int(row["pr_number"]),
            pr_url=str(row["pr_url"]),
            head_sha=str(row["head_sha"]),
            title=str(ask.get("title") or ""),
            summary=str(ask.get("summary") or ""),
            checks=str(ask.get("checks") or ""),
            review_verdict=str(review.get("decision") or ""),
            additions=int(ask.get("additions") or 0),
            deletions=int(ask.get("deletions") or 0),
            changed_files=int(ask.get("changed_files") or 0),
            denylisted={
                str(category): int(found.get("count") or 0) if isinstance(found, Mapping) else 0
                for category, found in denylisted.items()
            },
            recommendation=str(recommendation.get("verdict") or ""),
            reasons=tuple(str(r) for r in recommendation.get("reasons") or ()),
            job_id=str(row["job_id"]) if row.get("job_id") else None,
        )


def build_merge_card(ask: MergeAsk, *, dashboard_url: str = "") -> BuiltCard:
    buttons = (
        CardOption(id="merge", label="Merge", style="positive", recommended=ask.recommendation == "merge"),
        CardOption(id="hold", label="Hold"),
        CardOption(id="reject", label="Reject", style="destructive"),
    )
    meanings = {"merge": Meaning("decide", "approve"), "hold": Meaning("hold"), "reject": Meaning("decide", "reject")}
    facts = [CardFact(label="CI", value=ask.checks or "not read")]
    if ask.review_verdict:
        facts.append(CardFact(label="Review", value=ask.review_verdict))
    facts.append(
        CardFact(
            label="Diff",
            value=f"+{ask.additions} -{ask.deletions} in {ask.changed_files} file{'s' * (ask.changed_files != 1)}",
        )
    )
    touched = {category: count for category, count in (ask.denylisted or {}).items() if count}
    if touched:
        facts.append(
            CardFact(label="Sensitive paths", value=", ".join(f"{c} ({n})" for c, n in sorted(touched.items())))
        )
    facts.append(CardFact(label="Head", value=ask.head_sha[:12]))
    body = [part for part in (ask.title.strip(), ask.summary.strip()) if part]
    if ask.reasons:
        body.append("Why: " + "; ".join(ask.reasons))
    card = Card(
        title=f"Merge {ask.repo}#{ask.pr_number}?",
        body="\n\n".join(body),
        level=_LEVELS.get(ask.recommendation, "info"),
        facts=tuple(facts),
        options=buttons,
        links=(
            CardLink(label="Pull request", url=ask.pr_url),
            *dashboard_link(dashboard_url, f"/merge-approvals/{path_part(ask.approval_id)}"),
        ),
    )
    return BuiltCard(
        subject_kind="merge",
        subject_id=ask.approval_id,
        card=card,
        meanings=meanings,
        job_id=ask.job_id,
        repo=ask.repo,
    )
