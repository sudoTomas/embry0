"""Verification runs: a check a job's sandbox cannot run, run by embry0 on the head the job pushed.

Spec: ``docs/superpowers/specs/2026-12-10-verification-runs-design.md``.
Not the verification gate (:mod:`embry0.workflows.verification`), which
compares base with head inside the sandbox after review.

- :mod:`.backend`: what a backend is (:class:`~.backend.VerificationBackend`),
  what it is asked and what it answers. Every backend, the fake included, is
  held to the same contract.
- :mod:`.fake`: a backend that runs nothing and answers as a test scripts it.
- :mod:`.config`: what a repository's section must say before a run can
  start, the rules that need the repository itself.
- :mod:`.readiness`: whether a repository's runs could run now, and why not.
- :mod:`.engine`: one run from its row to its verdict, for the graph's
  ``verification_run`` node (``embry0.workflows.issue_to_pr.nodes._verification_run``).
- :mod:`.guidance`: what triage and the developer are told of the runs, and a
  fix round's guidance from a failed run.

Configured by the settings document's ``verification_runs`` section
(:mod:`embry0.settings.sections.verification_runs`), whose ``command`` is
empty by default: no repository runs one until someone writes it.
"""
