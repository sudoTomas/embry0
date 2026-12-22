"""The needs list: what embry0 still needs to maintain an owner (ADR 0011).

Discovery stores one fact row per repository. A need is the reading of
those rows a person acts on: the repositories not registered, the ones
whose webhook does not point here, the ones nothing watches. Each need
names its kind from a closed vocabulary, the repositories it covers and
the one action that answers it. Needs are derived, never stored as
opinions: every finished run derives them again, and only a person's
answer (dismissed) is kept across runs, keyed by owner, kind and the set
of repositories. A read derives nothing; see :meth:`OrgNeedsService.read`.

Each open need is also a healing case with origin ``org``, so the one list
of things awaiting a decision shows them next to the watcher's drafts.
Closing that case anywhere is the same answer as dismissing the need.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from typing import Any, Protocol

import structlog

logger = structlog.get_logger(__name__)

KINDS = (
    "not_registered",
    "no_webhook",
    "org_hook_inert",
    "onboarding_candidate",
    "not_watched",
    "no_qa_config",
    "access_limited",
    "env_values_needed",
    "no_log_source",
    "no_deploy_marker",
    "count_gap",
    "hook_origin_unknown",
    "repo_vanished",
    "verify_repository_registered",
)
ACTIONS = ("register", "hook", "onboard", "watch", "deactivate", "setting", "credential", "none")
#: The needs never drawn for a verify repository (spec 2026-12-10, section 17), which is never a job's repository:
#: those whose action sets one up as a job's and is refused on it (register, onboard, its QA config, watch), and
#: those that only serve a job's repository (a webhook for intake, logs and a deploy marker to watch, environment
#: values for jobs, discovery's credential reading it). ``verify_repository_registered`` proposes deactivating one
#: registered before a layer named it.
NOT_FOR_A_VERIFY_REPOSITORY = frozenset(
    {
        "not_registered",
        "onboarding_candidate",
        "no_qa_config",
        "not_watched",
        "no_webhook",
        "no_log_source",
        "no_deploy_marker",
        "env_values_needed",
        "access_limited",
    }
)
STATUSES = ("open", "done", "dismissed")

WEBHOOK_URL_SETTING = "WEBHOOK_PUBLIC_URL"

# How long a read's catch-up waits for the owner's lock. A waiter holds a
# pooled connection, so the wait is bounded rather than open-ended.
READ_LOCK_WAIT_SECONDS = 5.0


@dataclass(frozen=True)
class Need:
    """One need as derived from facts; the row adds id, status and case."""

    kind: str
    title: str
    detail: str
    repos: tuple[str, ...]
    action: dict[str, Any] = field(default_factory=lambda: {"type": "none", "params": {}})

    @property
    def signature(self) -> str:
        return repos_signature(self.repos)


def repos_signature(repos: tuple[str, ...] | list[str]) -> str:
    """The identity of a need across runs: its kind's repositories, as a set."""
    joined = "\n".join(sorted({r.lower() for r in repos}))
    return hashlib.sha256(joined.encode()).hexdigest()[:16]


def _n(count: int, noun: str = "repository", plural: str = "repositories") -> str:
    return f"{count} {noun if count == 1 else plural}"


def _action(kind: str, **params: Any) -> dict[str, Any]:
    return {"type": kind, "params": params}


#: The kinds whose action names repositories, by the parameter that maps each one to what it lacks or holds.
_PER_REPO_PARAMS = {"access_limited": "missing", "env_values_needed": "keys", "hook_origin_unknown": "hosts_by_repo"}
#: The kinds whose action also carries one value gathered from several repositories at once: that parameter, and the
#: per-repository map it is gathered from, so a narrowed need gathers it again from the repositories it keeps.
_GATHERED_PARAMS = {"hook_origin_unknown": ("hosts", "hosts_by_repo")}


def contents_unread(facts: Mapping[str, Any]) -> bool:
    """Whether discovery could not read what a repository's contents hold: its root listing refused (``root_visible``
    false) or met an outage (null, #583), or a read under it met one (``contents_unread``, the package.json or a
    static directory). Something to boot, a UI, the manifests are then unknown, not absent (#625), and no need is
    drawn from them. A row without ``root_visible`` was not listed at all: one only the webhook receiver wrote, or one
    discovery skipped."""
    return ("root_visible" in facts and facts["root_visible"] is not True) or facts.get("contents_unread") is True


#: What to check on an organization hook discovery read as inert, from a run that did not record what is wrong with it.
_INERT_HOOK_CHECKS = (
    "it is switched off, does not send issues, issue_comment and pull_request events, or posts them as form data "
    "rather than JSON"
)


def _hook_fixes(hook: Mapping[str, Any]) -> str:
    """What to change on one organization hook discovery read as inert (:func:`org_discovery.hook_faults`)."""
    fixes = []
    if hook.get("active") is False:
        fixes.append("is switched off (switch it on)")
    missing = [str(event) for event in hook.get("missing_events") or []]
    if missing:
        fixes.append(f"does not send {', '.join(missing)} events (add them)")
    if hook.get("content_type") != "json":
        fixes.append("posts form data (set its content type to application/json)")
    said = ", ".join(fixes[:-1]) + (" and " if len(fixes) > 1 else "") + fixes[-1] if fixes else "delivers"
    return f"hook {hook.get('id')} {said}"


def need_text(kind: str, repos: Sequence[str], action: Mapping[str, Any]) -> tuple[str, str]:
    """A need's title and detail, from its kind, the repositories it covers and its action: the one place a need's
    words are written, by :func:`derive_needs` and again by :func:`narrow_need`, so a count in them is always the
    count of what the need names."""
    count = len(repos)
    params: Mapping[str, Any] = action.get("params") or {}
    if kind == "hook_origin_unknown":
        hosts = list(params.get("hosts") or [])
        seen = f" Their hooks deliver to {', '.join(sorted(hosts))}." if hosts else ""
        return (
            "Name the webhook URL of this deployment",
            f"{_n(count)} {'has' if count == 1 else 'have'} webhooks, and {WEBHOOK_URL_SETTING} is not set, so "
            f"whether one of them points at this deployment (a webhooks tunnel hostname, for example) is "
            f"unknown.{seen} Set {WEBHOOK_URL_SETTING} to the public URL forges deliver webhooks to, then run "
            "discovery again.",
        )
    if kind == "verify_repository_registered":
        return (
            f"Deactivate {_n(count, 'verify repository', 'verify repositories')}",
            "A settings layer names these as verify repositories of verification runs, which are never a job's "
            "repository, and embry0 holds an active registration of each: every run on one is refused while it "
            "is. Deactivating keeps the row and hides it.",
        )
    if kind == "not_registered":
        return (
            f"Register {_n(count)}",
            "embry0 has no row for these repositories, so no intake, QA or watching can be switched on for them.",
        )
    if kind == "no_webhook":
        return (
            f"Add the webhook to {_n(count)}",
            "Their webhooks are visible and none points at this deployment, so issues and pull requests there "
            "reach embry0 only through polling.",
        )
    if kind == "org_hook_inert":
        hooks = [hook for hook in params.get("hooks") or [] if isinstance(hook, Mapping)]
        wrong = "; ".join(_hook_fixes(hook) for hook in hooks) if hooks else _INERT_HOOK_CHECKS
        return (
            "Fix the organization webhook on GitHub",
            f"The organization's webhook points at this deployment and does not deliver what intake reads: {wrong}. "
            f"Until it does, issues and pull requests in {_n(count)} with no webhook of "
            f"{'its' if count == 1 else 'their'} own reach embry0 only through polling. The hook action adds no "
            "repository hook meanwhile: GitHub would send each event two times once the organization's is fixed. "
            "Fix it on GitHub, then run discovery again.",
        )
    if kind == "onboarding_candidate":
        return (
            f"Onboard {_n(count)}",
            "Each has something to run (a start script or a compose file) or a UI to serve, and no QA "
            "configuration yet; the onboard pipeline can analyze it and write one.",
        )
    if kind == "no_qa_config":
        return (
            f"Write QA configuration for {_n(count)}",
            "Registered, with no QA configuration and nothing discovered to boot or serve, so the configuration "
            "has to be written by hand.",
        )
    if kind == "not_watched":
        return (
            f"Add a disabled watcher stack to {_n(count)}",
            "Registered and runnable, but no watcher stack reads their logs, so nothing there is noticed until "
            "someone reports it.",
        )
    if kind == "no_log_source":
        return (
            f"Find a log source for {_n(count)}",
            "Registered and unwatched, and discovery found no start script or compose file, so there is no "
            "obvious service whose logs a watcher stack could read.",
        )
    if kind == "no_deploy_marker":
        return (
            f"Name a deploy marker for {_n(count)}",
            "Watched, but neither the stack nor the deployment names a deploy query, so a merged fix can never be "
            "confirmed as healed.",
        )
    if kind == "access_limited":
        missing: Mapping[str, Sequence[str]] = params.get("missing") or {}
        parts = sorted({name for names in missing.values() for name in names})
        return (
            f"Widen the credential for {_n(count)}",
            f"The credential cannot read their {' and '.join(parts)}, so discovery reports what it could not see "
            "as unknown rather than absent.",
        )
    if kind == "env_values_needed":
        keys: Mapping[str, Sequence[str]] = params.get("keys") or {}
        total = sum(len(v) for v in keys.values())
        return (
            f"Provide {_n(total, 'environment value', 'environment values')} for {_n(count)}",
            "Their env examples declare variables a sandbox would need, and embry0 holds no value for them yet, "
            "neither for the repository nor globally.",
        )
    if kind == "repo_vanished":
        return (
            f"Deactivate {_n(count)} no longer listed",
            "An earlier discovery run listed these repositories, the newest one did not, and a direct read of each "
            "on the forge confirmed it gone: not found, or now under another name. embry0 still holds each as an "
            "active registration. A repository is gone when it is deleted, transferred or renamed, and reads as "
            "not found when the credential can no longer see it; an archived one stays listed. Nothing is "
            "deactivated until a person says so: run the deactivate action, or dismiss this need when they are "
            "only out of the credential's sight.",
        )
    if kind == "count_gap":
        gap = dict(params)
        return (
            f"Account for {_n(abs(int(gap.get('gap') or 0)))} the counts disagree on",
            f"The owner record says {gap.get('owner_says')} repositories and the listing returned "
            f"{gap.get('listed')} ({gap.get('public', 0)} public, {gap.get('private', 0)} private, "
            f"{gap.get('internal', 0)} internal; {gap.get('forks', 0)} forks, {gap.get('archived', 0)} archived), "
            "and no reading of those counts explains the difference. A record larger than the listing is usually "
            "repositories the credential cannot see.",
        )
    raise ValueError(f"unknown need kind {kind!r}")


def narrow_need(need: Mapping[str, Any], keep: Callable[[str], bool]) -> dict[str, Any] | None:
    """``need`` (as :func:`need_response` answers it) as a reader who reads only the repositories ``keep`` passes sees
    it: its repositories, and what its action names of each, only those; a value its action gathers from several
    repositories (the webhook hosts) gathered again from those alone; its title and detail written again for them
    (:func:`need_text`). None when nothing of it is left to show: it names repositories and keeps none, or names
    none, a count of the owner's whole listing (``count_gap``)."""
    repos = [repo for repo in need["repos"] if keep(repo)]
    if not repos:
        return None
    action = dict(need["action"])
    params = dict(action.get("params") or {})
    per_repo = _PER_REPO_PARAMS.get(need["kind"])
    if per_repo is not None and isinstance(params.get(per_repo), Mapping):
        params[per_repo] = {repo: value for repo, value in params[per_repo].items() if keep(repo)}
    gathered = _GATHERED_PARAMS.get(need["kind"])
    if gathered is not None:
        name, source = gathered
        by_repo = params.get(source)
        # A need stored before the per-repository map existed cannot say whose each value is: it keeps none.
        params[name] = (
            sorted({value for values in by_repo.values() for value in values}) if isinstance(by_repo, Mapping) else []
        )
    action["params"] = params
    try:
        title, detail = need_text(need["kind"], repos, action)
    except ValueError:  # a kind this release does not write: its stored words stand, its repositories narrowed
        title, detail = need["title"], need["detail"]
    return {**need, "repos": repos, "action": action, "title": title, "detail": detail}


def derive_needs(
    owner: str,
    rows: list[dict[str, Any]],
    *,
    summary: dict[str, Any] | None = None,
    delivered: Sequence[str] = (),
    vanished: Sequence[dict[str, Any]] = (),
    verify_repository: Callable[[str], bool] | None = None,
) -> list[Need]:
    """Needs from the fact rows of one owner's newest discovery run.

    ``rows`` are that run's :meth:`OrgReposRepository.list_for_owner` rows;
    ``summary`` is its summary. Archived repositories need nothing. Each rule
    reads facts only; a fact the credential could not see (``None``) never
    counts as a yes or a no. ``delivered`` are repositories only the webhook
    receiver has recorded (ADR 0012): no run listed them, so each is not
    registered as far as embry0 knows, and nothing else is known of it.
    ``vanished`` are the rows an earlier run stamped, this one did not, and
    a direct read in this run confirmed gone: repositories that left the
    owner (ADR 0016). One embry0 still holds as an active registration is
    proposed for deactivation, never deactivated. ``verify_repository`` says whether a repository is a verify
    repository, for which no need of :data:`NOT_FOR_A_VERIFY_REPOSITORY` is drawn, and whose active registration is
    proposed for deactivation (``verify_repository_registered``).
    """
    by_kind: dict[str, list[str]] = {kind: [] for kind in KINDS}
    env_missing: dict[str, list[str]] = {}
    limited: dict[str, list[str]] = {}
    hosts: dict[str, list[str]] = {}
    # What discovery read of an inert organization hook: every row of a run records the same, so the first one says.
    inert_faults: list[Any] | None = None

    for row in rows:
        if row.get("archived"):
            continue
        repo = str(row["repo"])
        facts: dict[str, Any] = dict(row.get("facts") or {})
        registered = bool(facts.get("registered"))
        runnable = bool(facts.get("boot_hint"))
        has_ui = bool(facts.get("frontend"))
        if not registered:
            by_kind["not_registered"].append(repo)
        if facts.get("hooks_visible") is True:
            if facts.get("hook_present") is None:
                by_kind["hook_origin_unknown"].append(repo)
                hosts[repo] = sorted({str(h) for h in facts.get("hook_hosts") or []})
            elif facts.get("hook_present") is False and facts.get("org_hook") == "inert":
                # The hook action skips it while the organization's hook is inert (#596): that hook is what to fix.
                by_kind["org_hook_inert"].append(repo)
                if inert_faults is None and isinstance(facts.get("org_hook_faults"), list):
                    inert_faults = list(facts["org_hook_faults"])
            elif facts.get("hook_present") is False:
                by_kind["no_webhook"].append(repo)
        # What the root listing holds is unknown when it was not read (#625): no need is drawn from it.
        read = not contents_unread(facts)
        if not facts.get("qa_config") and read:
            # Something to boot, or a UI to serve (a static site has no start
            # script): the onboard pipeline can write the QA configuration.
            if runnable or has_ui:
                by_kind["onboarding_candidate"].append(repo)
            elif registered:
                by_kind["no_qa_config"].append(repo)
        if registered and not facts.get("watcher_stack") and read:
            if runnable:
                by_kind["not_watched"].append(repo)
            else:
                by_kind["no_log_source"].append(repo)
        if facts.get("watcher_stack") and facts.get("deploy_marker") is False:
            by_kind["no_deploy_marker"].append(repo)
        missing = [
            name
            for name, visible in (("contents", facts.get("root_visible")), ("hooks", facts.get("hooks_visible")))
            if visible is False
        ]
        if missing:
            limited[repo] = missing
            by_kind["access_limited"].append(repo)
        declared = facts.get("env_keys")
        if registered and isinstance(declared, list):
            have = {str(k) for k in facts.get("env_keys_set") or []}
            keys = [str(k) for k in declared if str(k) not in have]
            if keys:
                env_missing[repo] = keys
                by_kind["env_values_needed"].append(repo)

    listed = {repo.lower() for repo in by_kind["not_registered"]}
    by_kind["not_registered"].extend(repo for repo in delivered if repo.lower() not in listed)
    if verify_repository is not None:
        for kind in NOT_FOR_A_VERIFY_REPOSITORY:
            by_kind[kind] = [repo for repo in by_kind[kind] if not verify_repository(repo)]
        by_kind["verify_repository_registered"] = [
            str(row["repo"])
            for row in rows
            if not row.get("archived")
            and verify_repository(str(row["repo"]))
            and (row.get("facts") or {}).get("registered")
            and (row.get("facts") or {}).get("active")
        ]
    for row in vanished:
        facts = dict(row.get("facts") or {})
        if facts.get("registered") and facts.get("active"):
            by_kind["repo_vanished"].append(str(row["repo"]))

    needs: list[Need] = []

    def add(kind: str, action: dict[str, Any], repos: list[str] | None = None) -> None:
        chosen = tuple(sorted(by_kind[kind] if repos is None else repos))
        title, detail = need_text(kind, chosen, action)
        needs.append(Need(kind=kind, title=title, detail=detail, repos=chosen, action=action))

    if by_kind["hook_origin_unknown"]:
        add(
            "hook_origin_unknown",
            _action(
                "setting",
                setting=WEBHOOK_URL_SETTING,
                hosts=sorted({host for repo_hosts in hosts.values() for host in repo_hosts}),
                hosts_by_repo=dict(sorted(hosts.items())),
            ),
        )
    if by_kind["verify_repository_registered"]:
        add("verify_repository_registered", _action("deactivate"))
    if by_kind["not_registered"]:
        add("not_registered", _action("register"))
    if by_kind["no_webhook"]:
        add("no_webhook", _action("hook"))
    if by_kind["org_hook_inert"]:
        add("org_hook_inert", _action("none", hooks=inert_faults or []))
    if by_kind["onboarding_candidate"]:
        add("onboarding_candidate", _action("onboard"))
    if by_kind["no_qa_config"]:
        add("no_qa_config", _action("setting", setting="qa_config"))
    if by_kind["not_watched"]:
        add("not_watched", _action("watch"))
    if by_kind["no_log_source"]:
        add("no_log_source", _action("setting", setting="logql"))
    if by_kind["no_deploy_marker"]:
        add("no_deploy_marker", _action("setting", setting="deploy_logql"))
    if by_kind["access_limited"]:
        add("access_limited", _action("credential", missing={repo: names for repo, names in sorted(limited.items())}))
    if by_kind["env_values_needed"]:
        add(
            "env_values_needed",
            _action("setting", setting="environment", keys={repo: keys for repo, keys in sorted(env_missing.items())}),
        )
    if by_kind["repo_vanished"]:
        add("repo_vanished", _action("deactivate"))
    gap = (summary or {}).get("count_gap")
    if isinstance(gap, dict) and isinstance(gap.get("gap"), int) and gap["gap"] and not gap.get("explained_by"):
        add("count_gap", _action("credential" if gap["gap"] > 0 else "none", **gap), repos=[])
    return needs


class _NeedsRepo(Protocol):
    def owner_lock(self, owner: str, *, timeout: float | None = None) -> AbstractAsyncContextManager[bool]: ...

    async def synced_run(self, owner: str) -> str | None: ...

    async def mark_synced(self, owner: str, run_id: str) -> None: ...

    async def list_for_owner(self, owner: str) -> list[dict[str, Any]]: ...

    async def get(self, need_id: str) -> dict[str, Any] | None: ...

    async def upsert(self, owner: str, need: Need, *, run_id: str | None) -> dict[str, Any]: ...

    async def settle_missing(self, owner: str, keep_ids: list[str]) -> list[dict[str, Any]]: ...

    async def set_status(self, need_id: str, status: str) -> dict[str, Any] | None: ...

    async def set_case(self, need_id: str, case_id: str | None) -> dict[str, Any] | None: ...


class _FactsRepo(Protocol):
    async def list_for_owner(self, owner: str, *, include_archived: bool = True) -> list[dict[str, Any]]: ...

    async def list_runs(self, owner: str, *, limit: int = 20) -> list[dict[str, Any]]: ...


class _Cases(Protocol):
    async def get(self, case_id: str) -> dict[str, Any] | None: ...

    async def open_case(self, **kw: Any) -> Any: ...

    async def close(self, case_id: str, **kw: Any) -> Any: ...


def need_response(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "detail": row["detail"],
        "repos": list(row.get("repos") or []),
        "action": dict(row.get("action") or {"type": "none", "params": {}}),
        "status": row["status"],
        "case_id": row.get("case_id"),
    }


class OrgNeedsService:
    """Derive, store and answer the needs of one owner.

    Every write runs under the owner's lock (``owner_lock`` of the needs
    repository, a Postgres advisory transaction lock), so two orchestrator
    processes, one syncing the run it just finished and one whose read
    catches up, never both file a case for one need.
    """

    def __init__(
        self, needs: _NeedsRepo, facts: _FactsRepo, cases: _Cases | None = None, *, settings: Any = None
    ) -> None:
        """``settings`` is the settings store whose verification-run sections name the verify repositories, for
        which no need that sets a repository up is drawn (:data:`NOT_FOR_A_VERIFY_REPOSITORY`). Production passes it
        (``api.v1.org_needs.needs_service``); without it every repository is an ordinary one."""
        self._needs = needs
        self._facts = facts
        self._cases = cases
        self._settings = settings

    async def sync(self, owner: str) -> dict[str, Any]:
        """Bring the stored needs in line with the newest discovery run; the
        discovery completion path calls this when a run finishes.

        Needs are derived only when the newest run finished: while one runs,
        or after one failed, the fact rows mix two runs, and the needs stay
        as the last finished run left them. A stored need keeps its status
        and case; one no longer derived is settled as done and its case
        closed; an open need without a live case gets one. Idempotent: a
        second sync of the same run files nothing.
        """
        owner = owner.lower()
        async with self._needs.owner_lock(owner):
            await self._sync_locked(owner)
        return await self.listing(owner)

    async def read(self, owner: str, *, keep: Callable[[str], bool] | None = None) -> dict[str, Any]:
        """The needs as stored, for a page or a tool. It writes nothing,
        except one catch-up per run: when the newest run finished and its
        needs were never synced (it finished before this code existed, or its
        sync failed), the read syncs it. A read that finds a sync under way
        in another process waits for it, at most READ_LOCK_WAIT_SECONDS, and
        then answers with what is stored. With ``keep``, each need is narrowed to
        the repositories it passes (:func:`narrow_need`) before the counts.
        """
        owner = owner.lower()
        if await self._behind(owner):
            async with self._needs.owner_lock(owner, timeout=READ_LOCK_WAIT_SECONDS) as held:
                if held and await self._behind(owner):
                    await self._sync_locked(owner)
        return await self.listing(owner, keep=keep)

    async def listing(self, owner: str, *, keep: Callable[[str], bool] | None = None) -> dict[str, Any]:
        """The stored needs and their counts per status; ``run_id`` is the run
        they were synced from. Read-only: an open need whose case a person
        closed elsewhere reads as dismissed, and the next sync records it.
        With ``keep``, each need narrowed to the repositories it passes, and
        one with none left out (:func:`narrow_need`), before the counts."""
        owner = owner.lower()
        needs = [need_response(r) for r in await self._needs.list_for_owner(owner)]
        if keep is not None:
            needs = [shown for need in needs if (shown := narrow_need(need, keep)) is not None]
        for need in needs:
            if need["status"] == "open" and await self._case_closed(need["case_id"]):
                need["status"] = "dismissed"
        counts = {status: sum(1 for n in needs if n["status"] == status) for status in STATUSES}
        return {"owner": owner, "run_id": await self._needs.synced_run(owner), "needs": needs, "counts": counts}

    async def dismiss(self, owner: str, need_id: str) -> dict[str, Any] | None:
        async with self._needs.owner_lock(owner.lower()):
            row = await self._owned(owner, need_id)
            if row is None:
                return None
            if row["status"] == "dismissed":
                return need_response(row)
            await self._close_case(row, "cancelled", "Dismissed from the needs list")
            updated = await self._needs.set_status(need_id, "dismissed") or row
            return need_response(updated)

    async def reopen(self, owner: str, need_id: str) -> dict[str, Any] | None:
        """Open the need again with a live case. A need still stored as open
        whose case was closed elsewhere gets a new case too."""
        async with self._needs.owner_lock(owner.lower()):
            row = await self._owned(owner, need_id)
            if row is None:
                return None
            if row["status"] != "open":
                row = await self._needs.set_status(need_id, "open") or row
            updated = await self._ensure_case(owner.lower(), row)
            return need_response(updated)

    async def _newest_finished(self, owner: str) -> dict[str, Any] | None:
        """The newest run when it finished, else None (running or failed)."""
        runs = await self._facts.list_runs(owner, limit=1)
        return runs[0] if runs and runs[0].get("status") == "done" else None

    async def _behind(self, owner: str) -> bool:
        """Whether the newest run finished and the needs were never synced from it."""
        newest = await self._newest_finished(owner)
        return newest is not None and newest["id"] != await self._needs.synced_run(owner)

    async def _sync_locked(self, owner: str) -> None:
        await self._answer_closed_cases(owner)
        newest = await self._newest_finished(owner)
        if newest is not None:
            await self._derive(owner, newest)
            await self._needs.mark_synced(owner, newest["id"])

    async def _derive(self, owner: str, run: dict[str, Any]) -> None:
        # Fact rows are one per repository, stamped with the run that last saw
        # it. A repository this run did not list is read only by the vanished
        # rule (ADR 0016), and only once this run confirmed it gone with a
        # direct read (``vanished_run``): the listing can miss one that is
        # still there. A row no run has stamped is the webhook receiver's
        # (ADR 0012): the forge delivered for a repository before any run
        # listed it.
        facts = await self._facts.list_for_owner(owner)
        rows = [r for r in facts if r.get("run_id") == run["id"]]
        current = {str(r["repo"]).lower() for r in rows}
        delivered = [
            str(r["repo"]) for r in facts if r.get("run_id") is None and not (r.get("facts") or {}).get("registered")
        ]
        vanished = [
            r
            for r in facts
            if r.get("run_id") not in (None, run["id"])
            and str(r["repo"]).lower() not in current
            and (r.get("facts") or {}).get("vanished_run") == run["id"]
        ]
        kept: list[str] = []
        verify_repository = await self._verify_repositories()
        for need in derive_needs(
            owner,
            rows,
            summary=run.get("summary") or {},
            delivered=delivered,
            vanished=vanished,
            verify_repository=verify_repository,
        ):
            row = await self._needs.upsert(owner, need, run_id=run["id"])
            kept.append(row["id"])
            if row["status"] == "done":
                row = await self._needs.set_status(row["id"], "open") or row
            if row["status"] == "open":
                await self._ensure_case(owner, row)
        for settled in await self._needs.settle_missing(owner, kept):
            await self._close_case(settled, "self_resolved", "Rediscovery no longer finds this need")

    async def _verify_repositories(self) -> Callable[[str], bool] | None:
        """Whether a repository is a verify repository, as the settings read now (spec 2026-12-10, section 17)."""
        if self._settings is None:
            return None
        from embry0.workflows.verification_runs.config import is_named, verify_repositories

        names = verify_repositories(await self._settings.snapshot())
        return lambda repo: is_named(names, repo)

    async def _answer_closed_cases(self, owner: str) -> None:
        """An open need whose case a person closed elsewhere (rejected on the
        Proposals list, closed through the API) is dismissed: closing the case
        and dismissing the need are the same answer, kept across runs."""
        for row in await self._needs.list_for_owner(owner):
            if row["status"] == "open" and await self._case_closed(row.get("case_id")):
                await self._needs.set_status(row["id"], "dismissed")
                logger.info("org_need_dismissed_by_case", owner=owner, need_id=row["id"], case_id=row["case_id"])

    async def _case_closed(self, case_id: str | None) -> bool:
        if self._cases is None or not case_id:
            return False
        case = await self._cases.get(case_id)
        return case is not None and case.get("stage") == "closed"

    async def get(self, owner: str, need_id: str) -> dict[str, Any] | None:
        """One of ``owner``'s needs as stored, or None."""
        row = await self._owned(owner, need_id)
        return need_response(row) if row is not None else None

    async def _owned(self, owner: str, need_id: str) -> dict[str, Any] | None:
        row = await self._needs.get(need_id)
        if row is None or str(row.get("owner", "")).lower() != owner.lower():
            return None
        return row

    async def _ensure_case(self, owner: str, row: dict[str, Any]) -> dict[str, Any]:
        """An open need has one open case; a closed predecessor becomes its parent."""
        if self._cases is None:
            return row
        parent: str | None = None
        if row.get("case_id"):
            existing = await self._cases.get(row["case_id"])
            if existing is not None and existing.get("stage") != "closed":
                return row
            parent = row["case_id"] if existing is not None else None
        repos = list(row.get("repos") or [])
        opened = await self._cases.open_case(
            # One repository: the case is filed on it. Several, or none (a
            # count gap): on the owner, which the dashboard links to the
            # organization page instead of a repository.
            repo=repos[0] if len(repos) == 1 else owner,
            origin="org",
            title=row["title"],
            note=row["detail"],
            fingerprint=f"org:{owner}:{row['kind']}:{repos_signature(repos)}",
            parent_case_id=parent,
        )
        case_id = str(opened["id"])
        logger.info("org_need_case_opened", owner=owner, need_id=row["id"], kind=row["kind"], case_id=case_id)
        return await self._needs.set_case(row["id"], case_id) or {**row, "case_id": case_id}

    async def _close_case(self, row: dict[str, Any], resolution_path: str, note: str) -> None:
        if self._cases is None or not row.get("case_id"):
            return
        case = await self._cases.get(row["case_id"])
        if case is None or case.get("stage") == "closed":
            return
        await self._cases.close(row["case_id"], resolution_path=resolution_path, note=note)
