"""embry0 teams — the Teams app package (spec 2026-12-10, section 7.1).

    embry0 teams manifest --out embry0-teams.zip

reads the integration configuration from the running orchestrator
(``GET /api/v1/config/integrations``) and writes the app package an
operator uploads to their organization's Teams app catalog: the manifest
and its two icons (:mod:`embry0.interactive.teams.manifest`). The
configuration must name the Teams app id and the bot's public address
first. ``docs/teams.md`` has the whole setup.

Exit codes are :mod:`embry0.cli.exit_codes`': 0 written, 1 refused (the
configuration lacks what the package needs), 2 usage (the file cannot be
written), 4 unavailable (the orchestrator cannot be reached, refused the
key, or failed).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import httpx

from embry0.cli.exit_codes import OK, REFUSED, UNAVAILABLE, USAGE


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def _manifest(args: argparse.Namespace, client: httpx.Client) -> int:
    from embry0.interactive.teams.manifest import ManifestNotConfigured, manifest, package

    try:
        response = client.get("/api/v1/config/integrations")
    except httpx.HTTPError as exc:
        _err(f"cannot reach the orchestrator ({type(exc).__name__})")
        return UNAVAILABLE
    if response.status_code != 200:
        _err(f"the orchestrator answered HTTP {response.status_code} for the integrations")
        return UNAVAILABLE
    config = response.json()
    try:
        content = package(config)
        written = manifest(config)
    except ManifestNotConfigured as exc:
        _err(f"refused: {exc}. Set it with PUT /api/v1/config/integrations (docs/teams.md).")
        return REFUSED
    out = Path(args.out)
    try:
        out.write_bytes(content)
    except OSError as exc:
        _err(f"cannot write {out}: {exc.strerror or type(exc).__name__}")
        return USAGE
    print(f"wrote {out}: app {written['id']}, bot host {written['validDomains'][0]}, package {written['version']}")
    print("Upload it to your Teams app catalog, then set teams_catalog_app_id to the id the catalog gives it.")
    return OK


def run(
    args: argparse.Namespace,
    *,
    base_url: str = "http://localhost:8200",
    api_key: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> int:
    """Run one verb; answers its exit code. ``transport`` stands in for the network in tests."""
    headers = {"X-Requested-With": "XMLHttpRequest"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    with httpx.Client(
        base_url=base_url, headers=headers, timeout=httpx.Timeout(60.0, connect=10.0), transport=transport
    ) as client:
        return _manifest(args, client)


def add_parser(subparsers: Any) -> None:
    """The ``teams`` subcommand and its verb."""
    parser = subparsers.add_parser(
        "teams",
        help="Write the Teams app package for this deployment's bot",
        description=__doc__.split("\n\n")[0] if __doc__ else None,
    )
    verbs = parser.add_subparsers(dest="action", required=True)
    manifest = verbs.add_parser("manifest", help="Write the Teams app package (manifest.json and icons) as a zip")
    manifest.add_argument("--out", default="embry0-teams.zip", help="the zip to write (default: embry0-teams.zip)")
    manifest.add_argument(
        "--api-url", default=None, help="Orchestrator base URL (default: EMBRY0_API_URL or http://localhost:8200)"
    )
    manifest.add_argument(
        "--api-key", default=None, help="Bearer key (default: EMBRY0_API_KEY / API_KEY env, then ./.env)"
    )
