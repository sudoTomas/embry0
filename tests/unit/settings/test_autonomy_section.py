"""The ``autonomy`` section of the settings document (#897): graduated autonomy levels & L3 guardrails."""

from __future__ import annotations

from typing import Any

import pytest

from embry0.settings.document import DocumentInvalid, check, load_yaml, read_sections
from embry0.settings.sections import CATALOG


def _stored(document: dict[str, Any]) -> Any:
    try:
        return check(CATALOG, document, stored={}).data
    except DocumentInvalid as exc:
        return [(problem.loc, problem.msg) for problem in exc.problems]


def _read(data: dict[str, Any]) -> dict[str, Any] | None:
    model = read_sections(CATALOG, data).models.get("autonomy")
    return None if model is None else model.model_dump(mode="json")


def test_defaults_keep_l1_and_empty_auto_merge_allowlist() -> None:
    assert _read({}) == {
        "level": "L1",
        "auto_merge_paths": [],
        "auto_merge_min_merge_rate": 0.9,
        "auto_merge_min_samples": 10,
        "auto_merge_require_qa": True,
    }


def test_operator_yaml_parses_and_roundtrips() -> None:
    text = (
        "autonomy:\n"
        "  level: L3\n"
        "  auto_merge_paths:\n"
        "    - 'docs/**'\n"
        "    - 'tests/**'\n"
        "  auto_merge_min_merge_rate: 0.95\n"
        "  auto_merge_min_samples: 20\n"
        "  auto_merge_require_qa: true\n"
    )
    data = _stored(load_yaml(text))
    assert data == {
        "autonomy": {
            "level": "L3",
            "auto_merge_paths": ["docs/**", "tests/**"],
            "auto_merge_min_merge_rate": 0.95,
            "auto_merge_min_samples": 20,
            "auto_merge_require_qa": True,
        }
    }
    assert _read(data) == data["autonomy"]


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("level", "L4"),
        ("level", "l1"),
        ("auto_merge_paths", "docs/**"),
        ("auto_merge_paths", [""]),
        ("auto_merge_paths", [" docs/**"]),
        ("auto_merge_paths", ["docs/** "]),
        ("auto_merge_paths", ["/etc/passwd"]),
        ("auto_merge_paths", ["../secrets/**"]),
        ("auto_merge_paths", ["./docs/**"]),
        ("auto_merge_paths", ["docs/./a.md"]),
        ("auto_merge_paths", ["docs\\**"]),
        ("auto_merge_paths", ["docs/"]),
        ("auto_merge_paths", ["docs//a.md"]),
        ("auto_merge_paths", ["**"]),
        ("auto_merge_paths", ["docs/**/**/a.md"]),
        ("auto_merge_paths", ["docs/a**b/*.md"]),
        ("auto_merge_paths", ["docs/**", "docs/**"]),
        ("auto_merge_paths", ["docs/\nfoo"]),
        ("auto_merge_min_merge_rate", 0.4),
        ("auto_merge_min_merge_rate", 1.1),
        ("auto_merge_min_samples", 0),
        ("auto_merge_min_samples", 1001),
        ("auto_merge_require_qa", "yes"),
    ],
)
def test_invalid_autonomy_values_are_refused(key: str, value: Any) -> None:
    problems = _stored({"autonomy": {key: value}})
    assert isinstance(problems, list) and problems, f"expected refusal for autonomy.{key}={value!r}"
    assert any(loc == ("autonomy", key) for loc, _ in problems), problems


def test_autonomy_keys_are_overridable_at_org_and_repo_layers() -> None:
    section = CATALOG.get("autonomy")
    assert section is not None
    expected = frozenset(
        {
            "level",
            "auto_merge_paths",
            "auto_merge_min_merge_rate",
            "auto_merge_min_samples",
            "auto_merge_require_qa",
        }
    )
    assert section.org_keys == expected
    assert section.repo_keys == expected
