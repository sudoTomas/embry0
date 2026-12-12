"""embry0 teams manifest: the app package from the running orchestrator's configuration (spec 2026-12-10, 7.1)."""

from __future__ import annotations

import importlib
import io
import zipfile
from argparse import Namespace
from pathlib import Path
from typing import Any

import httpx
import pytest

CONFIG = {
    "teams_app_id": "0f0e0d0c-0000-1111-2222-333344445555",
    "teams_tenant_id": "11111111-2222-3333-4444-555555555555",
    "teams_catalog_app_id": "",
    "bot_public_base_url": "https://bot.example.org",
    "teams_bot_name": "",
    "teams_bot_short_description": "",
}


def _cli() -> Any:
    try:
        return importlib.import_module("embry0.cli.teams")
    except ModuleNotFoundError:
        pytest.fail("embry0 teams manifest writes the Teams app package (step 2)")


def _answer(status: int, body: Any) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler), seen


def test_it_writes_the_package_from_the_integrations(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    transport, seen = _answer(200, CONFIG)
    out = tmp_path / "embry0-teams.zip"
    code = _cli().run(Namespace(action="manifest", out=str(out)), api_key="k" * 40, transport=transport)
    assert code == 0, capsys.readouterr().err
    (request,) = seen
    assert request.url.path == "/api/v1/config/integrations"
    assert request.headers["Authorization"] == "Bearer " + "k" * 40
    assert sorted(zipfile.ZipFile(io.BytesIO(out.read_bytes())).namelist()) == [
        "color.png",
        "manifest.json",
        "outline.png",
    ]
    said = capsys.readouterr().out
    assert "0f0e0d0c-0000-1111-2222-333344445555" in said and "teams_catalog_app_id" in said


def test_a_configuration_without_the_app_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    transport, _ = _answer(200, dict(CONFIG, teams_app_id=""))
    out = tmp_path / "embry0-teams.zip"
    assert _cli().run(Namespace(action="manifest", out=str(out)), transport=transport) == 1
    assert not out.exists() and "teams_app_id" in capsys.readouterr().err


def test_an_orchestrator_that_refuses_the_key_is_unavailable(tmp_path: Path) -> None:
    transport, _ = _answer(401, {"detail": "no"})
    assert _cli().run(Namespace(action="manifest", out=str(tmp_path / "x.zip")), transport=transport) == 4


def test_a_file_that_cannot_be_written_is_a_usage_error(tmp_path: Path) -> None:
    transport, _ = _answer(200, CONFIG)
    out = tmp_path / "missing-dir" / "x.zip"
    assert _cli().run(Namespace(action="manifest", out=str(out)), transport=transport) == 2


def test_the_command_is_registered() -> None:
    import embry0.cli.__main__ as main

    source = Path(main.__file__).read_text()
    assert '"teams": cmd_teams' in source and "add_teams_parser(subparsers)" in source, (
        "embry0 teams is a command of the CLI"
    )
