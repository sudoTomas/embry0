"""The Teams app package an operator uploads to their organization's app catalog (spec 2026-12-10, section 7.1).

``embry0 teams manifest --out embry0-teams.zip`` writes it from the
integration configuration: ``manifest.json`` and its two icons.

- The manifest follows schema :data:`MANIFEST_VERSION`, the version current
  when this generator was written; Teams keeps accepting older versions.
- Its ``id`` is the app id. The bot is the one in ``bots``, in the personal
  and group chat scopes, with no files.
- ``validDomains`` is the bot's hostname, and ``webApplicationInfo`` names
  the app id, which the self-installation permission requires: with another
  id, Graph lists no installation and the installer cannot see its own.
- The name and short description are the configuration's; the long
  description and the developer are embry0's own.
- :data:`PACKAGE_VERSION` rises when the package changes, and the operator
  then uploads it again (section 7.4, upgrades).

The icons are drawn here, with no image library: a white ring on embry0's
color, 192 pixels square, and the same ring in white on transparent, 32
pixels square, as Teams asks for its color and outline icons.
"""

from __future__ import annotations

import io
import json
import math
import re
import struct
import zipfile
import zlib
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import urlsplit

from embry0.branding import APP_NAME, BOT_NAME, BOT_SHORT_DESCRIPTION

#: The manifest schema the package is written to.
MANIFEST_VERSION: Final = "1.30"
SCHEMA_URL: Final = f"https://developer.microsoft.com/json-schemas/teams/v{MANIFEST_VERSION}/MicrosoftTeams.schema.json"
#: The package's own version: raise it when the package changes, so Teams takes the upload as an upgrade.
PACKAGE_VERSION: Final = "1.0.0"
#: embry0's color, the icons' and the accent.
ACCENT: Final = "#5B4FD6"
#: The project's home, its security policy and its license: the developer's links a manifest must carry.
PROJECT_URL: Final = "https://github.com/sudoTomas/embry0"
DEVELOPER_LINKS: Final = {
    "websiteUrl": PROJECT_URL,
    "privacyUrl": f"{PROJECT_URL}/blob/main/SECURITY.md",
    "termsOfUseUrl": f"{PROJECT_URL}/blob/main/LICENSE",
}
FULL_DESCRIPTION: Final = (
    f"{APP_NAME} asks the people it works for when it needs a decision: a question an agent has, a paused job, a "
    "merge waiting for approval. Each comes as a card with its answers as buttons, and the card changes in place "
    "once it is answered, anywhere."
)
COLOR_ICON: Final = "color.png"
OUTLINE_ICON: Final = "outline.png"
_GUID: Final = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class ManifestNotConfigured(ValueError):
    """The integration configuration lacks what the package needs: the app id or the bot's public address."""


def bot_hostname(config: Mapping[str, Any]) -> str:
    base = str(config.get("bot_public_base_url") or "")
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname:
        raise ManifestNotConfigured("bot_public_base_url is not set: the package names the bot's hostname")
    return parts.hostname


def manifest(config: Mapping[str, Any]) -> dict[str, Any]:
    """``manifest.json`` for the integration configuration ``config`` (``GET /api/v1/config/integrations``)."""
    app_id = str(config.get("teams_app_id") or "").lower()
    if not _GUID.fullmatch(app_id):
        raise ManifestNotConfigured("teams_app_id is not set: the package names the bot's app id")
    host = bot_hostname(config)
    name = str(config.get("teams_bot_name") or "") or BOT_NAME
    short = str(config.get("teams_bot_short_description") or "") or BOT_SHORT_DESCRIPTION
    return {
        "$schema": SCHEMA_URL,
        "manifestVersion": MANIFEST_VERSION,
        "version": PACKAGE_VERSION,
        "id": app_id,
        "developer": {"name": APP_NAME, **DEVELOPER_LINKS},
        "name": {"short": name, "full": name},
        "description": {"short": short, "full": FULL_DESCRIPTION},
        "icons": {"color": COLOR_ICON, "outline": OUTLINE_ICON},
        "accentColor": ACCENT,
        "bots": [
            {
                "botId": app_id,
                "scopes": ["personal", "groupChat"],
                "supportsFiles": False,
                "isNotificationOnly": False,
            }
        ],
        "validDomains": [host],
        "webApplicationInfo": {"id": app_id, "resource": f"api://{host}/{app_id}"},
    }


def package(config: Mapping[str, Any]) -> bytes:
    """The app package, a zip of the manifest and its icons at its root."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest(config), indent=2) + "\n")
        archive.writestr(COLOR_ICON, color_icon())
        archive.writestr(OUTLINE_ICON, outline_icon())
    return buffer.getvalue()


def _png(size: int, pixel: Any) -> bytes:
    """A ``size`` square RGBA PNG whose pixel at (x, y) is ``pixel(x, y)``, a 4-tuple of 0-255."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    rows = b"".join(b"\x00" + bytes(c for x in range(size) for c in pixel(x, y)) for y in range(size))
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(rows, 9)) + chunk(b"IEND", b"")


def _ring(size: int, outer: float, inner: float) -> Any:
    """How much of the pixel (x, y) a ring of radii ``outer`` and ``inner`` (fractions of the half size) covers,
    0 to 1, sampled four by four."""
    half = size / 2

    def coverage(x: int, y: int) -> float:
        inside = 0
        for i in range(4):
            for j in range(4):
                dx, dy = x + (i + 0.5) / 4 - half, y + (j + 0.5) / 4 - half
                r = math.hypot(dx, dy) / half
                inside += inner <= r <= outer
        return inside / 16

    return coverage


def _hex(color: str) -> tuple[int, int, int]:
    return int(color[1:3], 16), int(color[3:5], 16), int(color[5:7], 16)


def color_icon() -> bytes:
    """192 pixels: a white ring on embry0's color, full bleed, inside Teams' 120-pixel safe area."""
    ring = _ring(192, 0.58, 0.40)
    background = _hex(ACCENT)

    def pixel(x: int, y: int) -> tuple[int, int, int, int]:
        c = ring(x, y)
        r, g, b = (round(channel + (255 - channel) * c) for channel in background)
        return r, g, b, 255

    return _png(192, pixel)


def outline_icon() -> bytes:
    """32 pixels: the ring in white on a transparent background."""
    ring = _ring(32, 0.88, 0.60)
    return _png(32, lambda x, y: (255, 255, 255, round(255 * ring(x, y))))
