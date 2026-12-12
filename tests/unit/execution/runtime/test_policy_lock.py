"""``DockerRuntime`` writes the sandbox firewall one operation at a time.

Each helper script lists DOCKER-USER and then inserts or deletes rules by
position, one iptables call after another. Two scripts at once move each
other's rules under them: a delete by the number a listing gave takes whatever
rule is there now, and a fresh block pushed down by another insert falls into
the range its own delete loop clears.

These tests run the runtime's operations concurrently against a stand-in for
the helper that takes the scripts' steps on one shared chain, one iptables
call at a time (``block_replace_script`` and ``EgressEnforcer.clear`` in
``egress.py``, ``build_ensure_script`` in ``isolation.py``). Between a listing
and what the script does with it, the stand-in lets every other task run, as a
helper's next process start would.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Awaitable, Callable
from unittest.mock import MagicMock

import pytest

from embry0.execution.runtime import DockerRuntime
from embry0.execution.runtime import egress as egress_mod
from embry0.execution.runtime import isolation as isolation_mod

#: Yields given to other tasks while a script waits between iptables calls: enough for another operation to finish.
_GAP = 50
#: The isolation chain's jump, which its script moves to the top of DOCKER-USER.
_ISOLATION = ("isolation", "jump")


class _Chain:
    """DOCKER-USER, top first, as (source, target) rules, with each operation's start and end in ``log``."""

    def __init__(self, rules: list[tuple[str, str]] | None = None) -> None:
        self.rules = list(rules or [])
        self.log: list[str] = []
        self.listed: dict[str, asyncio.Event] = {}

    def of(self, source: str) -> list[tuple[str, str]]:
        return [rule for rule in self.rules if rule[0] == source]

    async def gap(self) -> None:
        for _ in range(_GAP):
            await asyncio.sleep(0)

    def number(self, source: str, *, below: int) -> int | None:
        """``iptables -S DOCKER-USER | awk``: the 1-based number of the first rule of ``source`` past ``below``."""
        for number, rule in enumerate(self.rules, 1):
            if number > below and rule[0] == source:
                return number
        return None

    def delete(self, number: int) -> None:
        """``iptables -D DOCKER-USER <number>``, which fails past the end of the chain."""
        if number > len(self.rules):
            raise RuntimeError(f"iptables: Index of deletion too big ({number} of {len(self.rules)})")
        del self.rules[number - 1]

    def event(self, name: str) -> asyncio.Event:
        return self.listed.setdefault(name, asyncio.Event())


def _block(source: str, destinations: list[str]) -> list[tuple[str, str]]:
    """What ``block_replace_script`` leaves for ``source``, top first: the declared RETURNs, then the jump."""
    return [(source, f"return {d}") for d in destinations] + [(source, "jump")]


class _Enforcer:
    def __init__(self, chain: _Chain, addresses: dict[str, str]) -> None:
        self._chain = chain
        self._addresses = addresses

    async def container_ip(self, container: str, network: str = "sandbox-internet", *, gone_ok: bool = False):
        return self._addresses.get(container)

    async def ensure_helper_image(self) -> None:
        return None

    async def apply(self, source_ip: str, allowed_destinations: list[str], proxy_ips=()) -> None:
        chain = self._chain
        chain.log.append(f"begin apply {source_ip}")
        for rule in reversed(_block(source_ip, allowed_destinations)):
            chain.rules.insert(0, rule)  # iptables -I DOCKER-USER 1 ...
        keep = len(allowed_destinations) + 1
        chain.event(f"inserted {source_ip}").set()
        await chain.gap()
        while (number := chain.number(source_ip, below=keep)) is not None:
            await chain.gap()
            chain.delete(number)
        chain.log.append(f"end apply {source_ip}")

    async def clear(self, source_ip: str) -> None:
        chain = self._chain
        chain.log.append(f"begin clear {source_ip}")
        while (number := chain.number(source_ip, below=0)) is not None:
            chain.event(f"listed {source_ip}").set()
            await chain.gap()
            chain.delete(number)
        chain.log.append(f"end clear {source_ip}")

    async def refresh(self, proxy_ips, internet_subnets) -> list[str]:
        self._chain.log.append("begin refresh")
        await self._chain.gap()
        self._chain.log.append("end refresh")
        return []


class _Isolation:
    def __init__(self, chain: _Chain) -> None:
        self._chain = chain

    async def ensure(self, proxy_names) -> list[str]:
        chain = self._chain
        chain.log.append("begin isolation")
        # One iptables-restore: the old jump out, the new one in at the top. Then the script lists to verify.
        chain.rules = [_ISOLATION] + [rule for rule in chain.rules if rule != _ISOLATION]
        await chain.gap()
        chain.log.append("end isolation")
        return ["172.18.0.2"]


class _Network:
    """``docker network inspect``: who holds which address when the request is made."""

    def __init__(self) -> None:
        self.holders: dict[str, str] = {}

    async def inspect(self, name: str) -> dict[str, object]:
        listed = {cid: {"Name": cid, "IPv4Address": f"{ip}/16"} for cid, ip in self.holders.items()}
        await asyncio.sleep(0)
        return {"Containers": listed}


def _runtime(monkeypatch, chain: _Chain, addresses: dict[str, str]) -> tuple[DockerRuntime, _Network]:
    network = _Network()
    client = MagicMock()
    client.inspect_network = network.inspect
    monkeypatch.setattr(egress_mod, "EgressEnforcer", lambda _client, *a, **k: _Enforcer(chain, addresses))
    monkeypatch.setattr(isolation_mod, "SandboxIsolation", lambda _client, *a, **k: _Isolation(chain))
    return DockerRuntime(client), network


async def _second_while_first_waits(
    chain: _Chain, first: Awaitable[object], waits_at: str, second: Callable[[], Awaitable[object]]
) -> list[object]:
    """Start ``first``; once it is between iptables calls at ``waits_at``, start ``second``; wait for both."""
    first_task = asyncio.ensure_future(first)
    await asyncio.wait_for(chain.event(waits_at).wait(), timeout=5)
    second_task = asyncio.ensure_future(second())
    return list(await asyncio.gather(first_task, second_task, return_exceptions=True))


def _serial(log: list[str]) -> bool:
    """Every operation ends before the next one begins."""
    return all(
        log[i].startswith("begin") and log[i + 1] == "end" + log[i][len("begin") :] for i in range(0, len(log), 2)
    )


@pytest.mark.asyncio
async def test_two_creates_each_keep_their_whole_block(monkeypatch) -> None:
    chain = _Chain()
    runtime, _network = _runtime(monkeypatch, chain, {"sbx-a": "172.20.0.2", "sbx-b": "172.20.0.3"})

    results = await _second_while_first_waits(
        chain,
        runtime.attach_policy("sbx-a", allowed_destinations=["192.168.1.10"], reachable_containers=[]),
        "inserted 172.20.0.2",
        lambda: runtime.attach_policy("sbx-b", allowed_destinations=[], reachable_containers=[]),
    )

    assert results == ["172.20.0.2", "172.20.0.3"], f"an attach failed: {results}"
    assert chain.of("172.20.0.2") == _block("172.20.0.2", ["192.168.1.10"]), (
        f"the first sandbox lost rules to the second's write: {chain.rules}"
    )
    assert chain.of("172.20.0.3") == _block("172.20.0.3", []), f"the second sandbox's block is not whole: {chain.rules}"
    assert _serial(chain.log), f"the two writes overlapped: {chain.log}"


@pytest.mark.asyncio
async def test_isolation_while_a_create_writes_leaves_its_block_whole(monkeypatch) -> None:
    chain = _Chain([_ISOLATION])
    runtime, _network = _runtime(monkeypatch, chain, {"sbx-a": "172.20.0.2"})

    results = await _second_while_first_waits(
        chain,
        runtime.attach_policy("sbx-a", allowed_destinations=[], reachable_containers=[]),
        "inserted 172.20.0.2",
        lambda: runtime.ensure_isolation(["git-proxy"]),
    )

    assert results == ["172.20.0.2", ["172.18.0.2"]], f"an operation failed: {results}"
    assert chain.of("172.20.0.2") == _block("172.20.0.2", []), (
        f"the sandbox lost rules when the isolation jump moved: {chain.rules}"
    )
    assert chain.rules[0] == _ISOLATION, f"the isolation jump is not at the top: {chain.rules}"
    assert _serial(chain.log), f"the two writes overlapped: {chain.log}"


@pytest.mark.asyncio
async def test_a_destroy_does_not_take_the_rules_of_a_create_on_another_address(monkeypatch) -> None:
    """The destroy's clear deletes by the number its listing gave; the create's insert moves every rule down."""
    chain = _Chain(_block("172.20.0.2", []))
    runtime, _network = _runtime(monkeypatch, chain, {"sbx-b": "172.20.0.3"})

    results = await _second_while_first_waits(
        chain,
        runtime.detach_policy("sbx-a", address="172.20.0.2"),
        "listed 172.20.0.2",
        lambda: runtime.attach_policy("sbx-b", allowed_destinations=[], reachable_containers=[]),
    )

    assert results == [None, "172.20.0.3"], f"an operation failed: {results}"
    assert chain.of("172.20.0.3") == _block("172.20.0.3", []), (
        f"the new sandbox lost rules to the destroy's clear: {chain.rules}"
    )
    assert chain.of("172.20.0.2") == [], f"the removed sandbox's rules are still there: {chain.rules}"
    assert _serial(chain.log), f"the two writes overlapped: {chain.log}"


@pytest.mark.asyncio
async def test_a_destroy_does_not_take_the_rules_of_a_create_given_its_address(monkeypatch) -> None:
    """The daemon gives the removed sandbox's address to the next container on the network. That container
    joins after the destroy found the address free, and its rules are written for the same address."""
    chain = _Chain(_block("172.20.0.2", []))
    runtime, network = _runtime(monkeypatch, chain, {"sbx-b": "172.20.0.2"})

    async def join_and_attach() -> str:
        network.holders["sbx-b"] = "172.20.0.2"
        return await runtime.attach_policy("sbx-b", allowed_destinations=["192.168.1.10"], reachable_containers=[])

    results = await _second_while_first_waits(
        chain, runtime.detach_policy("sbx-a", address="172.20.0.2"), "listed 172.20.0.2", join_and_attach
    )

    assert results == [None, "172.20.0.2"], f"an operation failed: {results}"
    assert chain.of("172.20.0.2") == _block("172.20.0.2", ["192.168.1.10"]), (
        f"the new sandbox at the reused address lost rules to the destroy's clear: {chain.rules}"
    )
    assert _serial(chain.log), f"the two writes overlapped: {chain.log}"


@pytest.mark.asyncio
async def test_a_create_given_the_address_between_the_check_and_the_clear_keeps_its_block(monkeypatch) -> None:
    """The destroy's check that no container holds the address and its clear are one write: a sandbox that joins
    with the address while the destroy reads the network waits for the clear, and its own block survives it."""
    chain = _Chain(_block("172.20.0.2", []))
    runtime, network = _runtime(monkeypatch, chain, {"sbx-b": "172.20.0.2"})
    inspected = asyncio.Event()
    plain = network.inspect

    async def inspect_slowly(name: str) -> dict[str, object]:
        listing = await plain(name)
        inspected.set()
        await chain.gap()
        return listing

    runtime.client.inspect_network = inspect_slowly

    async def join_and_attach() -> str:
        network.holders["sbx-b"] = "172.20.0.2"
        return await runtime.attach_policy("sbx-b", allowed_destinations=[], reachable_containers=[])

    destroy = asyncio.ensure_future(runtime.detach_policy("sbx-a", address="172.20.0.2"))
    await asyncio.wait_for(inspected.wait(), timeout=5)
    results = await asyncio.gather(destroy, join_and_attach(), return_exceptions=True)

    assert results == [None, "172.20.0.2"], f"an operation failed: {results}"
    assert chain.of("172.20.0.2") == _block("172.20.0.2", []), (
        f"the sandbox given the address lost its block to a clear decided before it joined: {chain.rules}"
    )


@pytest.mark.parametrize(
    "operation",
    [
        pytest.param(
            lambda rt: rt.attach_policy("sbx-a", allowed_destinations=[], reachable_containers=[]), id="attach"
        ),
        pytest.param(lambda rt: rt.detach_policy("sbx-a", address="172.20.0.2"), id="detach"),
        pytest.param(lambda rt: rt.refresh_egress(["git-proxy"]), id="refresh"),
        pytest.param(lambda rt: rt.ensure_isolation(["git-proxy"]), id="isolation"),
    ],
)
@pytest.mark.asyncio
async def test_every_firewall_write_waits_for_the_one_in_progress(monkeypatch, operation) -> None:
    chain = _Chain(_block("172.20.0.2", []))
    runtime, _network = _runtime(monkeypatch, chain, {"sbx-a": "172.20.0.2", "sbx-z": "172.20.0.9"})
    runtime.client.inspect_network = _refresh_aware(runtime.client.inspect_network)

    results = await _second_while_first_waits(
        chain,
        runtime.attach_policy("sbx-z", allowed_destinations=[], reachable_containers=[]),
        "inserted 172.20.0.9",
        lambda: operation(runtime),
    )

    assert not [r for r in results if isinstance(r, BaseException)], f"an operation failed: {results}"
    assert chain.log[:2] == ["begin apply 172.20.0.9", "end apply 172.20.0.9"], (
        f"an operation began while another was writing: {chain.log}"
    )


def _refresh_aware(inspect: Callable[[str], Awaitable[dict[str, object]]]):
    """The network as refresh_egress reads it too: an IPv4 subnet to convert rules within."""

    async def with_subnet(name: str) -> dict[str, object]:
        network = await inspect(name)
        return {**network, "IPAM": {"Config": [{"Subnet": "172.20.0.0/16"}]}}

    return with_subnet


class _Daemon:
    """A docker client whose helper containers outlive it, as the CLI's do.

    ``run`` starts a helper and waits for it; a cancel or a timeout ends that wait and leaves the helper running,
    as killing the ``docker run`` client leaves its container. ``wait`` and ``rm -f`` act on a helper by its
    ``--name``. A helper writes once its address's gate opens; ``log`` records when each starts, writes and is
    killed.
    """

    def __init__(self, addresses: dict[str, str]) -> None:
        self.addresses = addresses
        self.client_times_out: set[str] = set()
        self.helpers_stuck = False
        self.log: list[str] = []
        self._gates: dict[str, asyncio.Event] = {}
        self._started: dict[str, asyncio.Event] = {}
        self._helpers: dict[str, asyncio.Future] = {}

    def gate(self, address: str) -> asyncio.Event:
        return self._gates.setdefault(address, asyncio.Event())

    def started(self, address: str) -> asyncio.Event:
        return self._started.setdefault(address, asyncio.Event())

    def kill_all(self) -> None:
        for helper in self._helpers.values():
            helper.cancel()

    def _build_base_cmd(self) -> list[str]:
        return ["docker"]

    async def _helper(self, address: str) -> str:
        self.log.append(f"start {address}")
        self.started(address).set()
        try:
            await self.gate(address).wait()
        except asyncio.CancelledError:
            self.log.append(f"killed {address}")
            raise
        self.log.append(f"wrote {address}")
        return ""

    async def run_cmd(self, cmd: list[str], timeout: int = 60, **_kwargs: object) -> str:
        verb, target = cmd[1], cmd[-1]
        if verb == "inspect":
            return self.addresses.get(target, "") + "\n"
        if verb == "image":
            return ""
        if verb == "run":
            jump = re.search(r"-s (\S+) -j", target)
            assert jump, f"not an egress write: {target}"
            address = jump.group(1)
            name = cmd[cmd.index("--name") + 1] if "--name" in cmd else f"unnamed-{len(self._helpers)}"
            helper = self._helpers[name] = asyncio.ensure_future(self._helper(address))
            if address in self.client_times_out:
                await self.started(address).wait()
                raise TimeoutError(f"docker command timed out after {timeout}s")
            return await asyncio.shield(helper)
        helper = self._helpers.get(target)
        if verb == "wait":
            if helper is None or helper.done():
                raise RuntimeError(f"Docker command failed: No such container: {target}")
            if self.helpers_stuck:
                raise TimeoutError(f"docker command timed out after {timeout}s")
            await asyncio.shield(helper)
            return "0"
        if verb == "rm":
            if helper is not None and not helper.done():
                helper.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await helper
            return ""
        raise AssertionError(f"unexpected docker command: {cmd}")


@pytest.mark.parametrize("how", ["cancel", "cancel-twice", "timeout", "timeout-then-cancel", "stuck"])
@pytest.mark.asyncio
async def test_a_write_holds_the_lock_until_its_helper_has_stopped(how) -> None:
    """A cancel or a timeout kills the docker client, not the helper container, which goes on writing. The next
    write starts only once that helper has finished, or, when it does not finish in time, has been removed."""
    daemon = _Daemon({"sbx-a": "172.20.0.2", "sbx-b": "172.20.0.3"})
    daemon.gate("172.20.0.3").set()
    if how in ("timeout", "timeout-then-cancel", "stuck"):
        daemon.client_times_out.add("172.20.0.2")
    daemon.helpers_stuck = how == "stuck"
    runtime = DockerRuntime(daemon)
    try:
        first = asyncio.ensure_future(runtime.attach_policy("sbx-a", allowed_destinations=[], reachable_containers=[]))
        await asyncio.wait_for(daemon.started("172.20.0.2").wait(), timeout=5)
        if how.startswith("cancel"):
            first.cancel()
        second = asyncio.ensure_future(runtime.attach_policy("sbx-b", allowed_destinations=[], reachable_containers=[]))
        for _ in range(_GAP * 4):
            await asyncio.sleep(0)
        if how in ("cancel-twice", "timeout-then-cancel"):  # while the first helper is still running
            first.cancel()
            for _ in range(_GAP * 4):
                await asyncio.sleep(0)
        if how != "stuck":
            assert "start 172.20.0.3" not in daemon.log, (
                f"a write began while the helper of a write whose client ended still ran: {daemon.log}"
            )
            daemon.gate("172.20.0.2").set()
        results = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), timeout=5)
    finally:
        daemon.kill_all()

    ended = "killed 172.20.0.2" if how == "stuck" else "wrote 172.20.0.2"
    assert daemon.log == ["start 172.20.0.2", ended, "start 172.20.0.3", "wrote 172.20.0.3"], (
        f"the next write did not wait for the first helper to stop: {daemon.log}"
    )
    raised = asyncio.CancelledError if "cancel" in how else TimeoutError
    assert isinstance(results[0], raised), f"the first write ended with {results[0]!r}, not {raised.__name__}"
    assert results[1] == "172.20.0.3", f"the second write failed: {results[1]!r}"
