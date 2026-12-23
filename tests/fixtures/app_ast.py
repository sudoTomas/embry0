"""Shared AST/source helpers for wiring tests over ``embry0/api/app.py`` and its split modules (#901)."""

from __future__ import annotations

import ast
import pathlib
from collections.abc import Iterator

import embry0.api.app as app_module

_APP_MODULE_NAMES = (
    "app.py",
    "_startup_checks.py",
    "_runtime_helpers.py",
    "_watcher_helpers.py",
    "_state_init.py",
    "_routers.py",
)


def app_source_paths() -> list[pathlib.Path]:
    api_dir = pathlib.Path(app_module.__file__).parent
    return [api_dir / name for name in _APP_MODULE_NAMES if (api_dir / name).exists()]


def app_source_text() -> str:
    return "\n\n".join(path.read_text(encoding="utf-8") for path in app_source_paths())


def app_ast_trees() -> list[ast.Module]:
    return [ast.parse(path.read_text(encoding="utf-8"), filename=str(path)) for path in app_source_paths()]


def app_combined_module() -> ast.Module:
    body: list[ast.stmt] = []
    for tree in app_ast_trees():
        body.extend(tree.body)
    return ast.Module(body=body, type_ignores=[])


def app_walk() -> Iterator[ast.AST]:
    for tree in app_ast_trees():
        yield from ast.walk(tree)
