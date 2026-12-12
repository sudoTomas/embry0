"""The card builders (spec 2026-12-10, section 5): one per kind of subject, each from the subject to a card.

Each builder's buttons are the spec's for its subject, at most five, with
the one it recommends; each button means one thing to the subject's service,
kept beside the card and never on it; the facts and links are the ones the
spec lists. A held decision is never carded.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from tests.unit.interactive import core

DASH = "https://dash.example.com"


def _buttons(built: Any) -> list[tuple[str, str, bool, str]]:
    return [(o.id, o.label, o.recommended, o.note) for o in built.card.options]


def _meanings(built: Any) -> dict[str, tuple[str, str | None]]:
    return {oid: (m.action, m.value) for oid, m in built.meanings.items()}


def _facts(built: Any) -> dict[str, str]:
    return {f.label: f.value for f in built.card.facts}


def _question(**kw: Any) -> Any:
    fields = {"input_id": "inp-1", "job_id": "job-1", "repo": "acme/widgets", "question": "Which database?"}
    return core("builders.questions").AgentQuestion(**{**fields, **kw})


# ---- agent questions (5.1) ----


def test_a_question_with_options_offers_them_with_send_my_answer_and_skip() -> None:
    built = core("builders").build(
        _question(options=("Postgres", "SQLite"), asking_node="developer", round=2, round_cap=10, issue_id="iss-9"),
        dashboard_url=DASH,
    )
    assert _buttons(built) == [
        ("option-1", "Postgres", False, "optional"),
        ("option-2", "SQLite", False, "optional"),
        ("answer", "Send my answer", False, "required"),
        ("skip", "Skip", False, "none"),
    ], "each option a button the note adds context to, Send my answer needing the note, Skip taking none"
    assert _meanings(built) == {
        "option-1": ("answer", "Postgres"),
        "option-2": ("answer", "SQLite"),
        "answer": ("answer", None),
        "skip": ("skip", None),
    }, "an option answers its own text; Send my answer answers the note"
    assert (built.subject_kind, built.subject_id, built.job_id, built.repo) == (
        "input",
        "inp-1",
        "job-1",
        "acme/widgets",
    )
    assert _facts(built) == {
        "Repository": "acme/widgets",
        "Issue": "iss-9",
        "Asked by": "developer",
        "Round": "2 of 10",
    }
    assert [link.url for link in built.card.links] == [f"{DASH}/issues/iss-9#question-inp-1"], (
        "the link opens the question on its issue's page"
    )


def test_a_suggestion_an_option_names_is_that_option_recommended() -> None:
    built = core("builders").build(_question(options=("Postgres", "SQLite"), suggested_answer=" sqlite "))
    assert [b for b in _buttons(built) if b[2]] == [("option-2", "SQLite", True, "optional")], (
        "the option the suggestion names is recommended, with no button of its own"
    )


def test_a_suggestion_no_option_names_has_its_own_recommended_button() -> None:
    built = core("builders").build(_question(options=("A", "B", "C", "D"), suggested_answer="E"))
    assert [b[0] for b in _buttons(built)] == ["option-1", "option-2", "suggested", "answer", "skip"], (
        "five buttons at most: two options fit beside the suggestion, Send my answer and Skip"
    )
    assert _meanings(built)["suggested"] == ("answer", "E")
    assert "Other options: C; D, or type it below." in built.card.body, "the options that do not fit are in the body"
    assert "Suggested: E" in built.card.body


def test_a_question_without_options_takes_its_answer_in_the_note() -> None:
    built = core("builders").build(_question(pauses_at=datetime(2026, 12, 17, 9, 30, tzinfo=UTC)))
    assert [b[0] for b in _buttons(built)] == ["answer", "skip"], "Send my answer and Skip"
    assert built.card.note_required is True, "the note is then required"
    assert _facts(built)["Pauses if unanswered"] == "2026-12-17 09:30 UTC", "the date the job pauses if nobody answers"
    assert built.card.links == (), "a deployment with no public dashboard links nowhere"


def test_many_options_never_make_more_than_five_buttons() -> None:
    card_mod = core("card")
    for options in [tuple(f"o{i}" for i in range(n)) for n in range(0, 9)]:
        for suggestion in (None, "o0", "o7", "other"):
            built = core("builders").build(_question(options=options, suggested_answer=suggestion))
            assert len(built.card.options) <= card_mod.MAX_OPTIONS, f"{options} {suggestion}: {_buttons(built)}"
            assert sum(o.recommended for o in built.card.options) == (1 if suggestion else 0)


# ---- pauses (5.2) ----


def _pause(**kw: Any) -> Any:
    fields = {
        "job_id": "job-7",
        "repo": "acme/widgets",
        "title": "Fix the login",
        "message": "Review failed after 3 attempts",
        "reason": "max_retries",
        "options": ("continue_retrying", "merge_as_is", "abandon"),
    }
    return core("builders.pauses").JobPause(**{**fields, **kw})


@pytest.mark.parametrize(
    ("kw", "recommended"),
    [
        ({}, "continue_retrying"),
        ({"review_approved": True}, "merge_as_is"),
        ({"continue_max_reached": True}, "abandon"),
        ({"options": ("abandon",)}, None),
        ({"review_approved": True, "options": ("continue_retrying", "abandon")}, "continue_retrying"),
    ],
    ids=[
        "by-default-continue",
        "approved-merge-as-is",
        "at-the-budget-s-most-stop",
        "nothing-to-point-to",
        "not-offered",
    ],
)
def test_a_pause_recommends_the_spec_s_option(kw: dict[str, Any], recommended: str | None) -> None:
    built = core("builders").build(_pause(**kw))
    assert [b[0] for b in _buttons(built) if b[2]] == ([recommended] if recommended else []), _buttons(built)


def test_a_pause_offers_its_own_options_in_words_and_any_new_one_by_its_name() -> None:
    built = core("builders").build(
        _pause(
            options=("continue_retrying", "abandon", "run_another_round"),
            retry_count=3,
            budget={"spent": 12.5, "cap": 10, "continue_adds": 5, "continue_max": 7},
            review_verdict="request changes",
        ),
        dashboard_url=DASH,
    )
    assert [(b[0], b[1]) for b in _buttons(built)] == [
        ("continue_retrying", "Continue"),
        ("abandon", "Stop"),
        ("run_another_round", "Run another round"),
    ], "a pause reason added later needs no card code"
    assert [o.style for o in built.card.options] == ["default", "destructive", "default"]
    assert _meanings(built) == {
        "continue_retrying": ("resume", "continue_retrying"),
        "abandon": ("resume", "abandon"),
        "run_another_round": ("resume", "run_another_round"),
    }
    assert _facts(built) == {
        "Repository": "acme/widgets",
        "Retries": "3",
        "Budget": "$12.50 of $10.00",
        "Continuing adds": "$5.00, at most $7.00",
        "Latest review": "request changes",
    }
    assert built.card.note is not None and all(b[3] == "optional" for b in _buttons(built)), "the note is guidance"
    assert [link.url for link in built.card.links] == [f"{DASH}/jobs/job-7"]


def test_a_pause_expires_with_its_card_and_one_with_no_choice_is_not_a_question() -> None:
    until = datetime(2026, 12, 12, tzinfo=UTC)
    assert core("builders").build(_pause(expires_at=until)).expires_at == until, "the card expires with the pause"
    with pytest.raises(ValueError, match="information card"):
        core("builders").build(_pause(options=()))


def test_an_option_whose_name_is_no_plain_id_still_means_itself() -> None:
    built = core("builders").build(_pause(options=("Hand To A Person",)))
    assert _meanings(built) == {"choice-1": ("resume", "Hand To A Person")}


# ---- merge approvals (5.3) ----


def _merge_row(**ask: Any) -> dict[str, Any]:
    return {
        "id": "ma-1",
        "repo": "acme/widgets",
        "pr_number": 42,
        "pr_url": "https://github.com/acme/widgets/pull/42",
        "head_sha": "0123456789abcdef0123",
        "job_id": "job-3",
        "ask": {
            "title": "Fix the login",
            "summary": "Retries the token refresh.",
            "checks": "green (4 checks)",
            "review": {"decision": "approve"},
            "additions": 10,
            "deletions": 2,
            "changed_files": 3,
            "denylisted": {"migrations": {"count": 1, "paths": ["db/m.sql"]}, "ci": {"count": 0, "paths": []}},
            "recommendation": {"verdict": "merge", "reasons": []},
            **ask,
        },
    }


def test_a_merge_approval_offers_merge_hold_and_reject() -> None:
    merges = core("builders.merges")
    built = core("builders").build(merges.MergeAsk.from_row(_merge_row()), dashboard_url=DASH)
    assert _buttons(built) == [
        ("merge", "Merge", True, "none"),
        ("hold", "Hold", False, "none"),
        ("reject", "Reject", False, "none"),
    ], "Merge recommended when the recommendation is merge"
    assert built.card.options[2].style == "destructive"
    assert _meanings(built) == {"merge": ("decide", "approve"), "hold": ("hold", None), "reject": ("decide", "reject")}
    assert _facts(built) == {
        "CI": "green (4 checks)",
        "Review": "approve",
        "Diff": "+10 -2 in 3 files",
        "Sensitive paths": "migrations (1)",
        "Head": "0123456789ab",
    }
    assert [link.url for link in built.card.links] == [
        "https://github.com/acme/widgets/pull/42",
        f"{DASH}/merge-approvals/ma-1",
    ]
    assert (built.subject_kind, built.subject_id, built.job_id) == ("merge", "ma-1", "job-3")


def test_a_merge_not_recommended_recommends_nothing() -> None:
    merges = core("builders.merges")
    built = core("builders").build(
        merges.MergeAsk.from_row(_merge_row(recommendation={"verdict": "dont_merge", "reasons": ["CI failed"]}))
    )
    assert not any(o.recommended for o in built.card.options)
    assert built.card.level == "attention" and "Why: CI failed" in built.card.body


# ---- offers and finished work (5.4) ----


def _decision(**kw: Any) -> dict[str, Any]:
    return {
        "id": "offer:issue:iss-4",
        "stage": "offered",
        "kind_label": "Issue",
        "verdict": {"label": "High", "tone": "bad"},
        "title": "Flaky login test",
        "repo": "acme/widgets",
        "facts": [{"label": "Evidence", "value": "3 failures this week", "tone": ""}],
        "why": "The login test fails one run in five.",
        "yes_starts": "A job that fixes the test.",
        "actions": ["start", "decline", "later", "send_to"],
        "held": False,
        "links": {"proposal": "iss-4", "url": "https://github.com/acme/widgets/issues/4"},
        **kw,
    }


def _ask(**kw: Any) -> Any:
    return core("builders.asks").DecisionAsk(ask_id="ask-1", decision=_decision(**kw))


def test_work_on_offer_is_started_turned_down_put_off_or_sent_to_someone() -> None:
    built = core("builders").build(_ask(), dashboard_url=DASH)
    assert _buttons(built) == [
        ("start", "Start", True, "none"),
        ("decline", "Not this", False, "none"),
        ("later", "Later (7 days)", False, "none"),
        ("send_to", "Send to someone", False, "required"),
    ], "Start recommended when a yes starts something; the note names who to send it to"
    assert _meanings(built) == {a: (a, None) for a in ("start", "decline", "later", "send_to")}
    assert (built.subject_kind, built.subject_id, built.decision_id) == ("ask", "ask-1", "offer:issue:iss-4")
    assert built.card.level == "attention"
    assert _facts(built) == {"Repository": "acme/widgets", "Verdict": "High", "Evidence": "3 failures this week"}
    assert [link.url for link in built.card.links] == [
        "https://github.com/acme/widgets/issues/4",
        f"{DASH}/decisions/offer%3Aissue%3Aiss-4",
    ]


def test_finished_work_is_merged_only_while_a_merge_approval_waits() -> None:
    done = {
        "id": "done:job-5",
        "stage": "done",
        "yes_starts": None,
        "actions": ["merge", "send_back", "reject", "run_again", "send_to"],
        "links": {"job": "job-5", "pr": "https://github.com/acme/widgets/pull/9", "merge_approval": "ma-9"},
    }
    built = core("builders").build(_ask(**done))
    assert [b[0] for b in _buttons(built)] == ["merge", "send_to"], "merge and send to someone, nothing else"
    assert built.job_id == "job-5"
    unapproved = core("builders").build(_ask(**{**done, "links": {"job": "job-5"}}))
    assert [b[0] for b in _buttons(unapproved)] == ["send_to"], "no merge without a pending merge approval"


def test_a_button_is_offered_only_where_the_decision_offers_its_action() -> None:
    built = core("builders").build(_ask(actions=["start", "send_to"], yes_starts=""))
    assert [b[:3] for b in _buttons(built)] == [("start", "Start", False), ("send_to", "Send to someone", False)], (
        "Start is not recommended when a yes starts nothing named"
    )


def test_a_held_decision_is_never_carded() -> None:
    with pytest.raises(ValueError, match="never carded"):
        core("builders").build(_ask(held=True))


def test_later_puts_work_off_as_long_as_the_answer_route_does() -> None:
    from embry0.api.v1.asks import LATER_DAYS

    assert core("builders.asks").LATER_DAYS == LATER_DAYS, "the button says how long the answer route puts it off"


# ---- information cards (5.5) and the dispatch ----


def test_an_account_wait_and_an_answer_not_applied_are_information_cards() -> None:
    info = core("builders.info")
    wait = core("builders").build(
        info.AccountWaitNotice(
            job_id="job-2", repo="acme/widgets", title="Fix", provider="Claude", reason="rate_limited"
        )
    )
    assert (wait.subject_kind, wait.card.options, wait.card.note, wait.card.level) == ("info", (), None, "info")
    assert _facts(wait)["Why"] == "rate limited"
    assert wait.subject_id == "wait:job-2", (
        "an account wait's notice is about the job's wait run, which no re-park changes: the job, until its first "
        "park is known"
    )
    later = core("builders").build(
        info.AccountWaitNotice(
            job_id="job-2",
            repo="acme/widgets",
            title="Fix",
            provider="Claude",
            reason="rate_limited",
            until=datetime(2026, 12, 10, 10, 30, tzinfo=UTC),
            first_parked=datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
        )
    )
    assert later.subject_id == "wait:job-2:2026-12-10T09:30:00+00:00", "then the job and the run's first park"
    failed = core("builders").build(info.AnswerNotAppliedNotice(card_id="qcard-1", title="Fix", why="The job ended."))
    assert (failed.subject_kind, failed.subject_id, failed.card.level) == ("info", "not-applied:qcard-1", "attention")


def test_every_subject_kind_has_its_builder_but_the_digest_s() -> None:
    builders = core("builders")
    kinds = {builders.build(s).subject_kind for s in (_question(), _pause(), _ask())}
    merges = core("builders.merges")
    kinds.add(builders.build(merges.MergeAsk.from_row(_merge_row())).subject_kind)
    kinds.add(
        builders.build(core("builders.info").AnswerNotAppliedNotice(card_id="c", title="t", why="w")).subject_kind
    )
    assert kinds == set(core("card").SUBJECT_KINDS) - {"digest"}, "a digest is built by the feature that sends it"
    with pytest.raises(TypeError, match="no card builder"):
        builders.build(object())


def test_a_built_card_means_one_thing_for_each_button_and_nothing_else() -> None:
    builders, card_mod = core("builders"), core("card")
    card = card_mod.Card(title="t", options=[card_mod.CardOption(id="yes", label="Yes")])
    with pytest.raises(ValueError, match="each button means one thing"):
        builders.BuiltCard(subject_kind="info", subject_id="s", card=card, meanings={})
    with pytest.raises(ValueError, match="each button means one thing"):
        builders.BuiltCard(
            subject_kind="info",
            subject_id="s",
            card=card,
            meanings={"yes": builders.Meaning("a"), "no": builders.Meaning("b")},
        )
    built = builders.BuiltCard(subject_kind="info", subject_id="s", card=card, meanings={"yes": builders.Meaning("a")})
    assert built.options_rows() == [{"id": "yes", "label": "Yes", "action": "a", "value": None}]


def test_a_digest_row_keeps_its_own_subject_and_buttons() -> None:
    builders, card_mod = core("builders"), core("card")
    card = card_mod.Card(
        title="This week's leads",
        items=[
            card_mod.CardItem(
                id="lead-1",
                subject_kind="ask",
                subject_id="ask-1",
                title="Flaky test",
                options=[
                    card_mod.CardOption(id="start", label="Start"),
                    card_mod.CardOption(id="decline", label="Not this"),
                ],
            )
        ],
    )
    meanings = {"lead-1": {"start": builders.Meaning("start"), "decline": builders.Meaning("decline")}}
    built = builders.BuiltCard(subject_kind="digest", subject_id="dg-1", card=card, meanings={}, item_meanings=meanings)
    assert built.items_rows() == [
        {
            "id": "lead-1",
            "subject_kind": "ask",
            "subject_id": "ask-1",
            "state": "open",
            "options": [
                {"id": "start", "label": "Start", "action": "start", "value": None},
                {"id": "decline", "label": "Not this", "action": "decline", "value": None},
            ],
        }
    ]
    with pytest.raises(ValueError, match="each row with buttons"):
        builders.BuiltCard(subject_kind="digest", subject_id="dg-1", card=card, meanings={})
