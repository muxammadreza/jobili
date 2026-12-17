from __future__ import annotations


class ProxyUnavailableError(RuntimeError):
    """Raised when configured proxy endpoints cannot serve a requested route."""


class RouteTransportError(RuntimeError):
    """Sanitized transport failure for one already-selected route."""

    def __init__(self, route_id: str, operation: str) -> None:
        self.route_id = route_id
        self.operation = operation
        super().__init__(f"route {route_id} transport failed during {operation}")
