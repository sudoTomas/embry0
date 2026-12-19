"""Whether a repository's verification runs could run now (spec 2026-12-10, section 11).

The checks go in order, each only once the ones before it hold: the
configuration, the verify credential for ``github_workflow``, then the
backend, which this process must run and which adds its own checks. The
answer is the same with the runs off, so a repository can be made ready
before they are turned on. The credential is shown as every resolution is: a
reader that does not read the owner's bindings reads no label from there.
"""

from __future__ import annotations

from typing import Any

import pytest

from embry0.services.credentials.resolver import CredentialMissingError, ResolvedCredential
from embry0.services.credentials.shown import DEPLOYMENT_CREDENTIAL
from embry0.settings.sections.verification_runs import VerificationRunsSettings
from embry0.workflows.verification_runs.backend import Check
from embry0.workflows.verification_runs.fake import FakeBackend, fake_backends
from embry0.workflows.verification_runs.readiness import readiness

SECRET = "ghp_" + "S3cr3tV4lu3" * 3


class Resolver:
    """Resolves the verify credential at ``scope``, or nothing; records what it was asked."""

    def __init__(self, scope: str | None = "repo") -> None:
        self.scope = scope
        self.asked: list[tuple[str, str]] = []

    async def resolve_verify(self, repo: str, forge: str, *, job_id: str = "") -> ResolvedCredential:
        self.asked.append((repo, forge))
        if self.scope is None:
            raise CredentialMissingError(
                "no verify credential for 'acme/backend'", trace=("repo:acme/backend -> none",)
            )
        value = repo if self.scope == "repo" else f"github:{repo.split('/')[0]}"
        return ResolvedCredential(
            id="cred-000000000001",
            kind="forge_token",
            provider="github",
            host="github.com",
            label="verify-bot",
            secret=SECRET,
            git_author_name=None,
            git_author_email=None,
            source="registry",
            trace=(f"{self.scope}:{value} -> verify-bot",),
        )


def _settings(**values: Any) -> VerificationRunsSettings:
    return VerificationRunsSettings(**{"workflow_repository": "acme/verify", **values})


async def _ready(settings: VerificationRunsSettings, *, forge: str = "github", **over: Any) -> dict[str, Any]:
    import inspect

    arguments: dict[str, Any] = {"resolver": Resolver(), "backends": fake_backends(FakeBackend()), "read": None}
    arguments.update(over)
    if "runs" not in inspect.signature(readiness).parameters:
        arguments.pop("runs", None)  # a readiness that reads no runs' table: the checks then say what it lacks
    found = await readiness("acme/backend", forge, settings, **arguments)
    return found.as_dict()


def _names(answer: dict[str, Any]) -> list[tuple[str, bool]]:
    return [(check["name"], check["ok"]) for check in answer["checks"]]


async def test_a_configured_repository_with_its_runs_off_is_checked_but_not_ready() -> None:
    answer = await _ready(_settings())
    assert answer["enabled"] is False and answer["ready"] is False, answer
    assert _names(answer) == [("configuration", True), ("credential", True)], (
        f"a repository is checked before its command turns its runs on: {answer}"
    )
    on = await _ready(_settings(command="bash gate.sh"))
    assert on["enabled"] is True and on["ready"] is True, on


async def test_a_refused_configuration_stops_the_checks() -> None:
    resolver = Resolver()
    answer = await _ready(_settings(command="bash gate.sh", workflow_repository="globex/verify"), resolver=resolver)
    assert answer["ready"] is False
    assert [(c["name"], c["ok"], c["reason"]) for c in answer["checks"]] == [
        ("configuration", False, "verify_repository_refused")
    ], answer
    assert resolver.asked == [], "no credential is resolved for a configuration that cannot run"


async def test_no_verify_credential_is_a_red_check_and_stops_there() -> None:
    backend = FakeBackend(checks=(Check("workflow", True, "found"),))
    answer = await _ready(
        _settings(command="bash gate.sh"), resolver=Resolver(scope=None), backends=fake_backends(backend)
    )
    assert [(c["name"], c["ok"], c["reason"]) for c in answer["checks"]] == [
        ("configuration", True, None),
        ("credential", False, "no_verify_credential"),
    ], answer
    assert answer["credential"] is None


async def test_a_backend_this_process_does_not_run_is_not_ready() -> None:
    answer = await _ready(_settings(command="bash gate.sh"), backends={})
    assert answer["ready"] is False
    assert answer["checks"][-1]["name"] == "backend" and answer["checks"][-1]["reason"] == "backend_down", answer


async def test_the_backend_s_own_checks_follow_and_decide() -> None:
    checks = (Check("daemon", True, "rootless, cgroup v2"), Check("image", False, "no such image", "not_configured"))
    backend = FakeBackend(name="local_runner", checks=checks)
    resolver = Resolver()
    settings = VerificationRunsSettings(command="make gate", backend="local_runner", runner_image="sha256:" + "0" * 64)
    answer = await _ready(settings, resolver=resolver, backends=fake_backends(backend), forge="gitlab")
    assert _names(answer) == [("configuration", True), ("daemon", True), ("image", False)], answer
    assert answer["ready"] is False and resolver.asked == [], "local_runner reads no verify credential"


async def test_a_backend_whose_check_breaks_is_not_ready() -> None:
    class Broken(FakeBackend):
        async def readiness(self, repo: str, forge: str, settings: VerificationRunsSettings) -> tuple[Check, ...]:
            raise RuntimeError(SECRET)

    answer = await _ready(_settings(command="bash gate.sh"), backends={"github_workflow": Broken()})
    assert answer["checks"][-1]["reason"] == "backend_down" and answer["ready"] is False, answer
    assert SECRET not in str(answer), "an exception's text is never shown: it may hold anything"


async def test_the_credential_is_shown_as_the_reader_reads_its_scope() -> None:
    owner_bound = Resolver(scope="owner")
    everyone = await _ready(_settings(), resolver=owner_bound)
    assert everyone["credential"]["label"] == "verify-bot", everyone
    limited = await _ready(_settings(), resolver=owner_bound, read=frozenset({"repo"}))
    assert limited["credential"]["label"] == DEPLOYMENT_CREDENTIAL and limited["credential"]["id"] is None, limited
    assert "verify-bot" not in str(limited), (
        f"a reader of the repository's bindings alone reads no owner label: {limited}"
    )
    assert SECRET not in str(everyone) and SECRET not in str(limited), "no answer carries the secret"


class _Runs:
    """The runs' table as the status check reads it: the latest commit status post, or none."""

    def __init__(self, latest: dict[str, Any] | None) -> None:
        self.latest = latest
        self.asked: list[list[str]] = []

    async def latest_status_post(self, repos: list[str]) -> dict[str, Any] | None:
        self.asked.append(list(repos))
        return self.latest


@pytest.mark.parametrize(
    ("latest", "ok"),
    [
        (None, True),
        ({"state": "success", "ok": True, "http_status": 201, "detail": "posted"}, True),
        ({"state": "pending", "ok": False, "http_status": 403, "detail": "the forge refused the commit status"}, False),
        (
            {"state": "pending", "ok": False, "refused": True, "http_status": 404, "detail": "the forge refused it"},
            False,
        ),
        # A post that failed otherwise says nothing about the credential's right to post.
        ({"state": "success", "ok": False, "refused": False, "http_status": 502, "detail": "HTTP 502"}, True),
        ({"state": "success", "ok": False, "refused": False, "http_status": 403, "detail": "rate limit"}, True),
        ({"state": "success", "ok": False, "http_status": None, "detail": "no answer"}, True),
    ],
)
async def test_the_latest_status_post_says_whether_the_forge_credential_may_post(
    latest: dict[str, Any] | None, ok: bool
) -> None:
    """Spec section 11, both backends: a post is the only way to know, so the latest one says."""
    runs = _Runs(latest)
    answer = await _ready(_settings(command="make gate", status_context="ci/gate"), runs=runs)
    assert _names(answer)[-1] == ("status", ok), answer
    assert answer["ready"] is ok, answer
    if not ok:
        assert "refused" in answer["checks"][-1]["detail"]
    assert runs.asked == [["acme/backend"]]


_REFUSED = {"state": "error", "ok": False, "refused": True, "http_status": 403, "detail": "the forge refused it"}


@pytest.mark.parametrize("latest", [_REFUSED, {"state": "success", "ok": True, "http_status": 201, "detail": "posted"}])
@pytest.mark.parametrize("why", ["no_backend", "refused_configuration", "no_credential"])
async def test_the_status_check_shows_whatever_the_other_checks_say(latest: dict[str, Any], why: str) -> None:
    """A run posts whether a backend runs or not (a run with no verdict posts error), so the credential's right to
    post is reported even while another check fails: with no backend in this process (as in this release), a
    refused configuration, or no verify credential. A refused post turns it red there too."""
    over: dict[str, Any] = {"runs": _Runs(latest)}
    settings = _settings(command="make gate", status_context="ci/gate")
    if why == "no_backend":
        over["backends"] = {}
    elif why == "refused_configuration":
        settings = _settings(command="make gate", status_context="ci/gate", workflow_repository="acme/backend")
    else:
        over["resolver"] = Resolver(scope=None)
    answer = await _ready(settings, **over)
    names = _names(answer)
    assert ("status", latest["ok"]) in names, f"no status check while {why}: {names}"
    assert answer["ready"] is False, answer


async def test_no_status_context_has_no_status_check() -> None:
    runs = _Runs({"ok": False, "detail": "refused"})
    answer = await _ready(_settings(command="make gate"), runs=runs)
    assert "status" not in [name for name, _ in _names(answer)] and runs.asked == [], answer
