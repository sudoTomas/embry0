"""In-memory circuit breaker for local/custom model servers (#887).

When a local model server becomes unreachable (HTTP 502/503/504 ->
``ERR_UPSTREAM_HTTP``), ``local_first`` runs fall back to their cloud model
immediately and open a short exponential cooldown so subsequent dispatches
skip the dead server instead of repeatedly failing.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

# Exponential cooldown steps in seconds: 1m, 3m, 10m.
_COOLDOWN_STEPS: tuple[float, ...] = (60.0, 180.0, 600.0)


@dataclass
class _CircuitState:
    failures: int = 0
    open_until: float = 0.0


class LocalServerHealth:
    """Per-server exponential-backoff cooldown for upstream HTTP failures."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        cooldown_steps: tuple[float, ...] = _COOLDOWN_STEPS,
    ) -> None:
        self._clock = clock
        self._cooldown_steps = cooldown_steps or _COOLDOWN_STEPS
        self._states: dict[str, _CircuitState] = {}

    def is_open(self, server: str) -> bool:
        """True while ``server`` is inside an active cooldown window."""
        state = self._states.get(server)
        if state is None:
            return False
        return self._clock() < state.open_until

    def cooldown_remaining(self, server: str) -> float:
        """Seconds left in the server's cooldown (0.0 when closed)."""
        state = self._states.get(server)
        if state is None:
            return 0.0
        return max(0.0, state.open_until - self._clock())

    def record_failure(self, server: str) -> float:
        """Record an upstream HTTP failure and open/extend the cooldown; returns cooldown seconds."""
        state = self._states.setdefault(server, _CircuitState())
        idx = min(state.failures, len(self._cooldown_steps) - 1)
        delay = self._cooldown_steps[idx]
        state.failures += 1
        state.open_until = self._clock() + delay
        return delay

    def record_success(self, server: str) -> None:
        """Reset failure counter and close the circuit for ``server``."""
        self._states.pop(server, None)


_DEFAULT_HEALTH = LocalServerHealth()


def default_local_server_health() -> LocalServerHealth:
    """Process-wide default circuit breaker shared across agent runs."""
    return _DEFAULT_HEALTH
