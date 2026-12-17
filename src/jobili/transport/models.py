from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

import httpx


@dataclass(frozen=True, slots=True)
class RedirectHop:
    status_code: int
    url: str
    location: str | None


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes | None = None
    follow_redirects: bool = True
    timeout_seconds: float = 15.0
    max_response_bytes: int = 5_000_000


@dataclass(frozen=True, slots=True)
class HttpResponse:
    request_url: str
    final_url: str
    status_code: int
    headers: Mapping[str, str]
    history: tuple[RedirectHop, ...]
    body: bytes
    elapsed_seconds: float
    route_id: str

    @property
    def content_type(self) -> str | None:
        value = httpx.Headers(self.headers).get("content-type")
        return str(value) if value is not None else None

    def text(self) -> str:
        response = httpx.Response(self.status_code, headers=self.headers, content=self.body)
        return response.text
