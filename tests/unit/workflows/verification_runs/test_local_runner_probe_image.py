"""embry0's copy of the image it cleans the verify daemon with: only the image its id names is ever kept."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from embry0.workflows.verification_runs.local_runner import probe_image
from embry0.workflows.verification_runs.local_runner.probe_image import KeptImage, is_image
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
    cases = {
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
        assert is_image(path, image) is expected, what


def test_an_image_with_no_layers_or_fewer_than_it_names_is_none(tmp_path: Path) -> None:
    identity, archive = archive_of(LAYERS)
    path = tmp_path / "image.tar"
    path.write_bytes(archive.replace(b'"Layers": [', b'"Layerz": ['))
    assert not is_image(path, identity)
    nothing, archive = archive_of([])
    path.write_bytes(archive)
    assert not is_image(path, nothing)


def test_nothing_of_an_archive_is_read_whole_on_its_word(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    entry = tarfile.TarInfo("manifest.json")
    entry.size = -512
    with pytest.raises(ValueError, match="no size"):  # a read of a negative length reads all there is
        probe_image._entries(io.BytesIO(entry.tobuf(format=tarfile.GNU_FORMAT)))  # noqa: SLF001
    identity, archive = archive_of(LAYERS)
    path = tmp_path / "image.tar"
    path.write_bytes(archive)
    monkeypatch.setattr(probe_image, "_DOCUMENT_BYTES", 100)
    assert not is_image(path, identity)


async def test_a_copy_the_daemon_made_up_is_not_kept_nor_asked_for_again(tmp_path: Path) -> None:
    identity, archive = archive_of(LAYERS)
    daemon = Daemon(Clock().now, saved={identity: archive.replace(b"timeout", b"planted")})
    kept = KeptImage(tmp_path)
    for _ in range(2):
        await kept.keep(daemon.api(), identity)
    assert list(tmp_path.iterdir()) == [] and len(daemon.requests) == 1
    assert not await kept.restore(daemon.api(), identity)


async def test_an_image_over_the_limit_is_not_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe_image, "MAX_BYTES", 1024)
    identity, archive = archive_of(LAYERS)
    await KeptImage(tmp_path).keep(Daemon(Clock().now, saved={identity: archive}).api(), identity)
    assert list(tmp_path.iterdir()) == []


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
