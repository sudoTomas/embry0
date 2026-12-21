"""Unit tests for LocalServerHealth circuit breaker (#887)."""

from __future__ import annotations

from embry0.services.local_server_health import LocalServerHealth


def test_circuit_opens_with_exponential_cooldown_and_resets_on_success() -> None:
    now = [100.0]
    health = LocalServerHealth(clock=lambda: now[0], cooldown_steps=(60.0, 180.0, 600.0))

    assert not health.is_open("srv-1")
    assert health.cooldown_remaining("srv-1") == 0.0

    # First failure -> 60s cooldown.
    assert health.record_failure("srv-1") == 60.0
    assert health.is_open("srv-1")
    assert health.cooldown_remaining("srv-1") == 60.0
    assert not health.is_open("srv-2"), "cooldown is scoped per server"

    # Half-open once cooldown elapses.
    now[0] = 160.0
    assert not health.is_open("srv-1")

    # Second consecutive failure -> 180s cooldown; third -> 600s; fourth caps at 600s.
    assert health.record_failure("srv-1") == 180.0
    now[0] = 340.0
    assert health.record_failure("srv-1") == 600.0
    now[0] = 940.0
    assert health.record_failure("srv-1") == 600.0

    # A successful call closes the circuit and resets the backoff step.
    health.record_success("srv-1")
    assert not health.is_open("srv-1")
    assert health.record_failure("srv-1") == 60.0
