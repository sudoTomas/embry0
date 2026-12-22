"""The ``autonomy`` section: graduated autonomy levels (L0–L3) and L3 auto-merge guardrails (#897).

An operator writes it the way they would say it::

    autonomy:
      level: L1                      # L0 observe, L1 digest propose (default), L2 execute + merge card, L3 auto-merge
      auto_merge_paths:              # file globs eligible for L3 auto-merge (empty = none)
        - "docs/**"
        - "tests/**"
      auto_merge_min_merge_rate: 0.9 # trailing 30-day merge acceptance rate floor
      auto_merge_min_samples: 10     # minimum completed PR outcomes before L3 activates
      auto_merge_require_qa: true    # require passing QA run in addition to CI and review

Defaults keep every repository at ``L1`` (Digest Propose) with an empty
``auto_merge_paths`` allowlist so ``L3`` auto-merge can never activate without
explicit operator opt-in and narrow path guardrails. Both organization and
repository layers may override every key.
"""

from __future__ import annotations

import unicodedata
from typing import Annotated, Any, Final, Literal, get_args

from pydantic import Field, StringConstraints, field_validator

from embry0.settings.registry import UNPRINTABLE_CATEGORIES, Section, SectionModel

#: Graduated autonomy policy levels (#897).
AutonomyLevel = Literal["L0", "L1", "L2", "L3"]
AUTONOMY_LEVELS: Final[tuple[AutonomyLevel, ...]] = get_args(AutonomyLevel)

MAX_AUTO_MERGE_PATHS: Final = 50
MAX_AUTO_MERGE_PATH_LENGTH: Final = 200

AutoMergeGlob = Annotated[str, StringConstraints(min_length=1, max_length=MAX_AUTO_MERGE_PATH_LENGTH)]


def _glob_pattern_problems(pattern: str) -> list[str]:
    """Validate one repository-relative POSIX glob pattern for ``auto_merge_paths``."""
    problems: list[str] = []
    if not pattern or pattern != pattern.strip():
        problems.append("lists a path pattern that is empty or has leading/trailing spaces")
        return problems
    if len(pattern) > MAX_AUTO_MERGE_PATH_LENGTH:
        problems.append(f"lists a path pattern longer than {MAX_AUTO_MERGE_PATH_LENGTH} characters")
    if any(unicodedata.category(ch) in UNPRINTABLE_CATEGORIES for ch in pattern):
        problems.append("lists a path pattern that is not one line of plain text")
    if "\\" in pattern:
        problems.append("lists a path pattern using backslashes (use '/' separators)")
    segments = pattern.split("/")
    if any(seg == "" for seg in segments):
        problems.append("lists a path pattern with a leading, trailing, or doubled '/'")
    if any(seg in (".", "..") for seg in segments):
        problems.append("lists a path pattern containing '.' or '..' segments")
    if any("**" in seg and seg != "**" for seg in segments):
        problems.append("lists a path pattern with '**' embedded inside a segment (use '**' as a full segment)")
    if any(a == "**" and b == "**" for a, b in zip(segments, segments[1:], strict=False)):
        problems.append("lists a path pattern with consecutive '**' segments")
    if segments == ["**"]:
        problems.append("lists bare '**' (narrow auto_merge_paths to specific subdirectories or files)")
    return problems


def _validate_globs(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list | tuple):
        raise ValueError("write a list of file path glob patterns")
    problems: list[str] = []
    if len(value) > MAX_AUTO_MERGE_PATHS:
        problems.append(f"lists more than {MAX_AUTO_MERGE_PATHS} path patterns")
    if any(not isinstance(item, str) for item in value):
        problems.append("lists a path pattern that is not text")
    texts = [item for item in value if isinstance(item, str)]
    for item in texts:
        for problem in _glob_pattern_problems(item):
            if problem not in problems:
                problems.append(problem)
    if len(set(texts)) != len(texts):
        problems.append("lists a path pattern twice")
    if problems:
        raise ValueError("; ".join(problems))
    return tuple(texts)


class AutonomySettings(SectionModel):
    level: AutonomyLevel = Field(
        default="L1",
        description=(
            "Graduated autonomy level for discovery and delivery (#897): "
            "L0 (Observe — record findings only; no automatic offers or jobs), "
            "L1 (Digest Propose — default; batch proposals and require human approval to start and merge), "
            "L2 (Execute + Merge Card — start eligible tasks automatically and present a one-click merge card with "
            "CI and QA evidence), "
            "L3 (Auto-Merge with Guardrails — explicitly opt-in per repository for allowlisted paths when CI, "
            "review, QA, and empirical merge-rate thresholds pass)."
        ),
    )
    auto_merge_paths: tuple[AutoMergeGlob, ...] = Field(
        default=(),
        max_length=MAX_AUTO_MERGE_PATHS,
        description=(
            "Repository-relative POSIX path glob patterns eligible for L3 auto-merge (for example `docs/**` or "
            f"`tests/**`). At most {MAX_AUTO_MERGE_PATHS} patterns, each at most {MAX_AUTO_MERGE_PATH_LENGTH} "
            "characters; bare `**`, backslashes, and `.` / `..` segments are refused. Every changed file in a "
            "pull request must match at least one pattern. Empty by default so L3 never auto-merges without "
            "explicit allowlisted paths."
        ),
    )
    auto_merge_min_merge_rate: float = Field(
        default=0.9,
        ge=0.5,
        le=1.0,
        description=(
            "Minimum trailing 30-day empirical merge rate (between 0.5 and 1.0) required before L3 auto-merge "
            "is permitted for a repository."
        ),
    )
    auto_merge_min_samples: int = Field(
        default=10,
        ge=1,
        le=1000,
        description=(
            "Minimum number of decided pull request outcomes in the trailing 30-day window before L3 auto-merge "
            "can activate."
        ),
    )
    auto_merge_require_qa: bool = Field(
        default=True,
        description=(
            "Require a passing QA verification run in addition to green CI and review approval before L3 auto-merge."
        ),
    )

    @field_validator("auto_merge_paths", mode="before")
    @classmethod
    def _auto_merge_paths(cls, value: Any) -> tuple[str, ...]:
        return _validate_globs(value)


AUTONOMY = Section(
    name="autonomy",
    model=AutonomySettings,
    summary="Graduated autonomy level (L0-L3) and L3 auto-merge guardrails.",
    org_keys=frozenset(
        {
            "level",
            "auto_merge_paths",
            "auto_merge_min_merge_rate",
            "auto_merge_min_samples",
            "auto_merge_require_qa",
        }
    ),
    repo_keys=frozenset(
        {
            "level",
            "auto_merge_paths",
            "auto_merge_min_merge_rate",
            "auto_merge_min_samples",
            "auto_merge_require_qa",
        }
    ),
)
