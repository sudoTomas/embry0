"""The smoke script docs/teams.md gives operators runs, against fakes, as the doc says it does.

An operator runs it on a development tenant, where no test can; this runs
the very block the doc holds, so a rename in the code it calls fails here
rather than on the operator's tenant.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.unit.interactive.teams import teams

DOC = Path(__file__).resolve().parents[4] / "docs" / "teams.md"
MARKER = "<!-- teams-smoke-script:"
ROW = {
    "id": "chat-0123456789ab",
    "kind": "personal",
    "state": "active",
    "conversation_id": "a:1PersonalChat",
    "service_url": "https://smba.trafficmanager.net/emea/",
    "tenant_id": "11111111-2222-3333-4444-555555555555",
}


def _script() -> dict[str, Any]:
    text = DOC.read_text() if DOC.exists() else ""
    assert MARKER in text, "docs/teams.md holds the smoke script after its marker"
    block = re.search(r"```python\n(.*?)```", text[text.index(MARKER) :], re.S)
    assert block is not None, "the marker is followed by a python block"
    namespace: dict[str, Any] = {"__name__": "teams_smoke"}
    exec(compile(block.group(1), str(DOC), "exec"), namespace)
    return namespace


class _Connector:
    def __init__(self) -> None:
        self.sent: list[tuple[Any, ...]] = []
        self.updated: list[tuple[Any, ...]] = []

    async def send(self, *args: Any) -> str:
        self.sent.append(args)
        return "1:smoke"

    async def update(self, *args: Any) -> None:
        self.updated.append(args)


def _opened(connector: _Connector, *, installation: str | None = "inst-1", row: Any = ROW, chats: Any = ()) -> Any:
    async def get(ref: str) -> dict[str, Any] | None:
        return dict(row) if row is not None and ref == row["id"] else None

    async def fetch(query: str, *args: Any) -> list[dict[str, Any]]:
        assert "FROM chat_conversations" in query
        if args:  # check: the stored personal chats of the account named
            return [dict(chat) for chat in chats]
        return [dict(ROW, state="active", name=None, platform_user_id="29:1Pat", updated_at=None)]

    async def installation_id(user: str) -> str | None:
        return installation

    scopes: list[str] = []

    async def token(scope: str) -> str:
        scopes.append(scope)
        return "at-never-printed"

    closed: list[bool] = []

    async def aclose() -> None:
        closed.append(True)

    async def integration_get() -> dict[str, Any]:
        return {"teams_app_id": "0f0e0d0c-0000-1111-2222-333344445555"}

    return SimpleNamespace(
        integration=SimpleNamespace(get=integration_get),
        teams=SimpleNamespace(
            channel=teams("channel").TeamsChannel(connector),
            graph=SimpleNamespace(installation_id=installation_id),
            tokens=SimpleNamespace(token=token),
        ),
        scopes=scopes,
        conversations=SimpleNamespace(get=get),
        db=SimpleNamespace(fetch=fetch),
        aclose=aclose,
        closed=closed,
    )


async def test_send_and_answered_send_the_card_and_edit_it(capsys: pytest.CaptureFixture[str]) -> None:
    script = _script()
    connector = _Connector()
    opened = _opened(connector)
    await script["main"]("send", ROW["id"], opened=opened)
    ((service_url, conversation, activity),) = connector.sent
    assert (service_url, conversation) == (ROW["service_url"], ROW["conversation_id"])
    content = activity["attachments"][0]["content"]
    assert content == teams("renderer").render_open(script["CARD"], card_id="smoke-test")
    assert "1:smoke" in capsys.readouterr().out
    await script["main"]("answered", ROW["id"], "1:smoke", opened=opened)
    ((_, _, message_id, edited),) = connector.updated
    assert message_id == "1:smoke"
    assert edited["attachments"][0]["content"] == teams("renderer").render_view(
        script["CARD"], "answered", card_id="smoke-test"
    )
    assert opened.closed == [True, True], "each run closes what it opened"


async def test_status_signin_and_check_print_what_they_found(capsys: pytest.CaptureFixture[str]) -> None:
    script = _script()
    await script["main"]("status", opened=_opened(_Connector()))
    assert "chat-0123456789ab personal active - 29:1Pat" in capsys.readouterr().out
    opened = _opened(_Connector())
    await script["main"]("signin", opened=opened)
    said = capsys.readouterr().out
    assert said.split() == ["connector:", "ok", "graph:", "ok"] and "at-never-printed" not in said
    assert opened.scopes == [teams("connector").CONNECTOR_SCOPE, teams("connector").GRAPH_SCOPE]
    await script["main"]("check", "pat@example.com", opened=_opened(_Connector()))
    assert capsys.readouterr().out.strip() == "installed inst-1"
    await script["main"]("check", "pat@example.com", opened=_opened(_Connector(), installation=None))
    assert capsys.readouterr().out.strip() == "not installed"


async def test_check_says_whether_each_stored_chat_is_a_personal_one_by_its_id(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first real install confirms that a personal chat's id is in the form Microsoft documents."""
    oid = "00000000-aaaa-bbbb-cccc-000000000001"
    app = "0f0e0d0c-0000-1111-2222-333344445555"
    chats = [
        {"id": "chat-0123456789ab", "conversation_id": "a:1PersonalChat", "entra_object_id": oid, "person_id": "per-1"},
        {
            "id": "chat-0123456789cd",
            "conversation_id": f"19:{oid}_{app}@unq.gbl.spaces",
            "entra_object_id": oid,
            "person_id": None,
        },
        {
            "id": "chat-0123456789ef",
            "conversation_id": f"19:{oid}_{oid[:-1]}2@unq.gbl.spaces",
            "entra_object_id": None,
            "person_id": None,
        },
    ]
    await _script()["main"]("check", "pat@example.com", opened=_opened(_Connector(), chats=chats))
    assert capsys.readouterr().out.splitlines() == [
        "installed inst-1",
        "chat chat-0123456789ab: personal, linked to per-1",
        "chat chat-0123456789cd: personal, linked to no one",
        "chat chat-0123456789ef: NOT a personal chat by its id, linked to no one",
    ]


async def test_the_script_installs_nothing() -> None:
    assert "install(" not in DOC.read_text().split(MARKER, 1)[1].split("```", 2)[1], "the smoke test only reads Graph"


@pytest.mark.parametrize(
    "row", [None, dict(ROW, state="uninstalled_by_user"), dict(ROW, state="installing", conversation_id=None)]
)
async def test_send_refuses_a_chat_it_cannot_reach(row: Any) -> None:
    connector = _Connector()
    opened = _opened(connector, row=row)
    with pytest.raises(SystemExit) as stopped:
        await _script()["main"]("send", ROW["id"], opened=opened)
    assert "no active conversation" in str(stopped.value.code)
    assert connector.sent == [] and opened.closed == [True]


async def test_an_unknown_verb_prints_the_usage() -> None:
    with pytest.raises(SystemExit) as stopped:
        await _script()["main"]("nonsense", opened=_opened(_Connector()))
    assert "status | signin | send CHAT" in str(stopped.value.code)
