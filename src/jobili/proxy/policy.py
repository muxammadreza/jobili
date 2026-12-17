from __future__ import annotations

from dataclasses import dataclass

from .capabilities import RouteCapability


@dataclass(frozen=True, slots=True)
class ExitBudget:
    """How many provider requests one physical exit may make for a capability.

    Some providers do not limit an exit's request *rate* but the number of requests it makes in a
    rolling window, and sandbox the exit once that number is exceeded; pacing does not help, only
    staying under the count does. The pool keeps a sliding window per (capability, exit): at most
    ``requests`` provider requests in any ``window_seconds``. ``serving_cost`` is what the cheapest
    serving operation costs; an exit with less than that left is spent, and a replaceable route on
    it is retired so its source can bring a fresh exit instead of waiting out the window.
    """

    requests: int
    window_seconds: float
    serving_cost: int = 1

    def __post_init__(self) -> None:
        if self.requests < 1:
            raise ValueError("exit budget must allow at least one request")
        if self.window_seconds <= 0:
            raise ValueError("exit budget window must be positive")
        if not 1 <= self.serving_cost <= self.requests:
            raise ValueError("exit budget serving cost must be between 1 and the request budget")

    @property
    def sustained_rps(self) -> float:
        """Serving operations per second one exit can sustain without being sandboxed."""
        return self.requests / self.serving_cost / self.window_seconds


@dataclass(frozen=True, slots=True)
class RouteRequirement:
    consumer_id: str
    capability: RouteCapability
    preferred_sources: tuple[str, ...] = ()
    preserve_capabilities: tuple[RouteCapability, ...] = ()
    apply_exit_spacing: bool = True
    max_in_flight_per_exit: int | None = None
    exit_budget: ExitBudget | None = None
