"""The ``question_cards`` section of the settings document (spec 2026-12-10, question cards, section 6).

Every tier is off, and so is the master switch, until an operator turns them
on. Each tier is its own top-level key, so a layer that turns one on need not
restate the others; the keys each layer may set are the spec's table. The
deployment's switch is required for any tier; with it on, an organization's
or a repository's layer turns a tier on or off for its own scope. A tier is
read only through ``tier_on``, which applies the switch: reading the field is
refused. The section is read through the catalog, so each test fails with
its own message on a tree that has none.
"""

from __future__ import annotations

from typing import Any

import pytest

from embry0.settings.document import DocumentInvalid, check
from embry0.settings.layers import resolve
from embry0.settings.registry import Section
from embry0.settings.sections import CATALOG

TIERS = ("agent_questions", "pauses", "merge_approvals", "offers")


def _section() -> Section[Any]:
    section = CATALOG.get("question_cards")
    if section is None:
        pytest.fail("question_cards is a section of the settings document (question cards spec, section 6)")
    return section


def _stored(values: dict[str, Any], layer: str = "deployment") -> Any:
    """What a write of ``question_cards: values`` at ``layer`` stores, or each problem as ``(loc, msg)``."""
    _section()
    try:
        return check(CATALOG, {"question_cards": values}, stored={}, layer=layer, inherited={}).data
    except DocumentInvalid as exc:
        return [(problem.loc, problem.msg) for problem in exc.problems]


def test_nothing_is_sent_until_an_operator_turns_it_on() -> None:
    defaults = _section().defaults()
    assert defaults.enabled is False, "the master switch is off by default"
    assert defaults.dry_run is False
    assert {tier: defaults.model_dump()[tier] for tier in TIERS} == dict.fromkeys(TIERS, False), "every tier is off"
    assert defaults.channels == ("teams",), "Teams is the channel there is"
    assert (defaults.group, defaults.approval_group) == ("", ""), "no chat takes cards until one is named"
    assert (defaults.send_blocking_outside_hours, defaults.remind_hours) == (True, 24.0)
    assert (defaults.images, defaults.image_ttl_hours, defaults.max_cards_per_person_per_hour) == (False, 48.0, 10)


def test_each_layer_sets_the_keys_the_spec_gives_it() -> None:
    section = _section()
    blocking = {"agent_questions", "pauses", "merge_approvals", "send_blocking_outside_hours", "remind_hours"}
    assert section.org_keys == blocking | {"offers", "group", "approval_group"}, (
        "an organization sets its tiers, its chats and its pacing; the switch, the channels and the ceilings are "
        "the deployment's"
    )
    assert section.repo_keys == blocking | {"images", "merge_approvers"}, (
        "a repository sets its blocking tiers, its pacing, whether its screenshots are shown and who approves its "
        "merges; offers are paced by organization"
    )


def test_each_tier_is_its_own_top_level_switch() -> None:
    """A layer replaces a field whole: a tier inside one object would make a layer restate every other tier."""
    fields = _section().model.model_fields
    assert all(fields[tier].annotation is bool for tier in TIERS), "each tier is a top-level true or false"
    assert _stored({"pauses": True}, layer="repository") == {"question_cards": {"pauses": True}}, (
        "a repository's layer turns one tier on and says nothing of the others"
    )


def test_a_tier_is_on_only_under_the_deployment_s_switch() -> None:
    section = _section()
    off = resolve(section, {}, [("org:acme", {"pauses": True}), ("repo:acme/widgets", {"pauses": True})]).model
    assert off.tier_on("pauses") is False, "while the deployment's switch is off, no layer turns a tier on"
    assert off.model_dump()["pauses"] is True, "the layers' values are kept as they were written"
    on = resolve(
        section,
        {"enabled": True},
        [("org:acme", {"merge_approvals": True}), ("repo:acme/widgets", {"pauses": True})],
    ).model
    assert (on.tier_on("pauses"), on.tier_on("merge_approvals"), on.tier_on("offers")) == (True, True, False), (
        "with the switch on, a repository's layer or an organization's turns a tier on for its own scope"
    )
    out = resolve(section, {"enabled": True, "pauses": True}, [("repo:acme/widgets", {"pauses": False})]).model
    assert out.tier_on("pauses") is False, "and a repository's layer turns one off"


def test_a_tier_is_never_read_without_the_switch() -> None:
    """Reading a tier's field would skip the master switch, so it is refused; the stored keys read as usual."""
    model = resolve(_section(), {"pauses": True}, []).model
    for tier in TIERS:
        with pytest.raises(AttributeError, match=rf"tier_on\('{tier}'\)"):
            getattr(model, tier)
    with pytest.raises(ValueError, match="not a tier"):
        model.tier_on("enabled")
    assert (model.model_dump()["pauses"], model.enabled, model.tier_on("pauses")) == (True, False, False)


@pytest.mark.parametrize(
    ("values", "layer", "loc"),
    [
        ({"channels": ["telegram"]}, "deployment", ("question_cards", "channels", 0)),
        ({"channels": ["teams", "teams"]}, "deployment", ("question_cards", "channels")),
        ({"channels": []}, "deployment", ("question_cards", "channels")),
        ({"group": "the approvers"}, "deployment", ("question_cards", "group")),
        ({"approval_group": "x" * 65}, "deployment", ("question_cards", "approval_group")),
        ({"remind_hours": 0}, "deployment", ("question_cards", "remind_hours")),
        ({"max_cards_per_person_per_hour": 0}, "deployment", ("question_cards", "max_cards_per_person_per_hour")),
        ({"enabled": True}, "organization", ("question_cards", "enabled")),
        ({"offers": True}, "repository", ("question_cards", "offers")),
        ({"pauses": "yes"}, "deployment", ("question_cards", "pauses")),
    ],
    ids=[
        "unknown-channel",
        "a-channel-twice",
        "no-channel",
        "a-group-name-with-a-blank",
        "a-group-name-too-long",
        "no-reminder-wait",
        "no-card-an-hour",
        "the-switch-in-an-organization",
        "offers-in-a-repository",
        "a-tier-that-is-not-a-boolean",
    ],
)
def test_a_value_that_does_not_read_is_refused_by_its_key(values: dict[str, Any], layer: str, loc: tuple) -> None:
    problems = _stored(values, layer=layer)
    assert isinstance(problems, list) and loc in [p for p, _ in problems], (
        f"{values} at the {layer} layer is refused at {loc}: {problems}"
    )
    assert {p[:2] for p, _ in problems} == {loc[:2]}, f"only {loc[1]} is refused: {problems}"


def test_a_chat_name_reads_as_the_conversations_table_holds_it() -> None:
    assert _stored({"group": "ops-room", "approval_group": "Merge.Approvers_1"}) == {
        "question_cards": {"group": "ops-room", "approval_group": "Merge.Approvers_1"}
    }


def test_a_repository_names_its_merge_approvers_by_person_id_or_email_each_once() -> None:
    from embry0.settings.sections.question_cards import QuestionCardsSettings

    assert "merge_approvers" in QuestionCardsSettings.model_fields, "a repository names no merge approvers"
    named = QuestionCardsSettings(merge_approvers=(" per-0123456789ab ", "Ann@Example.com"))
    assert named.merge_approvers == ("per-0123456789ab", "Ann@Example.com"), "kept as given, without blanks"
    for bad, why in (
        (("ann",), "neither a person id nor an email"),
        (("per-XYZ",), "not a person id"),
        (("ann@example.com", "ANN@example.com"), "the same address twice"),
    ):
        with pytest.raises(ValueError):
            QuestionCardsSettings(merge_approvers=bad)
            pytest.fail(f"accepted {bad}: {why}")
