"""The sandbox images install one npm release, checked by its sha512 (#823).

They pin npm (#317), and `npm install -g npm@<version>` took whatever the
registry served for that version when the image was built. infra/npm/install-npm
pins the release and the sha512 of its tarball together, checks the download
against it, and installs npm from the checked file, as use-tar8 does for tar.

install-npm runs here with stand-ins for curl and npm, so that what is checked
is what it does: that nothing is installed from a download the pin does not
match. Whether the pin is the registry's sha512 of that release is checked
where the registry is: the image builds in CI.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.unit.infra.test_orchestrator_image_scan import _instructions
from tests.unit.infra.test_sandbox_image_scan import DOCKERFILES

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "infra" / "npm" / "install-npm"
MOUNT = "--mount=type=bind,source=infra/npm,target=/opt/npm"
RUN_SCRIPT = "sh /opt/npm/install-npm"
REGISTRY_TARBALL = "https://registry.npmjs.org/npm/-/npm-{version}.tgz"
SUCCESS = "checked by its sha512"

#: An npm command that installs or updates npm itself from the registry, by name.
_NPM_FROM_REGISTRY = re.compile(r"\bnpm (?:install|i|update|up)\b[^&|;]*?\snpm(?:@\S*)?(?=\s|$)")


def _text() -> str:
    assert SCRIPT.is_file(), f"{SCRIPT.relative_to(ROOT)} is missing: the sandbox images install npm with it"
    return SCRIPT.read_text(encoding="utf-8")


def npm_setting(name: str) -> str:
    """The value install-npm gives ``name``, which it must set exactly once."""
    found = re.findall(rf"^{name}=(\S*)$", _text(), re.MULTILINE)
    assert len(found) == 1, f"{SCRIPT.relative_to(ROOT)} sets {name} once: {found}"
    return str(found[0])


@pytest.mark.parametrize(
    ("command", "installs_npm"),
    [
        ("npm install -g npm@12.2.3", True),
        ("npm i --global npm", True),
        ("npm install -g npm@latest && sh /opt/npm/use-tar8", True),
        ("npm update -g npm", True),
        ("npm install -g @playwright/mcp@latest playwright@latest vibium@26.11.16", False),
        ("sh /opt/npm/install-npm", False),
        ('npm install -g --offline --no-update-notifier "$work/npm.tgz"', False),
    ],
)
def test_the_check_knows_an_install_of_npm_from_the_registry(command: str, installs_npm: bool) -> None:
    assert bool(_NPM_FROM_REGISTRY.search(command)) is installs_npm, command


def test_each_sandbox_image_installs_npm_only_through_install_npm() -> None:
    for dockerfile in DOCKERFILES:
        instructions = _instructions(dockerfile)
        from_registry = [ins for ins in instructions if _NPM_FROM_REGISTRY.search(ins)]
        assert not from_registry, (
            f"{dockerfile.name} installs npm from the registry by name, which takes whatever the registry serves "
            f"for that version: install it with `{RUN_SCRIPT}`, which checks it against a pinned sha512 (#823): "
            f"{from_registry}"
        )
        steps = [ins for ins in instructions if RUN_SCRIPT in ins]
        assert len(steps) == 1, f"{dockerfile.name}: one step installs npm: {steps}"
        step = steps[0]
        assert MOUNT in step, f"{dockerfile.name}: the step that installs npm must mount infra/npm: {step}"
        commands = [command.strip() for command in step.split("&&")]
        assert commands.count(RUN_SCRIPT) == 1 and "||" not in step, (
            f"{dockerfile.name}: `{RUN_SCRIPT}` must be one command of its step's `&&` chain, with nothing that "
            f"lets the step go on when it fails: {step}"
        )


def test_install_npm_pins_one_exact_release_next_to_its_sha512() -> None:
    version = npm_setting("NPM_VERSION")
    assert re.fullmatch(r"\d+\.\d+\.\d+", version), (
        f"npm must be an exact release, not a tag or a range: npm@latest moves under every rebuild, and the npm "
        f"it fetched vendored undici 6.29.0 with three HIGH advisories (#317): {version!r}"
    )
    sha512 = npm_setting("NPM_SHA512")
    assert re.fullmatch(r"[0-9a-f]{128}", sha512), (
        f"NPM_SHA512 must be the sha512 of npm {version}'s tarball, in hex (the registry's dist.integrity): {sha512!r}"
    )
    lines = _text().splitlines()
    between = lines[lines.index(f"NPM_VERSION={version}") + 1 : lines.index(f"NPM_SHA512={sha512}")]
    assert all(line.startswith("#") for line in between), (
        f"NPM_SHA512 follows NPM_VERSION, with only comments between, so that a bump changes both: {between}"
    )


# --- install-npm, run with stand-ins -------------------------------------------

#: Each stand-in writes its arguments to $STUB_LOG, one line per call.
STUBS = {
    # writes $STUB_TARBALL where `-o` says
    "curl": 'echo "curl $*" >> "$STUB_LOG"\n'
    'while [ $# -gt 0 ]; do [ "$1" = -o ] && cp "$STUB_TARBALL" "$2"; shift; done\n',
    "npm": 'echo "npm $*" >> "$STUB_LOG"\n'
    'case "$1" in --version) echo "$STUB_NPM_VERSION" ;; install) exit "${STUB_INSTALL_EXIT:-0}" ;; esac\n',
}


@dataclass
class Run:
    code: int
    output: str
    calls: list[list[str]]

    def called(self, tool: str) -> list[list[str]]:
        return [call for call in self.calls if call[0] == tool]

    def installs(self) -> list[list[str]]:
        return [call for call in self.called("npm") if call[1:2] == ["install"]]


class InstallNpm:
    """A copy of install-npm, run with the stand-ins on PATH."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            stub = self.bin / name
            stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            stub.chmod(0o755)
        # a tarball as the registry serves one
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            manifest = f'{{"name": "npm", "version": "{npm_setting("NPM_VERSION")}"}}\n'.encode()
            info = tarfile.TarInfo("package/package.json")
            info.size = len(manifest)
            archive.addfile(info, io.BytesIO(manifest))
        self.tarball = tmp_path / "npm.tgz"
        self.tarball.write_bytes(gzip.compress(data.getvalue()))
        self.tarball_sha512 = hashlib.sha512(self.tarball.read_bytes()).hexdigest()
        self.tarball_sha256 = hashlib.sha256(self.tarball.read_bytes()).hexdigest()
        self.copy = tmp_path / "install-npm"

    def run(self, *, sha512: str | None = None, npm_version: str | None = None, install_exit: int = 0) -> Run:
        """install-npm with `NPM_SHA512` set to `sha512` (None: as it is; "-": no such line)."""
        text = _text()
        if sha512 == "-":
            text = re.sub(r"^NPM_SHA512=\S*\n", "", text, flags=re.M)
        elif sha512 is not None:
            text = re.sub(r"^NPM_SHA512=\S*$", f"NPM_SHA512={sha512}", text, flags=re.M)
        self.copy.write_text(text, encoding="utf-8")
        log = self.tmp / "calls.log"
        log.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "STUB_LOG": str(log),
            "STUB_TARBALL": str(self.tarball),
            "STUB_NPM_VERSION": npm_version or npm_setting("NPM_VERSION"),
            "STUB_INSTALL_EXIT": str(install_exit),
            "TMPDIR": str(self.tmp),
        }
        done = subprocess.run(["sh", str(self.copy)], env=env, capture_output=True, text=True, timeout=60, check=False)
        calls = [line.split() for line in log.read_text(encoding="utf-8").splitlines()]
        return Run(done.returncode, done.stdout + done.stderr, calls)


def _assert_installed_nothing(done: Run, why: str) -> None:
    assert done.code != 0 and SUCCESS not in done.output, (
        f"install-npm must fail when {why}; it exited {done.code}, saying:\n{done.output}"
    )
    assert not done.installs(), f"install-npm installed npm when {why}: {done.calls}"


@pytest.fixture
def install_npm(tmp_path: Path) -> InstallNpm:
    if shutil.which("sh") is None or shutil.which("sha512sum") is None:
        pytest.skip("needs sh and sha512sum")
    return InstallNpm(tmp_path)


def test_install_npm_installs_the_checked_tarball_offline(install_npm: InstallNpm) -> None:
    done = install_npm.run(sha512=install_npm.tarball_sha512)
    assert done.code == 0 and SUCCESS in done.output, (
        f"install-npm must succeed when the download matches the pin; it exited {done.code}, saying:\n{done.output}"
    )
    [download] = done.called("curl")
    url = REGISTRY_TARBALL.format(version=npm_setting("NPM_VERSION"))
    assert url in download, f"install-npm downloads the pinned release's tarball, {url}: {download}"
    saved = download[download.index("-o") + 1]
    assert done.installs() == [["npm", "install", "-g", "--offline", "--no-update-notifier", saved]], (
        f"npm installs the file that was checked, and fetches nothing else: {done.calls}"
    )
    assert done.calls[-1] == ["npm", "--version"], f"install-npm checks the npm it installed: {done.calls}"


def test_install_npm_refuses_a_tarball_the_pinned_sha512_does_not_match(install_npm: InstallNpm) -> None:
    done = install_npm.run()  # the pinned sha512: the stand-in's tarball is not that npm release
    _assert_installed_nothing(done, "the download's sha512 is not the pinned one")


@pytest.mark.parametrize("sha512", ["", "-"], ids=["empty", "no-line"])
def test_install_npm_refuses_to_run_without_a_checksum(install_npm: InstallNpm, sha512: str) -> None:
    done = install_npm.run(sha512=sha512)
    _assert_installed_nothing(done, "there is no NPM_SHA512")
    assert not done.called("curl"), f"nothing is downloaded without a checksum to check it against: {done.calls}"


def test_install_npm_refuses_a_checksum_that_is_not_a_sha512(install_npm: InstallNpm) -> None:
    done = install_npm.run(sha512=install_npm.tarball_sha256)
    _assert_installed_nothing(done, "NPM_SHA512 is a sha256")
    assert not done.called("curl"), f"nothing is downloaded with a checksum that is not a sha512: {done.calls}"


def test_install_npm_fails_when_npm_is_not_the_pinned_release_after_it(install_npm: InstallNpm) -> None:
    done = install_npm.run(sha512=install_npm.tarball_sha512, npm_version="12.2.1")
    assert done.code != 0 and SUCCESS not in done.output, (
        f"install-npm must fail when the npm it installed is not the pinned release; it exited {done.code}, "
        f"saying:\n{done.output}"
    )


def test_install_npm_fails_when_npm_cannot_install_the_tarball(install_npm: InstallNpm) -> None:
    done = install_npm.run(sha512=install_npm.tarball_sha512, install_exit=1)
    assert done.code != 0 and SUCCESS not in done.output, (
        f"install-npm must fail when npm cannot install the tarball; it exited {done.code}, saying:\n{done.output}"
    )
    assert ["npm", "--version"] not in done.calls, f"install-npm went on after npm failed: {done.calls}"
