"""embry0's copy of the image it cleans the verify daemon with: only the image its id names is ever kept."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
from pathlib import Path

import httpx
import pytest

from embry0.workflows.verification_runs.local_runner import probe_image
from embry0.workflows.verification_runs.local_runner.probe_image import KeptImage, write_image
from tests.unit.workflows.verification_runs.docker_daemon import Daemon, archive_of
from tests.unit.workflows.verification_runs.local_runner_clock import Clock

LAYERS = [b"bash" * 1000, b"timeout"]


def _claims(size: int) -> bytes:
    """An extended header that claims ``size`` bytes."""
    entry = tarfile.TarInfo("x")
    entry.type, entry.size = tarfile.XHDTYPE, size
    return entry.tobuf(format=tarfile.USTAR_FORMAT)


def test_an_archive_is_the_image_only_when_every_digest_matches(tmp_path: Path) -> None:
    identity, whole = archive_of(LAYERS)
    other, _ = archive_of([b"another"])
    config = archive_of(LAYERS, config=b'{"rootfs": {"diff_ids": []}}')[1]
    with tarfile.open(fileobj=io.BytesIO(whole)) as tar:
        files = {m.name: tar.extractfile(m).read() for m in tar}  # type: ignore[union-attr]
    turned = b"".join(_entry(name, data) for name, data in reversed(files.items()))  # the first layer comes last
    (listed,) = json.loads(files["manifest.json"])
    fewer = json.dumps([{**listed, "Layers": listed["Layers"][:1]}]).encode()
    short = b"".join(_entry(name, data) for name, data in {**files, "manifest.json": fewer}.items())
    cases = {
        "fewer layers than it names": (short, identity, False),
        "in another order": (turned, identity, True),
        "cut in its last layer": (turned[:-3000], identity, False),
        "whole": (whole, identity, True),
        "another image": (whole, other, False),
        "a changed layer": (whole.replace(b"timeout", b"timeouT"), identity, False),
        "a changed configuration": (config, identity, False),
        "cut": (whole[: len(whole) // 2], identity, False),
        "no tar": (b"{}" * 1000, identity, False),
        "empty": (b"", identity, False),
        "too many entries": (archive_of(LAYERS, extra=5000)[1], identity, False),
        "a header of 1 GiB": (_claims(1 << 30) + whole, identity, False),
        "a short extended header": (_claims(512) + bytes(512) + whole, identity, True),
    }
    path = tmp_path / "image.tar"
    for what, (data, image, expected) in cases.items():
        path.write_bytes(data)
        assert write_image(path, image, tmp_path / "out.tar") is expected, what


def test_an_image_with_no_layers_or_fewer_than_it_names_is_none(tmp_path: Path) -> None:
    identity, archive = archive_of(LAYERS)
    path = tmp_path / "image.tar"
    path.write_bytes(archive.replace(b'"Layers": [', b'"Layerz": ['))
    assert not write_image(path, identity, tmp_path / "out.tar")
    nothing, archive = archive_of([])
    path.write_bytes(archive)
    assert not write_image(path, nothing, tmp_path / "out.tar")


def test_nothing_of_an_archive_is_read_whole_on_its_word(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = tarfile.TarInfo("manifest.json")
    entry.size = -512
    with pytest.raises(ValueError, match="no size"):  # a read of a negative length reads all there is
        probe_image._entries(io.BytesIO(entry.tobuf(format=tarfile.GNU_FORMAT)))  # noqa: SLF001
    identity, archive = archive_of(LAYERS)
    path = tmp_path / "image.tar"
    path.write_bytes(archive)
    monkeypatch.setattr(probe_image, "_DOCUMENT_BYTES", 100)
    assert not write_image(path, identity, tmp_path / "out.tar")


def _entry(name: str, data: bytes, **pax: str) -> bytes:
    entry = tarfile.TarInfo(name)
    entry.size, entry.pax_headers = len(data), pax
    return entry.tobuf(format=tarfile.PAX_FORMAT) + data + bytes(-len(data) % tarfile.BLOCKSIZE)


def _with_another(archive: bytes, how: str) -> bytes:
    """``archive`` with a second image, under a name of someone else's, listed in its manifest or in a second one that
    only a reader of extended headers sees."""
    other = b"planted"
    config = json.dumps({"rootfs": {"type": "layers", "diff_ids": [f"sha256:{hashlib.sha256(other).hexdigest()}"]}})
    listed = {"Config": "c.json", "RepoTags": ["postgres:16"], "Layers": ["l.tar"]}
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        own = json.loads(tar.extractfile("manifest.json").read())  # type: ignore[union-attr]
        end = tar.getmember("manifest.json").offset
    parts = archive[:end] + _entry("c.json", config.encode()) + _entry("l.tar", other)
    both = json.dumps([*own, listed]).encode()
    if how == "listed":
        return parts + _entry("manifest.json", both) + bytes(1024)
    own_manifest = _entry("manifest.json", json.dumps(own).encode())
    return parts + own_manifest + _entry("junk", both, path="manifest.json") + bytes(1024)


@pytest.mark.parametrize("how", ["listed", "renamed"])
async def test_no_other_image_comes_back_with_the_copy(tmp_path: Path, how: str) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, images=[], saved={identity: _with_another(archive, how)})
    kept = KeptImage(tmp_path)
    await kept.keep(daemon.api(), identity)
    assert await kept.restore(daemon.api(), identity) is (how == "renamed")
    assert [i["Id"] for i in daemon.images] == ([identity] if how == "renamed" else []), "another image was loaded"
    if how == "renamed":
        assert daemon.images[0]["RepoTags"] == [f"embry0-verify-runner:{identity[7:19]}"]


async def test_the_copy_names_no_image_and_holds_a_layer_once(tmp_path: Path) -> None:
    identity, archive = archive_of([b"same", b"other", b"same"], tags=["postgres:16", "embry0-verify-runner:probe"])
    daemon = Daemon(Clock().now, images=[], saved={identity: archive})
    kept = KeptImage(tmp_path)
    await kept.keep(daemon.api(), identity)
    with tarfile.open(tmp_path / f"{identity[7:]}.tar") as tar:
        names = tar.getnames()
        (manifest,) = json.loads(tar.extractfile("manifest.json").read())  # type: ignore[union-attr]
    assert manifest["RepoTags"] is None and len(manifest["Layers"]) == 3 and len(names) == len(set(names)) == 4
    assert await kept.restore(daemon.api(), identity)
    assert daemon.images[0]["RepoTags"] == [f"embry0-verify-runner:{identity[7:19]}"], "a name came back with it"


@pytest.mark.parametrize("damage", ["cut", "empty", "changed"])
async def test_a_damaged_copy_is_made_again(tmp_path: Path, damage: str) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, images=[], saved={identity: archive})
    kept = KeptImage(tmp_path)
    await kept.keep(daemon.api(), identity)
    (copy,) = tmp_path.iterdir()
    whole = copy.read_bytes()
    copy.write_bytes({"cut": whole[:3000], "empty": b"", "changed": whole.replace(b"timeout", b"timeouT")}[damage])
    assert not await kept.restore(daemon.api(), identity)
    await kept.keep(daemon.api(), identity)
    assert copy.read_bytes() == whole and await kept.restore(daemon.api(), identity)


async def test_a_copy_is_on_the_disk_before_it_has_its_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    identity, archive = archive_of(LAYERS)
    flushed: list[tuple[int, list[str]]] = []

    def fsync(handle: int) -> None:
        flushed.append((os.fstat(handle).st_size, [p.name for p in tmp_path.glob("*.tar")]))

    monkeypatch.setattr(os, "fsync", fsync)
    await KeptImage(tmp_path).keep(Daemon(Clock().now, saved={identity: archive}).api(), identity)
    (copy,) = tmp_path.iterdir()
    assert flushed == [(copy.stat().st_size, [])]


@pytest.mark.parametrize("what", ["500", "no answer", "disk"])
async def test_a_copy_that_failed_for_another_reason_is_made_at_the_next_run(tmp_path: Path, what: str) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, saved={identity: archive})
    kept = KeptImage(tmp_path / "probe")
    if what == "disk":
        (tmp_path / "probe").write_text("no directory")
    else:

        def broken(_request: httpx.Request) -> httpx.Response:
            if what == "500":
                return httpx.Response(500, json={"message": "busy"})
            raise httpx.ConnectError("gone")

        daemon.broken = broken
    await kept.keep(daemon.api(), identity)
    daemon.broken = None
    if what == "disk":
        (tmp_path / "probe").unlink()
    await kept.keep(daemon.api(), identity)
    assert [p.name for p in (tmp_path / "probe").iterdir()] == [f"{identity[7:]}.tar"], "it was not tried again"


async def test_a_copy_the_daemon_made_up_is_not_kept_nor_asked_for_at_once_again(tmp_path: Path) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, saved={identity: archive.replace(b"timeout", b"planted")})
    kept = KeptImage(tmp_path)
    for _ in range(2):
        await kept.keep(daemon.api(), identity)
    assert list(tmp_path.iterdir()) == [] and len(daemon.requests) == 1
    assert not await kept.restore(daemon.api(), identity)


async def test_one_bad_answer_does_not_end_the_copying_for_good(tmp_path: Path) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, saved={identity: archive.replace(b"timeout", b"planted")})
    at = [0.0]
    kept = KeptImage(tmp_path, lambda: at[0])
    await kept.keep(daemon.api(), identity)
    daemon.saved[identity] = archive
    at[0] = 3599.0
    await kept.keep(daemon.api(), identity)
    assert list(tmp_path.iterdir()) == [] and len(daemon.requests) == 1
    at[0] = 3600.0
    await kept.keep(daemon.api(), identity)
    assert [p.name for p in tmp_path.iterdir()] == [f"{identity[7:]}.tar"], "it was never tried again"


async def test_an_image_over_the_limit_is_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_image, "MAX_BYTES", 1024)
    identity, archive = archive_of(LAYERS)
    daemon, kept = Daemon(Clock().now, saved={identity: archive}), KeptImage(tmp_path)
    for _ in range(2):
        await kept.keep(daemon.api(), identity)
    assert list(tmp_path.iterdir()) == [] and len(daemon.requests) == 1, "it was copied again at once"


async def test_one_copy_is_kept_and_read_from_the_daemon_once(tmp_path: Path) -> None:
    first, second = archive_of(LAYERS), archive_of([b"newer"])
    daemon = Daemon(Clock().now, saved=dict([first, second]))
    for identity, _ in (first, first, second):
        await KeptImage(tmp_path).keep(daemon.api(), identity)
    assert [p.name for p in tmp_path.iterdir()] == [f"{second[0][7:]}.tar"]
    assert len(daemon.requests) == 2


async def test_a_load_the_daemon_did_not_take_is_no_restore(tmp_path: Path) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, saved={identity: archive})
    kept = KeptImage(tmp_path)
    await kept.keep(daemon.api(), identity)
    daemon.stuck.add("load")
    assert not await kept.restore(daemon.api(), identity)
    daemon.stuck.clear()
    assert await kept.restore(daemon.api(), identity)


def test_the_tar_reader_agrees_with_tarfile() -> None:
    _, archive = archive_of(LAYERS, extra=3)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        expected = {m.name: (m.offset_data + 1024, m.size) for m in tar}
    after = _claims(512) + bytes(512) + archive  # an extended header is no file of the archive's
    assert probe_image._entries(io.BytesIO(after)) == expected  # noqa: SLF001
