"""The Teams channel of question cards (spec 2026-12-10, section 7)."""

from __future__ import annotations

import importlib
from typing import Any

import pytest


def teams(name: str) -> Any:
    """``embry0.interactive.teams.<name>``, or a failure saying what it holds, so a test fails with its own message on
    a tree without it rather than at collection."""
    try:
        return importlib.import_module(f"embry0.interactive.teams.{name}")
    except ModuleNotFoundError:
        pytest.fail(f"embry0.interactive.teams.{name} is part of the Teams adapter (spec 2026-12-10, section 7)")
