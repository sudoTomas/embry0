"""The sandbox images run npm on tar 8.

npm 12.2.1, the npm the sandbox images pin, vendors tar 7.5.22, whose HIGH
advisories only tar 8 fixes, and no npm release vendors tar 8 yet. tar 8 is a
new API, so it does not drop in: infra/npm/use-tar8 puts it in place of npm's
tar and applies infra/npm/tar8.patch, which moves npm's tar calls to it. The
patch is made for one npm release, and the build checks npm with it.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.unit.infra.test_orchestrator_image_scan import _instructions
from tests.unit.infra.test_sandbox_image_scan import DOCKERFILES, _npm_pins

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "infra" / "npm" / "use-tar8"
PATCH = ROOT / "infra" / "npm" / "tar8.patch"
MOUNT = "--mount=type=bind,source=infra/npm,target=/opt/npm"
RUN_SCRIPT = "sh /opt/npm/use-tar8"
#: The files of npm 12.2.1 that call tar, each moved to tar 8's API, and the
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


def _text(path: Path) -> str:
    assert path.is_file(), f"{path.relative_to(ROOT)} is missing: the sandbox images' npm would run on tar 7"
    return path.read_text(encoding="utf-8")


def _setting(name: str) -> str:
    found = re.findall(rf"^{name}=(\S+)$", _text(SCRIPT), re.MULTILINE)
    assert len(found) == 1, f"{SCRIPT.relative_to(ROOT)} sets {name} once: {found}"
    return found[0]


def test_each_sandbox_image_puts_npm_on_tar_8_where_it_installs_npm() -> None:
    for dockerfile in DOCKERFILES:
        steps = [ins for ins in _instructions(dockerfile) if re.search(r"\bnpm install -g npm@", ins)]
        assert len(steps) == 1, f"{dockerfile.name}: one step installs npm: {steps}"
        step = steps[0]
        assert MOUNT in step and RUN_SCRIPT in step, (
            f"{dockerfile.name}: the step that installs npm must mount infra/npm and run use-tar8, so that no "
            f"layer of the image holds npm with the tar it vendors: {step}"
        )
        tar8_at = step.index(RUN_SCRIPT)
        assert step.index("npm install -g npm@") < tar8_at, f"{dockerfile.name}: use-tar8 runs after npm is pinned"
        early = [m.group(0) for m in re.finditer(r"\bnpm install -g (?!npm@)\S+", step) if m.start() < tar8_at]
        assert not early, f"{dockerfile.name}: packages installed by npm before it is on tar 8: {early}"


def test_the_tar_8_patch_is_made_for_the_npm_the_images_pin() -> None:
    pins = {pin for dockerfile in DOCKERFILES for pin in _npm_pins(dockerfile)}
    made_for = _setting("NPM_VERSION")
    assert pins == {made_for}, (
        f"the sandbox images pin npm {sorted(pins)}, and {PATCH.relative_to(ROOT)} is made for npm {made_for}: "
        "make the patch for the new npm, or pin an npm that vendors tar 8 and remove infra/npm"
    )
    assert _text(PATCH).startswith(f"tar8.patch: npm {made_for}'s tar calls")


def test_tar_8_is_one_release_checked_by_its_sha512() -> None:
    version = _setting("TAR_VERSION")
    assert re.fullmatch(r"8\.\d+\.\d+", version), f"one tar 8 release, not a tag or a range: {version}"
    assert tuple(int(part) for part in version.split(".")) >= LOWEST_TAR, (
        f"tar {version} lacks fixes that {'.'.join(map(str, LOWEST_TAR))} has"
    )
    assert re.fullmatch(r"[0-9a-f]{128}", _setting("TAR_SHA512")), "the sha512 of the tarball, in hex"
    script = _text(SCRIPT)
    assert 'echo "$TAR_SHA512  $work/tar.tgz" | sha512sum -c -' in script, "the download is checked before use"


def test_the_patch_moves_each_tar_call_of_npm() -> None:
    patched = set(re.findall(r"^\+\+\+ b/(\S+)$", _text(PATCH), re.MULTILINE))
    assert not TAR_CALLERS - patched, (
        f"npm files that call tar the patch leaves on tar 7's API: {TAR_CALLERS - patched}"
    )
    assert not TAR_DEPENDENTS - patched, (
        f"tar dependents whose range the patch leaves on tar 7: {TAR_DEPENDENTS - patched}"
    )
    assert not patched - TAR_CALLERS - TAR_DEPENDENTS, f"the patch changes more than npm's tar calls: {patched}"
