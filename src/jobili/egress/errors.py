from __future__ import annotations


class EgressError(RuntimeError):
    """Base class for sanitized provider-neutral egress failures."""


class EgressSourceError(EgressError):
    def __init__(self, source: str, reason: str) -> None:
        self.source = source
        self.reason = reason
        super().__init__(f"egress source {source}: {reason}")


class EgressQualificationError(EgressError):
    def __init__(self, route_id: str, reason: str = "qualification failed") -> None:
        self.route_id = route_id
        self.reason = reason
        super().__init__(f"egress route {route_id}: {reason}")


class EgressProcessError(EgressError):
    def __init__(self, source: str, reason: str) -> None:
        self.source = source
        self.reason = reason
        super().__init__(f"egress helper {source}: {reason}")
