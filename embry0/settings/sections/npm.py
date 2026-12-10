"""The ``npm`` section: whether npm in a repository's sandboxes may install git and URL dependencies.

npm 12, the npm the sandbox images run, refuses a dependency that names a git
repository (``github:owner/repo``, ``git+https://…``) with ``EALLOWGIT``, and
one that names a tarball by URL with ``EALLOWREMOTE``, unless its
``allow-git`` or ``allow-remote`` configuration allows it. A tarball on the
registry's own host is not a URL dependency. An operator writes::

    npm:
      allow_git: root      # false, root or all
      allow_remote: false

``false``, the default (YAML's ``off`` reads as it too), sets nothing, as
before the section: npm's own default refuses them, unless the repository's own
``.npmrc`` allows them. ``root`` allows the ones the repository's
``package.json`` names, its own or a workspace's; ``all`` also the ones its
dependencies name. Each value but ``false`` reaches npm as
``npm_config_allow_git`` or ``npm_config_allow_remote``
(:meth:`NpmSettings.environment`), which win over a ``.npmrc``. They are set
in every sandbox of the repository where npm installs: a job's sandbox (its
agent, its checks), a QA app's, onboarding's, and on the install command alone
in a QA image bake and a shared-volume warm, so a baked image never keeps
them. Both are reserved (:mod:`embry0.execution.auth_provider`): a
repository's environment variables cannot set them.

A git dependency's own install scripts (``prepare``, ``preinstall``,
``install``, ``postinstall``) run when npm fetches it, whether or not the
repository's ``allowScripts`` approves them, which npm 12 asks of every other
dependency's. The sandbox's network does not change: a public git host and a
public URL are reached, a private repository is not (the sandbox holds no forge
credential), nor a host on a private network.

A job reads the section for its repository once, when it starts
(:mod:`embry0.services.job_settings`), and keeps it; a bake reads it when it
runs.
"""

from __future__ import annotations

from typing import Final, Literal

from pydantic import Field

from embry0.settings.registry import Section, SectionModel

#: The npm configuration variables embry0 sets from this section; npm reads them over any ``.npmrc``.
ALLOW_GIT_VARIABLE: Final = "npm_config_allow_git"
ALLOW_REMOTE_VARIABLE: Final = "npm_config_allow_remote"

#: Which dependencies of a kind npm may install: false sets nothing (npm's default, or the repository's .npmrc),
#: root the ones the repository's package.json names, all every one. Not a word such as "off": YAML reads that as
#: false, which is why false is the value.
NpmAllow = Literal[False] | Literal["root", "all"]


class NpmSettings(SectionModel):
    allow_git: NpmAllow = Field(
        default=False,
        description=(
            "Dependencies that name a git repository (github:owner/repo, git+https://...), which npm 12 refuses "
            "with EALLOWGIT. false: embry0 sets nothing, so npm refuses them unless the repository's own .npmrc "
            "allows them. root: the ones the repository's package.json names, its own or a workspace's. all: also "
            "the ones its dependencies name. A git dependency's own install scripts run when npm fetches it, "
            "without the repository's allowScripts approval. A private repository cannot be fetched: the sandbox "
            "holds no forge credential."
        ),
    )
    allow_remote: NpmAllow = Field(
        default=False,
        description=(
            "Dependencies that name a tarball by URL on a host other than the registry's, which npm 12 refuses "
            "with EALLOWREMOTE. false: embry0 sets nothing, so npm refuses them unless the repository's own .npmrc "
            "allows them. root: the ones the repository's package.json names, its own or a workspace's. all: also "
            "the ones its dependencies name. A host on a private network is not reached from a sandbox."
        ),
    )

    def environment(self) -> dict[str, str]:
        """The variables a sandbox of the repository gets for npm: one for each key that is not false."""
        values = {ALLOW_GIT_VARIABLE: self.allow_git, ALLOW_REMOTE_VARIABLE: self.allow_remote}
        return {name: value for name, value in values.items() if value is not False}


NPM = Section(
    name="npm",
    model=NpmSettings,
    summary="Whether npm in a repository's sandboxes may install dependencies from git repositories and tarball URLs.",
    org_keys=frozenset({"allow_git", "allow_remote"}),
    repo_keys=frozenset({"allow_git", "allow_remote"}),
)
