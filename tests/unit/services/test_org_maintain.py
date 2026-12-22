"""What it takes to maintain each repository, from facts by rules (ADR 0015)."""

from __future__ import annotations

from typing import Any

import pytest

from embry0.services.org_maintain import (
    RULES,
    STEP_ORDER,
    Reading,
    current_runs,
    hint_for,
    maintain_hint,
)
from embry0.services.org_needs import ACTIONS, derive_needs

HOOKS_OK = {"hooks": True}

# A repository embry0 maintains fully: every rule that asks for a step is quiet.
MAINTAINED: dict[str, Any] = {
    "root_visible": True,
    "hooks_visible": True,
    "hook_present": True,
    "registered": True,
    "active": True,
    "qa_config": True,
    "watcher_stack": True,
    "deploy_marker": True,
    "boot_hint": "npm run dev",
    "frontend": True,
    "env_keys": ["TOKEN"],
    "env_keys_set": ["TOKEN"],
}

# A repository discovery read and embry0 does not know: visible, hooked elsewhere, nothing to run.
UNKNOWN: dict[str, Any] = {
    "root_visible": True,
    "hooks_visible": True,
    "hook_present": True,
    "registered": False,
    "qa_config": False,
    "watcher_stack": False,
    "boot_hint": None,
    "frontend": False,
    "env_keys": [],
}


def _row(
    repo: str = "acme/web", *, run_id: str | None = "odr-1", archived: bool = False, **facts: Any
) -> dict[str, Any]:
    return {"owner": "acme", "repo": repo, "run_id": run_id, "archived": archived, "facts": facts}


# One fact fixture per rule: (row, access, current runs, the step it asks for, a clause it says).
CASES: dict[str, tuple[dict[str, Any], dict[str, Any], frozenset[str] | None, str | None, str]] = {
    "archived": (_row(archived=True, skipped="archived"), HOOKS_OK, None, None, "Archived"),
    # The repository a settings layer names as a verification run's workflow_repository (read with verify=True).
    "verify_repository": (_row(**MAINTAINED), HOOKS_OK, None, None, "The verify repository of verification runs"),
    # The same, registered and active before a layer named it.
    "verify_repository_registered": (
        _row(**{**MAINTAINED, "registered": True, "active": True}),
        HOOKS_OK,
        None,
        "deactivate",
        "registered, which refuses every run on it",
    ),
    "not_listed": (
        _row(run_id="odr-1", **MAINTAINED),
        HOOKS_OK,
        frozenset({"odr-2"}),
        None,
        "Not listed by the latest discovery run",
    ),
    "delivered_unregistered": (
        _row(run_id=None, registered=False, webhook_events=2),
        HOOKS_OK,
        frozenset({"odr-1"}),
        "register",
        "known only from its webhook deliveries",
    ),
    "delivered_registered": (
        _row(run_id=None, registered=True, active=True, webhook_events=1),
        HOOKS_OK,
        frozenset({"odr-1"}),
        None,
        "Registered from a webhook delivery",
    ),
    "registered_watched": (_row(**MAINTAINED), HOOKS_OK, None, None, "Registered and watched"),
    "registered": (_row(**{**MAINTAINED, "watcher_stack": False}), HOOKS_OK, None, None, "Registered"),
    "not_registered": (_row(**UNKNOWN), HOOKS_OK, None, "register", "Not registered"),
    "qa_configured": (_row(**MAINTAINED), HOOKS_OK, None, None, "QA configured"),
    "onboarding_candidate": (
        _row(**{**UNKNOWN, "boot_hint": "docker compose -f compose.yml up"}),
        HOOKS_OK,
        None,
        "onboard",
        "a service with a compose file",
    ),
    "no_qa_config": (
        _row(**{**MAINTAINED, "qa_config": False, "boot_hint": None, "frontend": False}),
        HOOKS_OK,
        None,
        "setting",
        "no QA config and nothing to boot or serve",
    ),
    "no_webhook": (
        _row(**{**MAINTAINED, "hook_present": False}),
        HOOKS_OK,
        None,
        "hook",
        "no webhook (the token can manage hooks)",
    ),
    "no_webhook_without_hook_admin": (
        _row(**{**MAINTAINED, "hook_present": False}),
        {"hooks": False},
        None,
        "credential",
        "no webhook (the probe found the token cannot manage hooks)",
    ),
    "qa_config_absent_contents_unread": (
        _row(**{**MAINTAINED, "root_visible": None, "qa_config": False}),
        HOOKS_OK,
        None,
        None,
        "no QA config",
    ),
    "unwatched_contents_unread": (
        _row(**{**MAINTAINED, "root_visible": None, "watcher_stack": False}),
        HOOKS_OK,
        None,
        None,
        "not watched",
    ),
    "contents_unanswered": (
        _row(**{**MAINTAINED, "root_visible": None}),
        HOOKS_OK,
        None,
        None,
        "its contents could not be read this time",
    ),
    "org_hook_inert": (
        _row(**{**MAINTAINED, "hook_present": False, "org_hook": "inert"}),
        HOOKS_OK,
        None,
        None,
        "no webhook, and the organization webhook points here but does not deliver",
    ),
    "hook_origin_unknown": (
        _row(**{**MAINTAINED, "hook_present": None}),
        HOOKS_OK,
        None,
        "setting",
        "webhooks to an unknown address (WEBHOOK_PUBLIC_URL is not set)",
    ),
    "not_watched": (_row(**{**MAINTAINED, "watcher_stack": False}), HOOKS_OK, None, "watch", "not watched"),
    "no_log_source": (
        _row(**{**MAINTAINED, "watcher_stack": False, "boot_hint": None}),
        HOOKS_OK,
        None,
        "setting",
        "no log source found",
    ),
    "no_deploy_marker": (
        _row(**{**MAINTAINED, "deploy_marker": False}),
        HOOKS_OK,
        None,
        "setting",
        "no deploy marker",
    ),
    "access_limited": (
        _row(**{**MAINTAINED, "hooks_visible": False, "hook_present": None}),
        HOOKS_OK,
        None,
        "credential",
        "the credential cannot read its hooks",
    ),
    "env_values_needed": (
        _row(**{**MAINTAINED, "env_keys": ["TOKEN", "API_URL", "SECRET"]}),
        HOOKS_OK,
        None,
        "setting",
        "2 environment values unset",
    ),
}


def test_every_rule_has_a_fixture() -> None:
    assert set(CASES) == {rule.name for rule in RULES}
    assert len({rule.name for rule in RULES}) == len(RULES), "rule names are unique"


@pytest.mark.parametrize("name", sorted(CASES))
def test_each_rule_reads_its_fixture(name: str) -> None:
    row, access, current, step, clause = CASES[name]
    hint = maintain_hint(row, access, current=current, **({"verify": True} if name.startswith("verify_") else {}))
    assert name in hint.rules, f"{name} did not hold on its fixture; held: {hint.rules}"
    assert clause in hint.hint, hint.hint
    if step is None:
        rule = next(r for r in RULES if r.name == name)
        assert rule.step is None
    else:
        assert step in hint.steps, hint.steps
    assert hint.hint.endswith(".") and hint.hint[0].isupper()


def test_every_step_is_an_action_of_the_needs_vocabulary_and_none_is_never_one() -> None:
    assert set(STEP_ORDER) <= set(ACTIONS) and "none" not in STEP_ORDER
    assert all(rule.step is None or rule.step in STEP_ORDER for rule in RULES)
    assert all(bool(rule.step) <= bool(rule.does) for rule in RULES), "a rule with a step says how to take it"


def test_the_three_shapes_read_as_plain_sentences() -> None:
    assert maintain_hint(_row(**MAINTAINED), HOOKS_OK).hint == "Registered and watched; QA configured; nothing to do."

    ui = maintain_hint(_row(**{**UNKNOWN, "frontend": True, "boot_hint": "npm run dev"}), HOOKS_OK)
    assert ui.hint == "Not registered; a UI with a dev script, so register, then onboard to draft QA."
    assert ui.steps == ("register", "onboard")

    hookless = maintain_hint(
        _row(**{**MAINTAINED, "hook_present": False, "watcher_stack": False, "boot_hint": None}), HOOKS_OK
    )
    assert hookless.hint == (
        "Registered; QA configured; no webhook (the token can manage hooks); no log source found, "
        "so add the webhook, then name the logs a watcher stack should read."
    )
    assert hookless.steps == ("hook", "setting")


def test_steps_go_register_then_hook_then_onboard_then_watch() -> None:
    assert STEP_ORDER.index("register") < STEP_ORDER.index("hook") < STEP_ORDER.index("onboard")
    assert STEP_ORDER.index("onboard") < STEP_ORDER.index("watch")

    new = maintain_hint(_row(**{**UNKNOWN, "hook_present": False, "boot_hint": "npm run start"}), HOOKS_OK)
    assert new.steps == ("register", "hook", "onboard")
    assert new.hint.endswith("so register, then add the webhook, then onboard to draft QA.")

    known = maintain_hint(
        _row(**{**MAINTAINED, "hook_present": False, "qa_config": False, "watcher_stack": False}), HOOKS_OK
    )
    assert known.steps == ("hook", "onboard", "watch")


def test_the_order_of_the_rule_table_does_not_decide_the_order_of_steps() -> None:
    reading = Reading(facts={**UNKNOWN, "hook_present": False, "boot_hint": "npm run dev"}, hooks_allowed=True)
    assert hint_for(reading, tuple(reversed(RULES))).steps == hint_for(reading).steps == ("register", "hook", "onboard")


def test_hook_administration_comes_from_the_probe() -> None:
    row = _row(**{**MAINTAINED, "hook_present": False})
    assert maintain_hint(row, {"hooks": True}).steps == ("hook",)
    unprobed = maintain_hint(row, {})
    assert unprobed.steps == ("credential",)
    assert "no webhook (the probe has not checked hook administration)" in unprobed.hint
    assert maintain_hint(row, {"hooks": "yes"}).steps == ("credential",), "only a boolean is an answer"


def test_what_runs_is_named_from_the_boot_hint() -> None:
    def said(**facts: Any) -> str:
        return maintain_hint(_row(**{**UNKNOWN, **facts}), HOOKS_OK).hint

    assert "a service with a start script" in said(boot_hint="npm run start")
    assert "a UI with nothing to start" in said(frontend=True)
    assert "a service with a boot command" in said(boot_hint="make run")


def test_an_unseen_fact_is_neither_yes_nor_no() -> None:
    """Contents and hooks the credential could not read ask for a wider
    credential, and nothing is concluded from the blanks they leave."""
    blind = _row(root_visible=False, hooks_visible=False, hook_present=None, registered=False, boot_hint=None)
    hint = maintain_hint(blind, HOOKS_OK)
    assert hint.steps == ("register", "credential")
    assert "the credential cannot read its contents and hooks" in hint.hint
    assert "webhook" not in hint.hint


def test_final_rules_stop_the_reading() -> None:
    archived = maintain_hint(_row(archived=True, registered=False, hooks_visible=True, hook_present=False), HOOKS_OK)
    assert archived.hint == "Archived; nothing to do." and archived.steps == ()
    stale = maintain_hint(_row(run_id="odr-1", **UNKNOWN), HOOKS_OK, current=frozenset({"odr-2"}))
    assert stale.rules == ("not_listed",) and stale.steps == ()


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], None),
        ([{"id": "odr-3", "status": "running"}, {"id": "odr-2", "status": "error"}], None),
        ([{"id": "odr-2", "status": "done"}, {"id": "odr-1", "status": "done"}], frozenset({"odr-2"})),
        (
            [
                {"id": "odr-4", "status": "running"},
                {"id": "odr-3", "status": "error"},
                {"id": "odr-2", "status": "done"},
            ],
            frozenset({"odr-4", "odr-3", "odr-2"}),
        ),
    ],
)
def test_current_runs_are_the_newest_finished_one_and_every_later_one(
    runs: list[dict[str, Any]], expected: frozenset[str] | None
) -> None:
    assert current_runs(runs) == expected


def test_a_row_of_a_run_still_going_or_failed_is_current() -> None:
    """A run in progress, or one that failed partway, leaves rows of the last
    finished run and rows of its own; both are what the owner looks like now."""
    current = current_runs([{"id": "odr-3", "status": "running"}, {"id": "odr-2", "status": "done"}])
    for run_id in ("odr-3", "odr-2"):
        assert "not_listed" not in maintain_hint(_row(run_id=run_id, **UNKNOWN), HOOKS_OK, current=current).rules
    assert maintain_hint(_row(run_id="odr-1", **UNKNOWN), HOOKS_OK, current=current).rules == ("not_listed",)


def test_steps_are_the_actions_of_the_needs_that_cover_the_repository() -> None:
    """With hook administration, a repository's steps are exactly the actions
    of the needs the needs list files for it, in step order: the sentence and
    the list read the same facts the same way."""
    rows = [
        _row(f"acme/{name}", **facts)
        for name, facts in [
            ("maintained", MAINTAINED),
            ("unknown", UNKNOWN),
            ("fresh", {**UNKNOWN, "env_keys": ["TOKEN"]}),
            ("ui", {**UNKNOWN, "frontend": True, "hook_present": False}),
            ("api", {**UNKNOWN, "boot_hint": "docker compose -f compose.yml up", "hook_present": None}),
            ("lib", {**MAINTAINED, "qa_config": False, "boot_hint": None, "frontend": False, "watcher_stack": False}),
            ("worker", {**MAINTAINED, "deploy_marker": False, "hooks_visible": False, "hook_present": None}),
            ("svc", {**MAINTAINED, "watcher_stack": False, "env_keys": ["A", "B"], "env_keys_set": []}),
            ("blind", {"root_visible": False, "hooks_visible": False, "hook_present": None, "registered": True}),
            ("unread", {**MAINTAINED, "root_visible": False, "qa_config": False, "watcher_stack": False}),
            ("unanswered", {**MAINTAINED, "root_visible": None, "qa_config": False, "watcher_stack": False}),
            ("inert", {**MAINTAINED, "hook_present": False, "org_hook": "inert"}),
        ]
    ]
    rows.append(_row("acme/old", archived=True, skipped="archived"))
    delivered = _row("acme/new", run_id=None, registered=False, webhook_events=1)
    needs = derive_needs("acme", rows, delivered=[delivered["repo"]])
    for row in [*rows, delivered]:
        wanted = {n.action["type"] for n in needs if row["repo"] in n.repos} - {"none"}
        steps = maintain_hint(row, HOOKS_OK).steps
        assert set(steps) == wanted, f"{row['repo']}: steps {steps}, needs ask for {sorted(wanted)}"
        assert list(steps) == sorted(steps, key=STEP_ORDER.index)


@pytest.mark.parametrize(("root", "steps"), [(False, ("credential",)), (None, ())], ids=["refused", "outage"])
def test_a_root_listing_not_read_asks_for_no_step_drawn_from_it(root: bool | None, steps: tuple[str, ...]) -> None:
    """#625: what the root listing holds is unknown when it was not read, so the hint asks neither to write the QA
    config by hand nor to name a log source; a refusal still asks to widen the credential."""
    facts = {**MAINTAINED, "root_visible": root, "qa_config": False, "watcher_stack": False, "boot_hint": None}
    hint = maintain_hint(_row(**facts), HOOKS_OK)
    assert hint.steps == steps, f"steps {hint.steps}: {hint.hint}"
    # What embry0 knows of it stays, without a step: "no QA config", "not watched" (#627 review).
    for said in ("nothing to boot or serve", "no log source found"):
        assert said not in hint.hint, f"{said!r} drawn from contents nobody read: {hint.hint}"


def test_a_root_listing_that_met_an_outage_says_so_and_keeps_what_embry0_knows() -> None:
    """#627 review: after an outage the hint read "Registered; nothing to do." for a repository nobody could read. It
    says its contents could not be read this time, and keeps what embry0 knows of it, without a step."""
    facts = {**MAINTAINED, "root_visible": None, "qa_config": False, "watcher_stack": False}
    hint = maintain_hint(_row(**facts), HOOKS_OK)
    assert hint.hint == (
        "Registered; no QA config; not watched; its contents could not be read this time, so run discovery again."
    ), hint.hint
    assert hint.steps == (), hint.steps


def test_a_root_listing_the_forge_refused_says_what_embry0_knows_and_asks_for_the_credential() -> None:
    facts = {**MAINTAINED, "root_visible": False, "qa_config": False, "watcher_stack": False}
    hint = maintain_hint(_row(**facts), HOOKS_OK)
    assert hint.hint == (
        "Registered; no QA config; not watched; the credential cannot read its contents, so widen the credential."
    ), hint.hint


@pytest.mark.parametrize("access", [HOOKS_OK, {"hooks": False}, {}], ids=["hook-admin", "no-hook-admin", "not-probed"])
def test_an_inert_organization_hook_is_fixed_on_github_not_by_a_repository_step(access: dict[str, Any]) -> None:
    """#596: the hook action skips a repository while the organization's hook is inert, so the hint asks for that
    hook to be fixed on GitHub and names no step: neither the hook nor, for a token that cannot manage hooks, the
    credential that would only let it add the repository hook the action will not add."""
    hint = maintain_hint(_row(**{**MAINTAINED, "hook_present": False, "org_hook": "inert"}), access)
    assert hint.steps == (), f"steps {hint.steps}: {hint.hint}"
    assert hint.hint.endswith("so fix the organization webhook on GitHub."), hint.hint
    assert "org_hook_inert" in hint.rules and not {"no_webhook", "no_webhook_without_hook_admin"} & set(hint.rules)


def test_an_inert_organization_hook_and_contents_nobody_could_read_say_both() -> None:
    """#615 on #627: the organization's webhook is fixed on GitHub, and the contents are read again; neither is a step
    the actions take."""
    facts = {**MAINTAINED, "hook_present": False, "org_hook": "inert", "root_visible": None}
    facts.update(qa_config=False, watcher_stack=False)
    hint = maintain_hint(_row(**facts), HOOKS_OK)
    assert hint.hint == (
        "Registered; no QA config; no webhook, and the organization webhook points here but does not deliver; "
        "not watched; its contents could not be read this time, so fix the organization webhook on GitHub, then run "
        "discovery again."
    ), hint.hint
    assert hint.steps == (), hint.steps


#: The rules never read for a verify repository: a step refused on it (registering, onboarding, its QA config,
#: watching), one that only serves a job's repository (a webhook, logs, a deploy marker, environment values, access for
#: discovery), what a job's repository is (registered, its QA config, watched) and its contents.
NOT_FOR_VERIFY = (
    "delivered_unregistered",
    "not_registered",
    "onboarding_candidate",
    "no_qa_config",
    "not_watched",
    "no_webhook",
    "no_webhook_without_hook_admin",
    "no_log_source",
    "no_deploy_marker",
    "env_values_needed",
    "access_limited",
    "registered",
    "registered_watched",
    "qa_configured",
    "qa_config_absent_contents_unread",
    "unwatched_contents_unread",
    "contents_unanswered",
)


def test_the_rules_skipped_for_a_verify_repository_are_those_that_cannot_help_it() -> None:
    from embry0.services.org_maintain import NOT_FOR_A_VERIFY_REPOSITORY_RULES

    assert NOT_FOR_A_VERIFY_REPOSITORY_RULES == frozenset(NOT_FOR_VERIFY)


@pytest.mark.parametrize("name", NOT_FOR_VERIFY)
def test_a_verify_repository_is_asked_for_no_step_that_cannot_help_it(name: str) -> None:
    """Spec 2026-12-10, section 17: no rule whose step is refused on a verify repository, or only serves a job's
    repository, is read for it; on another repository the same facts ask for it."""
    row, access, current, step, _clause = CASES[name]
    assert name in maintain_hint(row, access, current=current).rules, f"{name} does not hold on its fixture"
    hint = maintain_hint(row, access, current=current, verify=True)
    assert name not in hint.rules and (step is None or step not in hint.steps), (name, hint)
    assert "verify_repository" in hint.rules, hint


def test_a_verify_repository_s_active_registration_is_the_one_step_it_is_asked_for() -> None:
    row = _row(**{**MAINTAINED, "registered": True, "active": True, "hook_present": False})
    hint = maintain_hint(row, HOOKS_OK, verify=True)
    assert hint.steps == ("deactivate",), hint
    assert maintain_hint(_row(**{**MAINTAINED, "registered": True, "active": False}), HOOKS_OK, verify=True).steps == ()


@pytest.mark.parametrize("unread", [False, True])
def test_a_registered_verify_repository_s_hint_says_once_what_it_is(unread: bool) -> None:
    """One clause for its registration, never "registered" twice, and nothing of a job's repository, whether or not
    its contents were read."""
    facts = {**MAINTAINED, "registered": True, "active": True, "qa_config": False, "watcher_stack": False}
    if unread:
        facts["root_visible"] = None
    hint = maintain_hint(_row(**facts), HOOKS_OK, verify=True)
    assert hint.hint == (
        "The verify repository of verification runs, never a job's; registered, which refuses every run on it, "
        "so deactivate it."
    ), hint.hint
    assert hint.steps == ("deactivate",), hint


def test_a_verify_repository_s_registration_is_deactivated_before_anything() -> None:
    """Every run on it is refused while its registration is active, whatever else a person does first."""
    assert STEP_ORDER[0] == "deactivate", STEP_ORDER
