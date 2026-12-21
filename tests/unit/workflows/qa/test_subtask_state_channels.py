"""SubTaskState channel safety against concurrent superstep updates (#892)."""

from __future__ import annotations

from typing import get_args, get_origin, get_type_hints

import pytest
from langgraph.channels.last_value import LastValue

from embry0.orchestration.channels import FoldingLastValue
from embry0.workflows.qa.subtask_graph import build_subtask_graph
from embry0.workflows.qa.subtask_state import SubTaskState


def test_subtask_state_fields_use_folding_channels() -> None:
    """Every SubTaskState key uses FoldingLastValue so concurrent writes never crash with InvalidUpdateError."""
    hints = get_type_hints(SubTaskState, include_extras=True)
    plain = []
    for name, hint in hints.items():
        args = get_args(hint)
        has_folding = any(
            (isinstance(meta, type) and issubclass(meta, FoldingLastValue)) or isinstance(meta, FoldingLastValue)
            for meta in args[1:]
        )
        if get_origin(hint) is None or not has_folding:
            plain.append(name)
    assert plain == [], f"SubTaskState keys missing FoldingLastValue channel: {plain}"


def test_compiled_subtask_graph_has_no_plain_last_value_channels() -> None:
    """Compiled QA subtask graph must instantiate FoldingLastValue channels for every SubTaskState key."""
    channels = build_subtask_graph().channels
    plain = sorted(key for key in get_type_hints(SubTaskState) if type(channels[key]) is LastValue)
    assert plain == [], f"compiled SubTaskState channels still using plain LastValue: {plain}"


@pytest.mark.parametrize("key", sorted(get_type_hints(SubTaskState)))
def test_every_subtask_state_channel_survives_two_writes_in_one_superstep(key: str) -> None:
    channel = build_subtask_graph().channels[key].copy()
    channel.update([None, None])
