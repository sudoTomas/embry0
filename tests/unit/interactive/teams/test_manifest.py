"""The Teams app package (spec 2026-12-10, section 7.1).

The manifest was checked once against Microsoft's published schema for
version 1.30 (0 errors; the same check flags a manifest without its
developer, or with a scope misspelt). These tests pin what the spec asks of
it, and that the icons are the PNGs Teams takes.
"""

from __future__ import annotations

import io
import struct
import tomllib
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest

from tests.unit.interactive.teams import teams

APP_ID = "0f0e0d0c-0000-1111-2222-333344445555"
CONFIG = {
    "teams_app_id": APP_ID,
    "teams_tenant_id": "11111111-2222-3333-4444-555555555555",
    "bot_public_base_url": "https://bot.example.org",
    "teams_bot_name": "",
    "teams_bot_short_description": "",
}


def _png(data: bytes) -> tuple[int, int, list[bytes]]:
    """The width, the height and the RGBA rows of a PNG this generator writes (no filters, one IDAT)."""
    assert data[:8] == b"\x89PNG\r\n\x1a\n", "a PNG signature"
    chunks: dict[bytes, bytes] = {}
    at = 8
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        kind = data[at + 4 : at + 8]
        body = data[at + 8 : at + 8 + length]
        (crc,) = struct.unpack(">I", data[at + 8 + length : at + 12 + length])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF, f"the {kind!r} chunk's checksum holds"
        chunks[kind] = body
        at += 12 + length
    width, height, depth, color_type = struct.unpack(">IIBB", chunks[b"IHDR"][:10])
    assert (depth, color_type) == (8, 6), "8-bit RGBA"
    raw = zlib.decompress(chunks[b"IDAT"])
    stride = 1 + width * 4
    return width, height, [raw[y * stride + 1 : (y + 1) * stride] for y in range(height)]


def test_the_manifest_names_the_bot_its_host_and_the_self_install_application() -> None:
    manifest = teams("manifest").manifest(CONFIG)
    assert manifest["manifestVersion"] == "1.30"
    assert manifest["$schema"] == "https://developer.microsoft.com/json-schemas/teams/v1.30/MicrosoftTeams.schema.json"
    assert manifest["id"] == APP_ID
    assert manifest["bots"] == [
        {"botId": APP_ID, "scopes": ["personal", "groupChat"], "supportsFiles": False, "isNotificationOnly": False}
    ]
    assert manifest["validDomains"] == ["bot.example.org"]
    assert manifest["webApplicationInfo"] == {"id": APP_ID, "resource": f"api://bot.example.org/{APP_ID}"}
    assert manifest["icons"] == {"color": "color.png", "outline": "outline.png"}


def test_the_name_and_short_description_are_the_configuration_s_or_embry0_s() -> None:
    plain = teams("manifest").manifest(CONFIG)
    assert plain["name"] == {"short": "embry0", "full": "embry0"}
    assert plain["description"]["short"] == "Software that is alive."
    named = teams("manifest").manifest(dict(CONFIG, teams_bot_name="Helper", teams_bot_short_description="Asks."))
    assert named["name"] == {"short": "Helper", "full": "Helper"} and named["description"]["short"] == "Asks."
    assert len(named["description"]["full"]) <= 4000


def test_the_developer_links_are_the_project_s_own() -> None:
    pyproject = tomllib.loads((Path(__file__).resolve().parents[4] / "pyproject.toml").read_text())
    developer = teams("manifest").manifest(CONFIG)["developer"]
    assert developer["websiteUrl"] == pyproject["project"]["urls"]["Repository"]
    assert all(developer[k].startswith("https://") for k in ("websiteUrl", "privacyUrl", "termsOfUseUrl"))
    assert len(developer["name"]) <= 32


@pytest.mark.parametrize(
    ("over", "says"),
    [
        ({"teams_app_id": ""}, "teams_app_id"),
        ({"teams_app_id": "not-a-guid"}, "teams_app_id"),
        ({"bot_public_base_url": ""}, "bot_public_base_url"),
        ({"bot_public_base_url": "http://bot.example.org"}, "bot_public_base_url"),
    ],
)
def test_a_configuration_without_the_app_or_its_address_makes_no_package(over: dict[str, Any], says: str) -> None:
    with pytest.raises(teams("manifest").ManifestNotConfigured, match=says):
        teams("manifest").package(dict(CONFIG, **over))


def test_the_package_holds_the_manifest_and_two_icons_at_its_root() -> None:
    archive = zipfile.ZipFile(io.BytesIO(teams("manifest").package(CONFIG)))
    assert sorted(archive.namelist()) == ["color.png", "manifest.json", "outline.png"]
    import json

    assert json.loads(archive.read("manifest.json")) == teams("manifest").manifest(CONFIG)


def test_the_color_icon_is_192_pixels_and_opaque() -> None:
    width, height, rows = _png(teams("manifest").color_icon())
    assert (width, height) == (192, 192)
    assert all(row[3::4] == b"\xff" * 192 for row in rows), "full bleed: no transparent pixel"
    assert rows[0][:3] == bytes.fromhex(teams("manifest").ACCENT[1:]), "the corner is embry0's color"
    assert b"\xff\xff\xff\xff" in b"".join(rows), "the ring is white"


def test_the_outline_icon_is_32_pixels_white_on_transparent() -> None:
    width, height, rows = _png(teams("manifest").outline_icon())
    assert (width, height) == (32, 32)
    pixels = [row[x : x + 4] for row in rows for x in range(0, len(row), 4)]
    assert pixels[0][3] == 0, "the corner is transparent"
    assert all(p[:3] == b"\xff\xff\xff" for p in pixels), "every pixel is white; only its opacity varies"
    assert any(p[3] == 255 for p in pixels), "the outline is drawn"
