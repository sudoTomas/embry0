"""Question cards: the chat-agnostic core (spec 2026-12-10)."""

from __future__ import annotations

import importlib
from typing import Any

import pytest


def core(name: str) -> Any:
    """``embry0.interactive.<name>``, or a failure saying what it holds, so a test fails with its own message on a
    tree without the core rather than at collection."""
    try:
        return importlib.import_module(f"embry0.interactive.{name}")
    except ModuleNotFoundError:
        pytest.fail(f"embry0.interactive.{name} is part of question cards' core (spec 2026-12-10, section 4)")
