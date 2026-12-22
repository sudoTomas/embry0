"""Pydantic request/response models for the API."""

import ipaddress
import re
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from embry0.agents.identity import DISPLAY_NAME_MAX, TAGLINE_MAX, validate_avatar, validate_color
from embry0.agents.skills import checked_triage_may_add
from embry0.api.schemas.repo_path import validate_repo_path
from embry0.execution.auth_provider import env_override_refusal
from embry0.execution.profile_isolation import ISOLATION_FIELDS, field_problem
from embry0.git_refs import REF_RULE, valid_ref
from embry0.json_text import STORED_DEPTH, nested_deeper_than
from embry0.services.tool_catalog import check_agent_tools
from embry0.settings.registry import refuse_unprintable
from embry0.workflows._validation import FIXED_NODE_TYPES
from embry0.workflows.row_behaviour import (
    checked_delivers,
    checked_job_kind,
    checked_leader_agent,
    checked_quest_template,
    checked_roles,
    checked_station,
    template_name_problem,
)

# Slash-separated alnum + . _ - : segments. Colon allowed for ISO timestamps in
# filenames. No leading/trailing slash. No '..' segments. No double slashes.
_SAFE_QA_PATH = re.compile(r"^[A-Za-z0-9._:\-]+(/[A-Za-z0-9._:\-]+)*$")

# RFC-1123-ish hostname: dot-separated labels, alnum with inner hyphens.
_HOSTNAME_PATTERN = re.compile(
    r"^[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,62}[A-Za-z0-9])?)*$"
)


class ServableFields(BaseModel):
    """A request whose free-form fields embry0 stores and serves back: none nests deeper than ``STORED_DEPTH``.

    The response serializer stops at 255 levels (``embry0.json_text``). A
    deeper value used to be stored, and every read that shows it answered
    500, a list of every row included; it is refused here, with a 422 whose
    ``loc`` and message name the field as the API does (its alias).
    """

    @field_validator("*", mode="after")
    @classmethod
    def _servable(cls, value: Any, info: ValidationInfo) -> Any:
        if nested_deeper_than(value, STORED_DEPTH):
            field = info.field_name or ""
            alias = cls.model_fields[field].alias if field in cls.model_fields else None
            name = alias or field
            raise ValueError(f"{name} nests deeper than {STORED_DEPTH} levels, more than embry0 can serve back")
        return value


class QAJobOverrides(BaseModel):
    """Caller-provided knobs for a ``pipeline=qa`` job creation request.

    All fields are optional. ``acceptance_criteria`` defaults to empty (the
    QA agent then exercises the app freely); ``sandbox_profile`` defaults to
    the qa.yaml-resolved value; ``qa_timeout_seconds`` overrides the default
    QA budget when present. ``base_branch`` is passed through to JobState if
    set. ``force_all_apps`` short-circuits the affected-set computation in
    qa_orchestrator_node so every declared app is QA'd.
    """

    model_config = ConfigDict(extra="forbid")

    acceptance_criteria: list[str] = Field(default_factory=list)
    sandbox_profile: str | None = None  # overrides qa.yaml's value when set
    qa_timeout_seconds: int | None = Field(default=None, gt=0, le=86400)
    # Phase-C: base_branch override. Used by init_orchestrator_node's
    # `git diff origin/<base_branch>..HEAD` for affected-set computation.
    # Defaults to "main" when None (existing behavior); set to "master" or
    # "develop" for repos with a different default branch.
    base_branch: str | None = Field(default=None, max_length=255)
    # Phase-C: bypass diff-aware affected-set selection and QA every app
    # declared under apps: in qa.yaml. Equivalent to setting
    # `qa_required: always` in qa.yaml — but per-job rather than per-repo.
    force_all_apps: bool = False
    # EMB-39: force named conditional_acceptance_criteria groups ON for this
    # run regardless of diff relevance. ["*"] forces every group. Required
    # for deployed-target/standalone runs where an empty diff means the
    # changed_paths/affected_apps predicates never match. An unknown name
    # fails the run before fan-out (never silently ignored).
    force_conditional_groups: list[str] = Field(default_factory=list)
    # Browser backend for this run (#229) — outranks every qa.yaml layer and
    # the deployment default. None = use the yaml/deployment resolution.
    # Validated against the backend registry at request time.
    browser_backend: str | None = None

    @field_validator("browser_backend")
    @classmethod
    def _browser_backend_registered(cls, v: str | None) -> str | None:
        if v is not None:
            from embry0.workflows.qa.browser_backends import backend_for

            backend_for(v)  # raises ValueError with the known-backends list
        return v


class ContextType(StrEnum):
    git = "git"
    http = "http"
    local = "local"
    none = "none"


class JobContext(BaseModel):
    """What a job operates on. `git` reproduces today's clone-a-repo behavior;
    http/local/none are non-code contexts (execution not yet implemented)."""

    model_config = ConfigDict(extra="forbid")

    type: ContextType
    repo: str | None = None  # git:   owner/name
    ref: str | None = None  # git:   branch/sha (init applies default "main")
    url: str | None = None  # http:  source URL
    path: str | None = None  # local: absolute host path

    @field_validator("repo")
    @classmethod
    def _validate_repo(cls, v: str | None) -> str | None:
        return None if v is None else validate_repo_path(v)

    @field_validator("ref")
    @classmethod
    def _validate_ref(cls, v: str | None) -> str | None:
        # The git initializer's own check, so a ref accepted here is one the
        # clone accepts; empty means no ref, as it does there.
        if v and not valid_ref(v):
            raise ValueError(f"context.ref must be a branch, tag or sha: {REF_RULE}")
        return v

    @model_validator(mode="after")
    def _validate_per_type(self) -> "JobContext":
        if self.type == ContextType.git:
            if not self.repo:
                raise ValueError("context.repo is required for type=git")
            if self.url or self.path:
                raise ValueError("context.url/path not allowed for type=git")
        elif self.type == ContextType.http:
            if not self.url:
                raise ValueError("context.url is required for type=http")
            if not re.match(r"^https?://", self.url):
                raise ValueError("context.url must be an http(s) URL")
            if self.repo or self.ref or self.path:
                raise ValueError("only context.url is allowed for type=http")
        elif self.type == ContextType.local:
            if not self.path:
                raise ValueError("context.path is required for type=local")
            if not self.path.startswith("/") or ".." in self.path.split("/"):
                raise ValueError("context.path must be absolute with no '..' segments")
            if self.repo or self.ref or self.url:
                raise ValueError("only context.path is allowed for type=local")
        else:  # none
            if self.repo or self.ref or self.url or self.path:
                raise ValueError("type=none takes no fields")
        return self


# Job fields a pr-review job refuses (#30): its model, tools, profile and
# budget come from the repo's pr_review settings and the deployment's own, and
# what it reviews is the pull request ``number`` names, nothing else.
_PR_REVIEW_REFUSED_FIELDS = (
    "agent_models",
    "pipeline_config",
    "pipeline_template",
    "sandbox_profile",
    "max_budget_usd",
    "execution_mode_override",
    "auth_mode_override",
    "additional_context",
    "task",
    "branch",
    "qa",
    "context",
    "issue_number",
)


class RunWithRequest(BaseModel):
    """Run with (spec 2026-10-25): the model and the key a person chose for a job; both empty is the usual run."""

    model_config = ConfigDict(extra="forbid")

    model: str | None = Field(default=None, max_length=200, description="Every agent of the job runs this model.")
    credential_id: str | None = Field(
        default=None, max_length=100, description="This stored LLM key serves its provider for the job."
    )


#: ``pipeline_config`` keys embry0 writes itself, for work it started and checked: a request never sets them. A
#: map's ``areas_proposal_id`` names the proposal its job finishes; ``proposal_id`` the test setup an onboarding
#: job proposes; ``run_with`` the model and key a person chose, checked when the job started. The others steer a job
#: embry0 starts: the models its agents run (``agent_models_override``, from the checked ``agent_models``, and
#: ``local_first_model``), how a budget stops it (``budget_overrun_mode``), whether a context audit opens a pull
#: request (``open_pr``) and what the audit schedule compares its next reading with (``context_fingerprint``,
#: ``head_sha``), who started it (``actor``), and what a QA, onboarding or pull request review job runs on
#: (:data:`STARTED_JOB_KEYS`). ``tests/unit/api/test_pipeline_config_keys.py`` finds every key embry0 writes into a
#: job's ``pipeline_config`` and fails until it is listed here or is one of :data:`CLIENT_PIPELINE_KEYS`.
STARTED_JOB_KEYS: tuple[str, ...] = (
    # A QA or onboarding job (IssueExecutor.start_job, start_onboard_job).
    "pipeline",
    "branch",
    "skip_smoke",
    "qa",
    # A pull request review, frozen when it was triggered (embry0.services.pr_review.dispatcher).
    "review_id",
    "trigger_key",
    "repo",
    "forge",
    "number",
    "url",
    "title",
    "body",
    "author",
    "head_ref",
    "base_ref",
    "from_fork",
    "trigger",
    "depth",
    "model",
)
INTERNAL_PIPELINE_KEYS: tuple[str, ...] = (
    "areas_proposal_id",
    "proposal_id",
    "run_with",
    "agent_models_override",
    "local_first_model",
    "budget_overrun_mode",
    "open_pr",
    "context_fingerprint",
    "head_sha",
    "scout_head_sha",
    "actor",
    # A person forced a context audit: it starts the schedule's count of failures in a row again (#818).
    "forced",
    *STARTED_JOB_KEYS,
)
#: ``pipeline_config`` keys ``POST /jobs`` writes from its own fields, which a request may also set there: the same
#: value, held to the same bound (``max_budget_usd``, at most 1000). The field wins over the key when both are sent.
CLIENT_PIPELINE_KEYS: tuple[str, ...] = ("max_budget_usd", "execution_mode_override", "auth_mode_override")
#: The bound of ``max_budget_usd``, as a field and as a ``pipeline_config`` key.
MAX_BUDGET_USD_LE = 1000


class JobCreateRequest(ServableFields):
    repo: str | None = Field(default=None, max_length=200)
    # ``task`` is required for the legacy issue-to-pr flow but optional for
    # ``pipeline='qa'`` (which has no LLM-author task to summarize). Validated
    # in the handler when pipeline != 'qa'.
    task: str | None = Field(default=None, max_length=50000)
    issue_number: int | None = None
    pipeline: Literal["issue-to-pr", "qa", "onboard", "pr-review"] | None = None
    branch: str | None = Field(default=None, max_length=255)
    qa: QAJobOverrides | None = None
    context: JobContext | None = None
    pipeline_template: str | None = None
    pipeline_config: dict[str, Any] | None = None
    sandbox_profile: str | None = None
    max_budget_usd: float | None = Field(None, gt=0, le=MAX_BUDGET_USD_LE)
    additional_context: str | None = None
    agent_models: dict[str, str] | None = Field(
        default=None,
        description=(
            "Per-agent model override. Keys are agent type strings (e.g. 'developer', "
            "'review'); values are model ids. When present, overrides whatever triage "
            "decides and the deployment's default model."
        ),
    )
    # Run with (spec 2026-10-25): a model for every agent and a stored key for its provider.
    run_with: RunWithRequest | None = None
    execution_mode_override: str | None = None
    auth_mode_override: str | None = None
    # EMB-50, onboard pipeline only: skip the boot/ready-check smoke phase
    # (schema validation still gates the store write).
    skip_smoke: bool = False
    # #30, pr-review pipeline only: the pull request (GitHub) or merge request
    # iid (GitLab) to review now.
    number: int | None = Field(default=None, ge=1)

    @field_validator("repo")
    @classmethod
    def validate_repo_format(cls, v: str | None) -> str | None:
        return None if v is None else validate_repo_path(v)

    @field_validator("pipeline_config")
    @classmethod
    def _refuse_internal_keys(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        """Refused rather than dropped, so a caller never believes it took effect (RAV-1058). A ``max_budget_usd``
        there is held to the field's bound."""
        named = [key for key in INTERNAL_PIPELINE_KEYS if key in (v or {})]
        if named:
            raise ValueError(f"pipeline_config cannot set {', '.join(named)}: embry0 sets it for the work it starts")
        if v is not None and v.get("max_budget_usd") is not None:
            budget = v["max_budget_usd"]
            # A number as JSON writes one: a string or a boolean is not one, whatever it would read as.
            if isinstance(budget, bool) or not isinstance(budget, int | float) or not 0 < budget <= MAX_BUDGET_USD_LE:
                raise ValueError(
                    f"pipeline_config.max_budget_usd must be a number above 0 and at most {MAX_BUDGET_USD_LE}, "
                    "as max_budget_usd"
                )
            v = {**v, "max_budget_usd": float(budget)}
        return v

    @model_validator(mode="after")
    def _enforce_task_for_non_qa(self) -> "JobCreateRequest":
        """``task`` is required (and non-empty) for everything except ``pipeline='qa'``.

        QA jobs are issue-less and don't need an LLM-author task description; the
        handler synthesizes a placeholder. All other pipelines (issue-to-pr, custom
        templates) still need a task to drive triage / dispatch.
        """
        if self.pipeline not in ("qa", "onboard", "pr-review"):
            if self.task is None or not self.task.strip():
                raise ValueError("task is required and must be non-empty for non-qa pipelines")
        return self

    @model_validator(mode="after")
    def _refuse_overrides_for_pr_review(self) -> "JobCreateRequest":
        """#30: a review runs on the repo's ``pr_review`` settings and nothing else,
        and ``number`` means nothing to any other pipeline.

        Refused rather than dropped, so a caller never believes an override
        took effect (RAV-1058 was overrides accepted and silently ignored).
        """
        if self.pipeline != "pr-review":
            if self.number is not None:
                raise ValueError("number is for pipeline=pr-review only")
            return self
        sent = [name for name in _PR_REVIEW_REFUSED_FIELDS if getattr(self, name) is not None]
        if self.skip_smoke:
            sent.append("skip_smoke")
        if sent:
            raise ValueError(
                f"pipeline=pr-review takes no {', '.join(sent)}: the review runs on the repo's pr_review settings"
            )
        return self

    @model_validator(mode="after")
    def _resolve_context(self) -> "JobCreateRequest":
        """Reconcile the deprecated top-level `repo` alias with `context`.

        - qa pipeline: repo required, context untouched (qa is always git).
        - repo only        -> context = {git, repo}
        - context only     -> as-is
        - both             -> must be git + matching repo, else reject
        - neither          -> context = {none}
        """
        if self.pipeline in ("qa", "onboard", "pr-review"):
            if self.repo is None:
                raise ValueError(f"repo is required for pipeline={self.pipeline}")
            if self.pipeline == "pr-review" and self.number is None:
                raise ValueError("number is required for pipeline=pr-review")
            return self
        if self.context is not None and self.repo is not None:
            if self.context.type != ContextType.git or self.context.repo != self.repo:
                raise ValueError("repo and context conflict; omit repo or send context.type=git with matching repo")
        if self.context is None:
            if self.repo is not None:
                self.context = JobContext(type=ContextType.git, repo=self.repo)
            else:
                self.context = JobContext(type=ContextType.none)
        return self


class JobResponse(BaseModel):
    job_id: str
    status: str
    # NULL for non-git jobs (http/local/none contexts, RAV-600/604) — a
    # required str made /api/v1/jobs 500 once the first repo-less job row
    # existed.
    repo: str | None = None
    task: str
    # True when a list was asked for ``brief`` tasks and this one was cut to
    # its first line; the full text is on GET /jobs/{job_id}.
    task_truncated: bool = False
    # The job in plain words, its brief's title (spec 2026-10-26); left out
    # until the brief is written, so a list page stays as small as before.
    # The whole brief is on GET /jobs/{job_id}.
    brief_title: str | None = Field(default=None, exclude_if=lambda value: value is None)
    issue_number: int | None = None
    # Internal issues-table FK. NULL means the job did not originate from an
    # embry0 issue (operator/API dispatch) — the Console board's explicit
    # operator-job signal.
    issue_id: str | None = None
    # Latest workflow stage persisted by the executor at each node transition
    # (migration 35). NULL for legacy rows and jobs that never streamed one.
    current_stage: str | None = None
    pipeline_template: str | None = None
    sandbox_profile: str | None = None
    total_cost_usd: float = 0.0
    budget_overrun_usd: float = 0.0
    pr_url: str | None = None
    # #280: what became of the job's pull request — none / pr_open / merged /
    # closed — independent of `status` (a `failed` job's PR can still merge).
    # Typed str, not an enum: one row written by a newer build must not 500 a
    # list. delivery_state_at is the FORGE's time of that state; NULL when it
    # was derived from `status` and merge sync has not confirmed it yet.
    delivery_state: str = "none"
    delivery_state_at: datetime | None = None
    error_message: str | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    pipeline_config: dict[str, Any] | None = None
    trace_id: str | None = None
    error_code: str | None = None
    # RAV-601: triage's kind classification + the non-code result text
    # (finalize_output's interim deliverable until RAV-603).
    job_kind: str | None = None
    result_summary: str | None = None
    # The area of a monorepo the job's pull request changes (migration 109,
    # embry0/services/areas.py); NULL when the repository names none.
    area: str | None = None
    cost_breakdown: list[dict[str, Any]] = Field(default_factory=list)
    # #307: when an orchestrator shutdown last stopped this job (cleared once
    # boot resumed it), and how many times boot recovered it after a crash.
    interrupted_at: datetime | None = None
    resume_attempts: int = 0


class JobListResponse(BaseModel):
    jobs: list[JobResponse]
    total: int
    offset: int
    limit: int


class SandboxProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=100)
    base_image: str = "embry0-sandbox:latest"
    additional_packages: list[str] = Field(default_factory=list)
    setup_commands: list[str] = Field(default_factory=list)
    memory: str = "8g"
    cpus: str = "4"
    pids_limit: int = Field(256, ge=1, le=65535)
    cap_drop: list[str] = Field(default_factory=lambda: ["ALL"])
    cap_add: list[str] = Field(default_factory=list)
    security_opt: list[str] = Field(default_factory=lambda: ["no-new-privileges"])
    agent_timeout_seconds: int = Field(300, ge=1)
    container_timeout_seconds: int = Field(3600, ge=1)
    description: str = ""
    dind_enabled: bool = False
    idle_timeout_seconds: int = Field(default=600, gt=0)
    extra_networks: list[str] = Field(default_factory=list)
    env_defaults: dict[str, str] = Field(default_factory=dict)
    # hostname -> IP map emitted as --add-host flags at sandbox create
    # (EMB-28: lets browser-capable sandboxes reach an externally deployed
    # app by its real vhost name). The 'dind' alias is orchestrator-owned.
    extra_hosts: dict[str, str] = Field(default_factory=dict)

    @field_validator("extra_hosts")
    @classmethod
    def _validate_extra_hosts(cls, v: dict[str, str]) -> dict[str, str]:
        for host, ip in v.items():
            if not _HOSTNAME_PATTERN.fullmatch(host):
                raise ValueError(f"extra_hosts: invalid hostname {host!r}")
            if host == "dind":
                raise ValueError("extra_hosts: 'dind' is reserved for the orchestrator")
            try:
                ipaddress.ip_address(ip)
            except ValueError as exc:
                raise ValueError(f"extra_hosts: value for {host!r} must be an IP literal, got {ip!r}") from exc
        return v

    @field_validator("env_defaults")
    @classmethod
    def _env_defaults_allowed(cls, v: dict[str, str]) -> dict[str, str]:
        # #544: the env-var API's check, the variable name included.
        # SandboxManager.create drops a refused key from stored rows too, but
        # only with a log line: refuse it here with a 422 naming the key.
        for key, value in v.items():
            refusal = env_override_refusal(key, value)
            if refusal is not None:
                raise ValueError(f"env_defaults: {refusal}")
        return v

    # #553: the isolation fields take only the safe defaults. SandboxManager.create
    # checks again, so a row written before this or around the API fails closed.
    @field_validator(*ISOLATION_FIELDS)
    @classmethod
    def _validate_isolation_field(cls, v: Any, info: ValidationInfo) -> Any:
        problem = field_problem(str(info.field_name), v)
        if problem is not None:
            raise ValueError(problem)
        return v


class ContextConfigRequest(BaseModel):
    # #750: a field this route does not know is refused (422 naming it), never dropped with a 200 that changed
    # nothing: a misspelled or removed field would otherwise look saved.
    model_config = ConfigDict(extra="forbid")

    system_context: str = ""
    assistant_context: str = ""


class BudgetConfigRequest(BaseModel):
    # #750: a field this route does not know is refused (422 naming it), never dropped with a 200 that changed
    # nothing: a misspelled or removed field would otherwise look saved.
    model_config = ConfigDict(extra="forbid")

    max_budget_per_job_usd: float | None = Field(None, gt=0)
    daily_cap_usd: float | None = Field(None, gt=0)
    monthly_cap_usd: float | None = Field(None, gt=0)
    rate_limit_per_author_per_hour: int | None = Field(None, ge=1)
    overrun_mode: str | None = Field(None, pattern="^(soft|hard)$")


class BudgetConfigResponse(BaseModel):
    max_budget_per_job_usd: float
    daily_cap_usd: float
    monthly_cap_usd: float
    rate_limit_per_author_per_hour: int
    overrun_mode: str


# --- Agent Definitions ---

_AGENT_TYPE_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")


class AgentCreateRequest(ServableFields):
    type: str = Field(..., min_length=1, max_length=50)
    description: str
    model: str
    tools: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    system_prompt: str = ""
    # RAV-604: expose the full agent_definitions surface so non-code agents
    # are creatable via the API. None = defer to the resolver's global
    # defaults; values mirror embry0/agents/resolver.py's vocabularies.
    execution_mode: str | None = Field(default=None, pattern="^(sdk|cli)$")
    auth_mode: str | None = Field(default=None, pattern="^(api_key|oauth)$")
    mcp_servers: dict[str, Any] = Field(default_factory=dict)
    display_name: str = Field(default="", max_length=DISPLAY_NAME_MAX)
    avatar: str = "golem"
    color: str = "slate"
    tagline: str = Field(default="", max_length=TAGLINE_MAX)
    # The skills triage may add to this agent, each from a source its skills
    # already load (docs/api.md, Agents). Catalog names, each once.
    triage_may_add_skills: list[Any] = Field(default_factory=list)
    # Where the guild hall draws it, and the task the guild can give it: null
    # none, "" one that names no template, else that template (#167).
    station: Any = "desk"
    quest_template: Any = None
    # What a job lets it do beyond its tools (#395): ["coder"] runs it on the developer node.
    roles: Any = Field(default_factory=list)

    @field_validator("triage_may_add_skills")
    @classmethod
    def _triage_may_add(cls, v: list[Any]) -> list[str]:
        return checked_triage_may_add(v)

    @field_validator("roles")
    @classmethod
    def _roles(cls, v: Any) -> list[str]:
        return checked_roles(v)

    @field_validator("station")
    @classmethod
    def _station(cls, v: Any) -> str:
        return checked_station(v)

    @field_validator("quest_template")
    @classmethod
    def _quest_template(cls, v: Any) -> str | None:
        return checked_quest_template(v)

    @field_validator("type")
    @classmethod
    def validate_agent_type(cls, v: str) -> str:
        if not _AGENT_TYPE_PATTERN.fullmatch(v):
            msg = "type must be lowercase alphanumeric with hyphens/underscores"
            raise ValueError(msg)
        # A row named after a fixed node is placeable in a template but runs
        # that node, never generic_agent; the scaffolding names are no agent.
        reserved = FIXED_NODE_TYPES | {"__start__", "__end__"}
        if v in reserved:
            msg = f"type {v!r} is reserved for a fixed pipeline node; reserved: {sorted(reserved)}"
            raise ValueError(msg)
        return v

    @field_validator("avatar")
    @classmethod
    def _avatar(cls, v: str) -> str:
        return validate_avatar(v)

    @field_validator("color")
    @classmethod
    def _color(cls, v: str) -> str:
        return validate_color(v)

    @model_validator(mode="after")
    def _tools_in_catalog(self) -> "AgentCreateRequest":
        # A tool embry0 does not gate cannot be granted (GET /tools lists the ones it does).
        check_agent_tools(self.type, self.tools, mcp_servers=self.mcp_servers)
        return self


class AgentUpdateRequest(ServableFields):
    description: str | None = None
    model: str | None = None
    tools: list[str] | None = None
    skills: list[str] | None = None
    system_prompt: str | None = None
    execution_mode: str | None = Field(default=None, pattern="^(sdk|cli)$")
    auth_mode: str | None = Field(default=None, pattern="^(api_key|oauth)$")
    mcp_servers: dict[str, Any] | None = None
    display_name: str | None = Field(default=None, max_length=DISPLAY_NAME_MAX)
    avatar: str | None = None
    color: str | None = None
    tagline: str | None = Field(default=None, max_length=TAGLINE_MAX)
    # Not nullable: [] lets triage add none (the route refuses an explicit null).
    triage_may_add_skills: list[Any] | None = None
    # Not nullable either (the route refuses an explicit null); quest_template's
    # null takes the agent's task out of the guild (#167).
    station: Any = None
    quest_template: Any = None
    # Not nullable (the route refuses an explicit null): [] holds none (#395).
    roles: Any = None

    @field_validator("triage_may_add_skills")
    @classmethod
    def _triage_may_add(cls, v: list[Any] | None) -> list[str] | None:
        return None if v is None else checked_triage_may_add(v)

    @field_validator("roles")
    @classmethod
    def _roles(cls, v: Any) -> list[str] | None:
        return None if v is None else checked_roles(v)

    @field_validator("station")
    @classmethod
    def _station(cls, v: Any) -> str | None:
        return None if v is None else checked_station(v)

    @field_validator("quest_template")
    @classmethod
    def _quest_template(cls, v: Any) -> str | None:
        return checked_quest_template(v)

    @field_validator("avatar")
    @classmethod
    def _avatar(cls, v: str | None) -> str | None:
        return None if v is None else validate_avatar(v)

    @field_validator("color")
    @classmethod
    def _color(cls, v: str | None) -> str | None:
        return None if v is None else validate_color(v)


# --- Skills ---


class SkillSourceCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=40)
    # Only the builtin `local` source is inline; operators write its skills through /skills/inline.
    kind: str = Field(pattern="^(git|path)$")
    url: str = Field(default="", max_length=2000)
    ref: str = Field(default="", max_length=255)
    enabled: bool = True
    credential_id: str | None = Field(default=None, description="reserved; any value is refused in this release")

    @field_validator("credential_id")
    @classmethod
    def _reserved(cls, v: str | None) -> str | None:
        if v is not None:
            raise ValueError("credential_id is reserved: skill sources are public in this release")
        return v


class SkillSourcePatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ref: str | None = Field(default=None, max_length=255)
    enabled: bool | None = None


class InlineSkillRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=500)
    body: str = Field(max_length=64 * 1024)

    @field_validator("description", "body")
    @classmethod
    def _no_nul(cls, v: str, info: ValidationInfo) -> str:
        # Postgres text cannot hold a NUL byte; refusing it here keeps it a 422, not a 500.
        if "\x00" in v:
            raise ValueError(f"{info.field_name} must not contain a NUL byte")
        return v


# --- Pipeline Templates ---


class _TemplateWriteRequest(ServableFields):
    """#468: a template carries its models on its steps, not in a side map.

    ``agent_models`` used to be accepted and stored, and nothing read it. A
    request that still sends it is refused rather than silently ignored.
    """

    @model_validator(mode="before")
    @classmethod
    def _refuse_agent_models(cls, data: Any) -> Any:
        if isinstance(data, dict) and "agent_models" in data:
            raise ValueError(
                "agent_models is not a template field: set the model on the step's config.model "
                "in graph_definition, or per job with POST /jobs agent_models"
            )
        return data


class _TemplateBehaviour(BaseModel):
    """What a template's row says about its jobs (#167, ``embry0.workflows.row_behaviour``): each value is
    checked here, so a malformed one is a 422 naming its field. Whether ``leader_agent`` names an agent is the
    route's check."""

    @field_validator("job_kind", check_fields=False)
    @classmethod
    def _job_kind(cls, v: Any) -> str | None:
        return checked_job_kind(v)

    @field_validator("delivers", check_fields=False)
    @classmethod
    def _delivers(cls, v: Any) -> str | None:
        return None if v is None else checked_delivers(v)

    @field_validator("leader_agent", check_fields=False)
    @classmethod
    def _leader_agent(cls, v: Any) -> str | None:
        return checked_leader_agent(v)

    @field_validator("name", check_fields=False)
    @classmethod
    def _name(cls, v: Any) -> Any:
        # A pipeline the code defines already owns its name (row_behaviour.WORKFLOW_PIPELINES).
        problem = template_name_problem(v) if isinstance(v, str) else None
        if problem:
            raise ValueError(problem)
        return v


class TemplateCreateRequest(_TemplateWriteRequest, _TemplateBehaviour):
    name: str = Field(..., min_length=1, max_length=100)
    description: str = ""
    graph_definition: dict[str, Any]
    sandbox_profile: str | None = None
    # RAV-601: at most one template per kind is that kind's default route
    # (DB partial unique index enforces the at-most-one).
    default_for_kind: str | None = Field(default=None, pattern="^(code|research|analysis|ops)$")
    # #167: a job that names it skips triage; triage is offered it; the kind its jobs are
    # recorded as; what they deliver; who leads them.
    fixed_route: bool = False
    offered_to_triage: bool = True
    job_kind: Any = None
    delivers: Any = ""
    leader_agent: Any = None


class TemplateUpdateRequest(_TemplateWriteRequest, _TemplateBehaviour):
    name: str | None = None
    description: str | None = None
    graph_definition: dict[str, Any] | None = None
    sandbox_profile: str | None = None
    default_for_kind: str | None = Field(
        default=None,
        pattern="^(code|research|analysis|ops)$",
        description="the kind this template is the default route for; an explicit null clears it, an absent field keeps it",
    )
    # #167. An absent field keeps the column; job_kind's and leader_agent's explicit null clears it, and
    # delivers' "" does. fixed_route, offered_to_triage and delivers are never null (the route refuses it).
    fixed_route: bool | None = None
    offered_to_triage: bool | None = None
    job_kind: Any = None
    delivers: Any = None
    leader_agent: Any = None


class TemplateDuplicateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str) -> str:
        problem = template_name_problem(v)
        if problem:
            raise ValueError(problem)
        return v


# --- Integration Config ---

#: A Microsoft Entra or Teams app catalog id.
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: The Teams app manifest's limits for a bot's short name and short description.
TEAMS_BOT_NAME_MAX = 30
TEAMS_BOT_SHORT_DESCRIPTION_MAX = 80


def https_origin(value: str) -> str:
    """``value`` as an HTTPS origin, ``https://<host>[:<port>]`` with its host lowercased; "" when it is blank.

    The bot's own hostname (question cards, D10): the messaging endpoint and the card images are published under
    it, so a path, a query, a fragment or credentials in it are refused rather than dropped. The message never
    repeats the value.
    """
    text = value.strip()
    if not text:
        return ""
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "https" or not parsed.hostname or any(c.isspace() for c in text):
        raise ValueError("bot_public_base_url is an https:// address with a host, such as https://bot.example.com")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("bot_public_base_url must not carry credentials, a query or a fragment")
    if parsed.path not in ("", "/"):
        raise ValueError("bot_public_base_url is an origin only: no path after the host")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("bot_public_base_url has a port that is not a number from 0 to 65535") from None
    host = parsed.hostname if ":" not in parsed.hostname else f"[{parsed.hostname}]"
    return f"https://{host}" + (f":{port}" if port is not None else "")


class IntegrationConfigUpdate(BaseModel):
    # #750: a field this route does not know is refused (422 naming it), never dropped with a 200 that changed
    # nothing: a misspelled or removed field would otherwise look saved.
    model_config = ConfigDict(extra="forbid")

    trigger_labels: list[str] | None = None
    webhook_secret: str | None = None
    slack_webhook_url: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    webhook_notify_url: str | None = None
    webhook_notify_secret: str | None = None
    # #157: Linear was env-only and unreachable from Settings.
    linear_api_key: str | None = None
    linear_webhook_secret: str | None = None
    linear_repo_map: str | None = None
    # Question cards (spec 2026-12-10, section 6): embry0's own Teams bot, its ids from the operator's Entra app and
    # Teams app catalog, and its hostname. "" clears a field; an empty name or description reads as the default.
    teams_app_id: str | None = None
    teams_tenant_id: str | None = None
    teams_catalog_app_id: str | None = None
    bot_public_base_url: str | None = None
    teams_bot_name: str | None = Field(default=None, max_length=TEAMS_BOT_NAME_MAX)
    teams_bot_short_description: str | None = Field(default=None, max_length=TEAMS_BOT_SHORT_DESCRIPTION_MAX)

    @field_validator("teams_app_id", "teams_tenant_id", "teams_catalog_app_id")
    @classmethod
    def _teams_id(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is None or not v.strip():
            return None if v is None else ""
        if not _GUID.fullmatch(v.strip()):
            raise ValueError(f"{info.field_name} is a GUID, 8-4-4-4-12 hexadecimal digits; empty clears it")
        return v.strip().lower()

    @field_validator("bot_public_base_url")
    @classmethod
    def _bot_origin(cls, v: str | None) -> str | None:
        return None if v is None else https_origin(v)

    @field_validator("teams_bot_name", "teams_bot_short_description")
    @classmethod
    def _teams_text(cls, v: str | None, info: ValidationInfo) -> str | None:
        if v is None:
            return None
        refuse_unprintable(v, what=str(info.field_name))
        return v.strip()


# --- Provider Config ---


class ProviderConfigUpdate(BaseModel):
    # #750: a field this route does not know is refused (422 naming it), never dropped with a 200 that changed
    # nothing: a misspelled or removed field would otherwise look saved.
    model_config = ConfigDict(extra="forbid")

    # RAV-1239: provider_mode/ollama_base_url removed — no execution path
    # ever read them (the DB columns remain, ignored, for ledger reasons).
    model_heavy: str | None = None
    model_medium: str | None = None
    model_light: str | None = None
    # #465: the model every agent runs on unless a pipeline template or the
    # job itself names another; "" clears it. The API layer refuses an id
    # outside the catalog, and one that is disabled.
    default_model: str | None = None
    # RAV-1297: catalog model ids disabled for agent selection. The API
    # layer enforces the interlock: only known catalog models, and never a
    # model currently assigned to a tier.
    disabled_models: list[str] | None = None
    # Provider fallback (spec 2026-10-25): catalogue models, in order, an
    # agent runs on when its own model's provider has no usable account; []
    # turns it off. The API layer refuses an unknown, unpriced, chat-only,
    # disabled or repeated id. A custom/<model> of the operator's own server
    # is allowed too (local models), priced at $0.
    fallback_models: list[str] | None = None
    # Moved to the settings document's local_models section (#174): kept only so
    # a request that still sends it, with any value, null included, is refused
    # with a 422 naming where it went (any type, so no other check answers first).
    local_max_runs: Any = None
    # Moved to the settings document's background_models section (#164): kept
    # only so a request that still sends it, with any value, null included, is
    # refused with a 422 naming where it went, instead of being dropped.
    watcher_local_model: Any = None


# --- QA Presign ---


class QAPresignBatchRequest(BaseModel):
    """Request a batch of presigned URLs for a QA attempt's artifacts.

    The orchestrator validates the sandbox token and returns URLs scoped
    to <job_id>/<attempt_n>/. The sandbox cannot mint URLs outside its
    own prefix.
    """

    model_config = ConfigDict(extra="forbid")

    sandbox_token: str = Field(min_length=16, max_length=128)
    # Each entry is a relative path under the attempt prefix
    # (e.g., "result.json", "screenshots/login.png").
    paths: list[str] = Field(min_length=1, max_length=64)
    expires_seconds: int = Field(default=3600, ge=60, le=21600)
    direction: Literal["put", "get"] = "put"

    @field_validator("paths")
    @classmethod
    def _paths_are_safe(cls, paths: list[str]) -> list[str]:
        for p in paths:
            if not _SAFE_QA_PATH.fullmatch(p):
                raise ValueError(
                    f"Unsafe path {p!r}: must be slash-separated alnum/._:- "
                    f"segments, no leading/trailing slash, no '..'."
                )
            if ".." in p.split("/"):
                raise ValueError(f"Unsafe path {p!r}: '..' segment not allowed")
        return paths


class QAPresignedURL(BaseModel):
    path: str
    url: str


class QAPresignBatchResponse(BaseModel):
    bucket: str
    prefix: str  # "<job_id>/<attempt_n>/"
    expires_at: str  # ISO 8601
    urls: list[QAPresignedURL]
