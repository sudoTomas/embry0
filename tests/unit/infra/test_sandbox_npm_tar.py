"""The sandbox images run npm on tar 8.

npm 12.2.3, the npm the sandbox images pin, vendors tar 7.5.22, whose HIGH
advisories only tar 8 fixes, and no npm release vendors tar 8 yet. tar 8 is a
new API, so it does not drop in: infra/npm/use-tar8 puts it in place of npm's
tar, applies infra/npm/tar8.patch, which moves npm's tar calls to it, and runs
infra/npm/check-tar8.js, which checks npm with it when the image is built. The
patch is made for one npm release.

use-tar8 runs here with stand-ins for npm, curl, git and node, so that what is
checked is what it does: that it stops at the first step that fails.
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
from tests.unit.infra.test_sandbox_npm_pin import RUN_SCRIPT as INSTALL_NPM
from tests.unit.infra.test_sandbox_npm_pin import npm_setting

ROOT = Path(__file__).resolve().parents[3]
NPM = ROOT / "infra" / "npm"
SCRIPT = NPM / "use-tar8"
PATCH = NPM / "tar8.patch"
CHECK = NPM / "check-tar8.js"
MOUNT = "--mount=type=bind,source=infra/npm,target=/opt/npm"
RUN_SCRIPT = "sh /opt/npm/use-tar8"
#: The files of npm 12.2.3 that call tar, each moved to tar 8's API, and the
#: package.json of each package that depends on tar, so that npm accepts tar 8
#: for all of them (`npm ls -g tar`).
TAR_CALLERS = {
    "lib/utils/tar.js",
    "lib/commands/stage/download.js",
    "node_modules/pacote/lib/fetcher.js",
    "node_modules/pacote/lib/dir.js",
    "node_modules/libnpmdiff/lib/tarball.js",
    "node_modules/libnpmdiff/lib/untar.js",
    "node_modules/node-gyp/lib/install.js",
}
TAR_DEPENDENTS = {
    "package.json",
    "node_modules/pacote/package.json",
    "node_modules/libnpmdiff/package.json",
    "node_modules/node-gyp/package.json",
}
#: The lowest tar 8 release with the fixes of every advisory known when this
#: was written (npm/cli#10404).
LOWEST_TAR = (8, 0, 5)
SUCCESS = "runs on tar"


def _text(path: Path) -> str:
    assert path.is_file(), f"{path.relative_to(ROOT)} is missing: the sandbox images need it to run npm on tar 8"
    return path.read_text(encoding="utf-8")


def _setting(name: str) -> str:
    found = re.findall(rf"^{name}=(\S+)$", _text(SCRIPT), re.MULTILINE)
    assert len(found) == 1, f"{SCRIPT.relative_to(ROOT)} sets {name} once: {found}"
    return str(found[0])


def test_each_sandbox_image_puts_npm_on_tar_8_where_it_installs_npm() -> None:
    for dockerfile in DOCKERFILES:
        steps = [ins for ins in _instructions(dockerfile) if INSTALL_NPM in ins]
        assert len(steps) == 1, f"{dockerfile.name}: one step installs npm: {steps}"
        step = steps[0]
        assert MOUNT in step, f"{dockerfile.name}: the step that installs npm must mount infra/npm: {step}"
        commands = [command.strip() for command in step.split("&&")]
        assert RUN_SCRIPT in commands and "||" not in step, (
            f"{dockerfile.name}: the step that installs npm must run `{RUN_SCRIPT}` as a command of its `&&` "
            f"chain, with nothing that lets the step go on when it fails, so that no layer of the image holds "
            f"npm with the tar it vendors: {step}"
        )
        at = commands.index(RUN_SCRIPT)
        assert INSTALL_NPM in commands[:at], f"{dockerfile.name}: use-tar8 runs after npm is installed"
        early = [c for c in commands[:at] if re.match(r"npm install -g (?!npm@)", c)]
        assert not early, f"{dockerfile.name}: packages installed by npm before it is on tar 8: {early}"


def test_the_tar_8_patch_is_made_for_the_npm_the_images_pin() -> None:
    pinned = npm_setting("NPM_VERSION")
    made_for = _setting("NPM_VERSION")
    assert pinned == made_for, (
        f"the sandbox images pin npm {pinned}, and {PATCH.relative_to(ROOT)} is made for npm {made_for}: "
        "make the patch for the new npm, or pin an npm that vendors tar 8 and remove use-tar8, the patch "
        "and check-tar8.js"
    )
    assert _text(PATCH).startswith(f"tar8.patch: npm {made_for}'s tar calls")


def test_tar_8_is_one_release_of_at_least_the_lowest_with_every_fix() -> None:
    version = _setting("TAR_VERSION")
    assert re.fullmatch(r"8\.\d+\.\d+", version), f"one tar 8 release, not a tag or a range: {version}"
    assert tuple(int(part) for part in version.split(".")) >= LOWEST_TAR, (
        f"tar {version} lacks fixes that {'.'.join(map(str, LOWEST_TAR))} has"
    )
    assert re.fullmatch(r"[0-9a-f]{128}", _setting("TAR_SHA512")), "the sha512 of the tarball, in hex"


def test_the_patch_moves_each_tar_call_of_npm() -> None:
    patched = set(re.findall(r"^\+\+\+ b/(\S+)$", _text(PATCH), re.MULTILINE))
    assert not TAR_CALLERS - patched, (
        f"npm files that call tar the patch leaves on tar 7's API: {TAR_CALLERS - patched}"
    )
    assert not TAR_DEPENDENTS - patched, (
        f"tar dependents whose range the patch leaves on tar 7: {TAR_DEPENDENTS - patched}"
    )
    assert not patched - TAR_CALLERS - TAR_DEPENDENTS, f"the patch changes more than npm's tar calls: {patched}"


# --- use-tar8, run with stand-ins ----------------------------------------------

#: Each stand-in writes its arguments to $STUB_LOG, one line per call.
STUBS = {
    "npm": 'echo "npm $*" >> "$STUB_LOG"\n'
    'case "$1" in --version) echo "$STUB_NPM_VERSION" ;; root) echo "$STUB_NPM_ROOT" ;; esac\n',
    # writes $STUB_TARBALL where `-o` says
    "curl": 'echo "curl $*" >> "$STUB_LOG"\n'
    'while [ $# -gt 0 ]; do [ "$1" = -o ] && cp "$STUB_TARBALL" "$2"; shift; done\n',
    "git": 'echo "git $*" >> "$STUB_LOG"\nexit "${STUB_GIT_EXIT:-0}"\n',
    "node": 'echo "node $*" >> "$STUB_LOG"\nexit "${STUB_NODE_EXIT:-0}"\n',
}


@dataclass
class Run:
    code: int
    output: str
    calls: list[str]
    npm_tar: Path

    def called(self, tool: str) -> list[list[str]]:
        return [call.split() for call in self.calls if call.split()[0] == tool]


class UseTar8:
    """A copy of infra/npm, run with the stand-ins on PATH and a stand-in npm directory."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            stub = self.bin / name
            stub.write_text("#!/bin/sh\n" + body, encoding="utf-8")
            stub.chmod(0o755)
        # npm's directory, with the tar it vendors
        self.npm_dir = tmp_path / "global" / "npm"
        self.npm_tar = self.npm_dir / "node_modules" / "tar"
        # a tarball as the registry serves one
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w") as archive:
            manifest = b'{"name": "tar", "version": "8"}\n'
            info = tarfile.TarInfo("package/package.json")
            info.size = len(manifest)
            archive.addfile(info, io.BytesIO(manifest))
        self.tarball = tmp_path / "tar.tgz"
        self.tarball.write_bytes(gzip.compress(data.getvalue()))
        self.tarball_sha512 = hashlib.sha512(self.tarball.read_bytes()).hexdigest()
        self.copy = tmp_path / "npm"

    def run(self, *, npm_version: str | None = None, sha512: str | None = None, git: int = 0, node: int = 0) -> Run:
        """use-tar8 with `TAR_SHA512` set to `sha512`, or as it is; git and node exit with `git` and `node`."""
        shutil.rmtree(self.npm_dir, ignore_errors=True)
        self.npm_tar.mkdir(parents=True)
        (self.npm_tar / "version-7").write_text("tar 7\n", encoding="utf-8")
        shutil.rmtree(self.copy, ignore_errors=True)
        shutil.copytree(NPM, self.copy)
        if sha512 is not None:
            script = self.copy / "use-tar8"
            text = re.sub(r"^TAR_SHA512=\S+$", f"TAR_SHA512={sha512}", script.read_text(encoding="utf-8"), flags=re.M)
            script.write_text(text, encoding="utf-8")
        log = self.tmp / "calls.log"
        log.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ.get('PATH', '/usr/bin:/bin')}",
            "STUB_LOG": str(log),
            "STUB_NPM_VERSION": npm_version or _setting("NPM_VERSION"),
            "STUB_NPM_ROOT": str(self.npm_dir.parent),
            "STUB_TARBALL": str(self.tarball),
            "STUB_GIT_EXIT": str(git),
            "STUB_NODE_EXIT": str(node),
            "TMPDIR": str(self.tmp),
        }
        done = subprocess.run(
            ["sh", str(self.copy / "use-tar8")], env=env, capture_output=True, text=True, timeout=60, check=False
        )
        return Run(
            done.returncode, done.stdout + done.stderr, log.read_text(encoding="utf-8").splitlines(), self.npm_tar
        )


def _assert_stopped(done: Run, why: str) -> None:
    assert done.code != 0 and SUCCESS not in done.output, (
        f"use-tar8 must fail when {why}; it exited {done.code}, saying:\n{done.output}"
    )


@pytest.fixture
def use_tar8(tmp_path: Path) -> UseTar8:
    if shutil.which("sh") is None or shutil.which("sha512sum") is None:
        pytest.skip("needs sh and sha512sum")
    return UseTar8(tmp_path)


def test_use_tar8_replaces_npm_s_tar_applies_the_patch_and_runs_the_check(use_tar8: UseTar8) -> None:
    done = use_tar8.run(sha512=use_tar8.tarball_sha512)
    assert done.code == 0 and SUCCESS in done.output, (
        f"use-tar8 must succeed when each step does; it exited {done.code}, saying:\n{done.output}"
    )
    assert (done.npm_tar / "package.json").is_file() and not (done.npm_tar / "version-7").exists(), (
        f"npm's tar is the downloaded one: {sorted(p.name for p in done.npm_tar.iterdir())}"
    )
    assert done.called("git") == [["git", "apply", str(use_tar8.copy / "tar8.patch")]], done.calls
    assert done.called("node") == [
        [
            "node",
            str(use_tar8.copy / "check-tar8.js"),
            str(use_tar8.npm_dir),
            _setting("TAR_VERSION"),
            str(use_tar8.copy / "tar8.patch"),
        ]
    ], f"use-tar8 runs check-tar8.js on npm's directory: {done.calls}"


def test_use_tar8_refuses_an_npm_the_patch_is_not_made_for(use_tar8: UseTar8) -> None:
    done = use_tar8.run(npm_version="12.2.1")
    _assert_stopped(done, "npm is not the release the patch is made for")
    assert not done.called("curl"), f"nothing is downloaded for another npm: {done.calls}"


def test_use_tar8_stops_at_a_download_that_is_not_the_pinned_tar(use_tar8: UseTar8) -> None:
    done = use_tar8.run()  # the pinned sha512: the stand-in's tarball is not tar 8.1.2
    _assert_stopped(done, "the download's sha512 is not the pinned one")
    assert (done.npm_tar / "version-7").exists(), "npm's tar was replaced by a download whose sha512 is not the pin"
    assert not done.called("git") and not done.called("node"), f"use-tar8 went on after the checksum: {done.calls}"


def test_use_tar8_stops_when_the_patch_does_not_apply(use_tar8: UseTar8) -> None:
    done = use_tar8.run(sha512=use_tar8.tarball_sha512, git=1)
    _assert_stopped(done, "the patch does not apply")
    assert not done.called("node"), f"the check ran on npm with the patch not applied: {done.calls}"


def test_use_tar8_fails_when_the_check_fails(use_tar8: UseTar8) -> None:
    done = use_tar8.run(sha512=use_tar8.tarball_sha512, node=1)
    _assert_stopped(done, "check-tar8.js fails")


def test_the_check_reads_each_download_case_the_patch_exists_for() -> None:
    """check-tar8.js runs at build time, where a unit test cannot: these are the cases it must keep."""
    check = _text(CHECK)
    for case in (
        "a download whose end comes late is recorded with its integrity",
        "a download with no integrity and a changed byte is refused",
        "a download with no integrity, cut short, is refused",
        "a download that decompresses to more than ${MAX_RATIO} times its size is refused",
        "a download with no end is stopped at the same limit",
        "node-gyp checks the headers download whose end comes late",
        "node-gyp refuses a local headers tarball cut short, or a decompression bomb",
        "npm diff of two tarballs, offline",
        "each file the patch changes loads",
    ):
        assert case in check, f"{CHECK.relative_to(ROOT)} no longer checks: {case}"
    assert "path.join(npmDir, 'bin', 'npm-cli.js')" in check, (
        f"{CHECK.relative_to(ROOT)} must run the npm it is given, not the one on PATH"
    )
