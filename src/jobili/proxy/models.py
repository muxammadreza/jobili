from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

ProxyMode = Literal["browser", "static"]
ProxyTrustClass = Literal["trusted", "untrusted_public"]
RouteRetirementReason = Literal["success_budget", "reputation_failure", "exit_budget"]


@dataclass(frozen=True, slots=True)
class ProxyEndpoint:
    id: str
    url: str = field(repr=False)
    source: str = "manual"
    country: str | None = None
    observed_exit_ip: str | None = None
    max_concurrency: int = 4
    rps: float = 4.0
    supports_browser: bool = True
    supports_static: bool = True
    trust_class: ProxyTrustClass = "trusted"
    retire_after_successes: int | None = None
    replaceable: bool = False

    def supports(self, mode: ProxyMode) -> bool:
        if mode == "browser":
            return self.supports_browser
        return self.supports_static

    @property
    def scheme(self) -> str:
        return self.url.split(":", 1)[0]


@dataclass(frozen=True, slots=True)
class RetiredRoute:
    source: str
    route_id: str
    reason: RouteRetirementReason
