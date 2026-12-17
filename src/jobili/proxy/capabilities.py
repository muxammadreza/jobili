from __future__ import annotations

from dataclasses import dataclass

from .models import ProxyMode


@dataclass(frozen=True, slots=True)
class RouteCapability:
    provider_id: str | None
    name: str
    transport_mode: ProxyMode

    @property
    def key(self) -> str:
        provider = self.provider_id or "generic"
        return f"{provider}/{self.name}"


@dataclass(slots=True)
class QualificationRecord:
    qualified_at: float
    expires_at: float
    ewma_latency_ms: float | None
    successes: int = 1

    def refresh(self, *, now: float, ttl_seconds: float, latency_ms: float | None) -> None:
        self.qualified_at = now
        self.expires_at = now + max(float(ttl_seconds), 0.0)
        self.successes += 1
        if latency_ms is not None:
            self.ewma_latency_ms = (
                latency_ms
                if self.ewma_latency_ms is None
                else self.ewma_latency_ms * 0.8 + latency_ms * 0.2
            )
