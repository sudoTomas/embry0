"""The rules that say when a scout finding is a lead stored before (#797), each on its own."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from embry0.services.leads import Lead
from embry0.services.scout_identity import (
    NEAR_LINES,
    Known,
    Place,
    claim_of,
    crack_key,
    diff_fingerprint,
    path_of,
    repeats,
    same_place,
    sort_out,
)

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _crack(title: str, place: Place | None, severity: str = "medium", job: str = "job-2") -> Lead:
    return Lead(
        kind="crack",
        repo="acme/a",
        source_key=f"::{title}:{place}:{severity}",
        title=title,
        summary=title,
        details="",
        action="",
        severity=severity,
        data={"job_id": job, "grade": "fracture", "places": [place.to_list()] if place else []},
    )


def _known(
    title: str,
    place: Place | None,
    *,
    severity: str = "medium",
    decided: bool = False,
    at: int = 0,
    area: str = "",
    state: str = "open",
) -> Known:
    return Known(
        id=f"crack:{title}:{at}",
        decided=decided,
        first_seen=T0 + timedelta(days=at),
        severity=severity,
        area=area,
        state=state,
        job_id="job-1",
        grade="fracture",
        place=place,
        claim=claim_of(title),
    )


def test_a_path_is_one_file_only_as_written() -> None:
    assert path_of("./src//a.py") == "src/a.py" == path_of("/src/a.py")
    assert path_of("index.ts") != path_of("apps/web/src/index.ts"), "a path's tail is another file"


def test_one_place_is_one_path_with_lines_near_or_neither_citing_a_line() -> None:
    at = Place("a.py", 40, 42)
    assert same_place(at, Place("a.py", 42 + NEAR_LINES)) and not same_place(at, Place("a.py", 43 + NEAR_LINES))
    assert not same_place(at, Place("a.py")), "a line and the whole file are two places"
    assert same_place(Place("a.py"), Place("./a.py")), "two citations of the whole file are one place"
    assert not same_place(at, Place("b.py", 40)) and not same_place(at, None) and same_place(None, None)


def test_a_claim_is_its_words_as_written_numbers_and_negations_included() -> None:
    assert claim_of("The DELETE route doesn't check the session!") == "the delete route doesn t check the session"
    assert claim_of("The retry limit is 10") != claim_of("The retry limit is 100")
    assert claim_of("The export checks the role") != claim_of("The export does not check the role")


def test_a_claim_keeps_its_signs_operators_any_script_and_the_case_of_its_code() -> None:
    for one, other in (
        ("if (user != null)", "if (user == null)"),
        ("`i <= len` reads past the end", "`i < len` reads past the end"),
        ("returns -1 for an empty string", "returns 1 for an empty string"),
        ("`getUser` is never awaited", "`getuser` is never awaited"),
        ("Пароль хранится открытым текстом", "Сессия не истекает никогда"),
        ("Le mot de passe n'est pas haché", "Le mot de passe n'est pas salé"),
    ):
        assert claim_of(one) != claim_of(other), (one, other)
    assert claim_of("Пароль хранится открытым текстом"), "a claim in another script is not empty"
    assert claim_of("The STATUS filter, only.") == claim_of("the status filter only"), "prose case is folded"


def test_a_finding_s_whole_crack_decides_never_its_cut_title() -> None:
    stem = "A long claim that runs on " * 9
    stored = _known(stem + "and ends one way", Place("a.py", 1))
    finding = _crack((stem + "and ends another")[:200], Place("a.py", 1))
    finding = Lead(**{**finding.__dict__, "data": {**finding.data, "crack": stem + "and ends another"}})
    assert finding.title == (stem + "and ends one way")[:200], "cut at 200 characters, the two titles are one"
    assert not repeats(finding, stored, ""), "the whole cracks differ, so the findings do"


def test_a_diff_s_fingerprint_is_its_changes_file_by_file() -> None:
    def diff(path: str, line: str, header: str = "@@ -1,1 +1,0 @@") -> str:
        return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{header}\n{line}\n"

    removed = diff("app/a.py", "-import os")
    assert diff_fingerprint(removed) == diff_fingerprint(diff("app/a.py", "-import  os", "@@ -9,1 +9,0 @@"))
    assert diff_fingerprint(removed) != diff_fingerprint(diff("app/a.py", "-    import os")), "indentation counts"
    assert diff_fingerprint(diff("a.py", '-print("a b")')) != diff_fingerprint(diff("a.py", '-print("ab")'))
    assert diff_fingerprint(removed) != diff_fingerprint(diff("app/b.py", "-import os"))
    assert diff_fingerprint(diff("db/x.sql", "--- one")) != diff_fingerprint(diff("db/x.sql", "--- two")), (
        "a removed SQL comment is a change, not a header"
    )
    deleted = "diff --git a/x.py b/x.py\ndeleted file mode 100644\n--- a/x.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-pass\n"
    assert diff_fingerprint(deleted) and diff_fingerprint("no diff here") == ""


def test_a_finding_repeats_a_stored_crack_only_making_its_claim_at_its_place_graded_no_worse() -> None:
    stored = _known("Status filter matches one spelling only", Place("server.mjs", 218, 222), decided=True)
    same = _crack("status filter: matches one spelling ONLY.", Place("server.mjs", 220))
    assert repeats(same, stored, "")
    assert not repeats(_crack(same.title, Place("server.mjs", 220), "high"), stored, ""), "graded worse is new"
    assert not repeats(_crack("Status filter matches only one spelling", Place("server.mjs", 220)), stored, ""), (
        "a claim in other words is a new lead until a reader of the code can tell"
    )
    assert not repeats(same, stored, "Billing"), "another area is another lead"
    assert not repeats(_crack(same.title, Place("server.mjs", 220), job="job-1"), stored, ""), (
        "a row of the job that stored it is never its repeat"
    )


def test_an_expired_lead_is_repeated_by_the_same_rules_and_never_by_a_worse_finding() -> None:
    """#805 keeps an expired lead expired unless it is found graded worse; a lead's id changed with #797, so the
    rule cannot rest on the id."""
    expired = _known("Status filter matches one spelling only", Place("server.mjs", 218), state="expired")
    finding = _crack("Status filter matches one spelling only", Place("server.mjs", 219))
    assert repeats(finding, expired, ""), "the same claim at its place is the expired lead found again"
    worse = _crack("Status filter matches one spelling only", Place("server.mjs", 218), severity="high")
    assert not repeats(worse, Known(**{**expired.__dict__, "id": worse.id}), ""), "graded worse, even its own id"


def test_sort_out_prefers_the_answered_twin_records_each_repeat_and_never_compares_one_job_s_rows() -> None:
    older = _known("Status filter matches one spelling", Place("s.mjs", 218), at=0)
    answered = _known("Status filter matches one spelling", Place("s.mjs", 219), decided=True, at=1)
    again = _crack("Status filter matches one spelling", Place("s.mjs", 220))
    first = _crack("No auth on the users endpoint", Place("u.py", 40))
    second = _crack("No auth on the users endpoint", Place("u.py", 41))
    third = _crack("A third crack", Place("v.py", 1))
    new, seen = sort_out([again, first, second, third], [older, answered], limit=2, area="")
    assert [(r.lead_id, r.job_id, r.claim) for r in seen] == [(answered.id, "job-2", again.title)], (
        "a repeat of several is the one a person answered, and what found it again is recorded"
    )
    assert [lead.title for lead in new] == [first.title, second.title], (
        "two rows of one job are two leads however alike, and the cap keeps the first two"
    )


def test_a_lead_stored_before_places_were_kept_is_read_from_its_evidence_and_says_what_to_write_back() -> None:
    read = []

    def read_places(evidence: str) -> list[Place]:
        read.append(evidence)
        return [Place("api/server.mjs", 218, 222)]

    row = {"id": "crack:1", "kind": "crack", "title": "t", "first_seen": T0, "evidence": "api/server.mjs:218-222"}
    old = Known.of(row, read_places)
    assert old.place == Place("api/server.mjs", 218, 222) and read == ["api/server.mjs:218-222"]
    assert old.patch == {"places": [["api/server.mjs", 218, 222]], "anchor": "api/server.mjs"}
    kept = Known.of({**row, "places": [["api/server.mjs", 218, 222]]}, read_places)
    assert kept.patch == {} and len(read) == 1, "a lead that holds its places is not read again"
    weed = Known.of({"id": "weed:1", "kind": "weed", "first_seen": T0, "pull": "@@ -1 +0,0 @@\n-x\n"}, read_places)
    assert weed.fingerprint and weed.patch == {"fingerprint": weed.fingerprint, "anchor": weed.fingerprint}


def test_a_crack_graded_nothing_the_ledger_gives_is_never_a_repeat() -> None:
    stored = _known("Status filter matches one spelling only", Place("server.mjs", 221))
    finding = _crack("Status filter matches one spelling only", Place("server.mjs", 222))
    assert repeats(finding, stored, ""), "graded fracture both times, it is the stored lead found again"
    unread = Lead(**{**finding.__dict__, "data": {**finding.data, "grade": "guest`"}})
    assert not repeats(unread, stored, ""), "a finding whose grade could not be read is not graded no worse"
    assert not repeats(finding, Known(**{**stored.__dict__, "grade": ""}), ""), "nor is a stored lead without one"


def test_a_crack_s_title_is_what_the_scout_writes() -> None:
    from embry0.services.scout import crack_leads
    from embry0.services.scout_identity import title_of

    crack = "**`getUser`** is   never awaited " + "and keeps going " * 20
    ledger = f"| ID | Crack | Evidence | Grade | Seal |\n|---|---|---|---|---|\n| K-01 | {crack} | `a.py:1` | break | Fix |\n"
    (lead,) = crack_leads("acme/a", "", "job-1", ledger)
    assert title_of(lead.data["crack"]) == lead.title, "a stored title is compared as the scout wrote it"


def test_one_place_is_lines_at_most_three_apart() -> None:
    """Pinned in lines, not in the constant: wider absorbs more claims about nearby code without asking."""
    assert same_place(Place("web/api.ts", 40), Place("web/api.ts", 43))
    assert not same_place(Place("web/api.ts", 40), Place("web/api.ts", 44)), "four lines apart are two places"
    assert same_place(Place("web/api.ts", 40, 42), Place("web/api.ts", 45))
    assert not same_place(Place("web/api.ts", 40, 42), Place("web/api.ts", 46))


def test_a_crack_s_key_holds_its_code_as_written_and_an_unread_grade_s_whole_row() -> None:
    at = [Place("api/users.ts", 12)]
    assert crack_key("", at, "break", "Reading `user.name` throws") != crack_key(
        "", at, "break", "Reading `user?.name` throws"
    ), "every mark of quoted code counts"
    assert crack_key("", at, "break", "`x == '0'` is false") != crack_key("", at, "break", "`x == 0` is false")
    assert crack_key("", at, "break", "`getUser` waits") != crack_key("", at, "break", "`getuser` waits")
    assert crack_key("", at, "break", "A claim", "one|break|seal") == crack_key("", at, "break", "A claim", "two"), (
        "a graded crack is keyed by its claim, not the rest of its row"
    )
    assert crack_key("", at, "'admin'", "The `role", "a|b") != crack_key("", at, "'admin'", "The `role", "c|d"), (
        "two misread rows that read alike are two leads"
    )
    written = crack_key("", at, "high", "Admin route skips auth", "`api/admin.py:12`|High|Add the guard (small)")
    for otherwise in (
        "`api/admin.py:12`|High|Add the guard  (small)",
        "`api/admin.py:12`|High|Add the guard. (small)",
        "`api/admin.py:12`|high|Add the guard (small)",
        "api/admin.py:12|High|Add the guard (small)",
    ):
        assert crack_key("", at, "high", "Admin route skips auth", otherwise) == written, (
            f"the same row written otherwise has the same key: {otherwise!r}"
        )


def test_a_title_s_claim_sets_its_backslashes_aside() -> None:
    """A title stored before ledger cells were unescaped kept a Markdown escape (``user\\_id``); the same crack read
    since has none, and must still be the same claim."""
    from embry0.services.scout_identity import title_claim

    assert title_claim("The user\\_id is never set") == title_claim("The user_id is never set"), (
        "an escaped underscore is the underscore"
    )
    assert title_claim("The user_id is never set") != title_claim("The userid is never set")


@pytest.mark.parametrize(
    ("stored", "cell", "same"),
    [
        ("The user\\_id is never set", "The user\\_id is never set", True),
        ("The glob \\*.py matches nothing", "The glob \\*.py matches nothing", True),
        ("The link \\[docs\\] is dead", "The link \\[docs\\] is dead", True),
        ("The path C:\\\\temp is hardcoded", "The path C:\\\\temp is hardcoded", True),
        ("The regex \\d+ accepts letters", "The regex `\\d+` accepts letters", True),
        ("The \\*\\*kwargs are dropped", "The \\*\\*kwargs are dropped", True),
        ("The regex \\d+ accepts letters", "The regex `d+` accepts letters", False),
        ("Splitting on \\n drops \\r", "Splitting on `n` drops `r`", False),
        ("The path C:\\Users is hardcoded", "The path `C:Users` is hardcoded", False),
        ("The split on \\s+ drops tabs", "The split on `s+` drops tabs", False),
        ("The user\\_id is never set", "The userid is never set", False),
    ],
    ids=[
        "underscore",
        "star",
        "bracket",
        "backslash",
        "code-d",
        "kwargs",
        "d-vs-plain",
        "n-vs-plain",
        "users-path",
        "s-vs-plain",
        "userid",
    ],
)
def test_an_old_title_s_escapes_are_read_as_markdown_reads_them(stored: str, cell: str, same: bool) -> None:
    """Review of #802: a lead stored before ledger cells were unescaped kept its escapes in its title. A backslash
    before punctuation is Markdown's (``\\_``, ``\\*``, ``\\[``, and ``\\*\\*kwargs``, whose bold the title drops); one
    before anything else is the claim's own, so ``\\d+`` and ``d+`` are two claims."""
    from embry0.services.scout import crack_leads, places

    row = {
        "id": "old-1",
        "decided": True,
        "first_seen": T0,
        "severity": "medium",
        "area": "",
        "state": "open",
        "job_id": "job-0",
        "grade": "fracture",
        "title": stored,
        "evidence": "api/users.ts:12",
        "kind": "crack",
    }
    stored_lead = Known.of(row, places)
    ledger = f"| ID | Crack | Evidence | Grade | Seal |\n|---|---|---|---|---|\n| K-01 | {cell} | `api/users.ts:12` | fracture | Fix (small) |\n"
    (found,) = crack_leads("acme/a", "", "job-1", ledger)
    assert repeats(found, stored_lead, "") is same, (
        f"the old title {stored!r} and the crack {cell!r} {'are' if same else 'are not'} one claim: "
        f"{stored_lead.claim!r} against {found.title!r}"
    )


def test_an_escaped_backslash_before_punctuation_stays_one_backslash() -> None:
    """Markdown reads ``\\\\`` as one backslash, so ``C:\\\\.config`` keeps a backslash before its dot where
    ``C:\\.config`` does not."""
    from embry0.services.scout_identity import title_claim

    assert title_claim("The path C:\\\\.config is read").split() == [
        "The",
        "path",
        "C",
        ":",
        "\\",
        ".",
        "config",
        "is",
        "read",
    ]
    assert title_claim("The path C:\\.config is read") != title_claim("The path C:\\\\.config is read")
