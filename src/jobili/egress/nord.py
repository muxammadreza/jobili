from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, TypeAdapter, ValidationError
from yarl import URL

from jobili.proxy import ProxyEndpoint
from jobili.transport.http import HttpTransport

from .bootstrap import RoutedHttpxClient
from .errors import EgressSourceError

log = logging.getLogger(__name__)

_CREDENTIALS_URL = "https://api.nordvpn.com/v1/users/services/credentials"
_SERVERS_URL = "https://api.nordvpn.com/v1/servers"
_SOCKS_TECHNOLOGY = "socks"


class NordServiceCredentials(BaseModel):
    username: SecretStr
    password: SecretStr
    nordlynx_private_key: SecretStr


class _NordTechnologyPivot(BaseModel):
    model_config = ConfigDict(extra="ignore")

    status: str | None = None


class _NordTechnology(BaseModel):
    model_config = ConfigDict(extra="ignore")

    identifier: str
    pivot: _NordTechnologyPivot | None = None


class _NordCountry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    code: str | None = None


class _NordLocation(BaseModel):
    model_config = ConfigDict(extra="ignore")

    country: _NordCountry | None = None


class _NordServer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: int
    hostname: str
    station: str | None = None
    status: str
    load: int | None = None
    locations: list[_NordLocation] = Field(default_factory=list)
    technologies: list[_NordTechnology] = Field(default_factory=list)

    @property
    def country_code(self) -> str | None:
        for location in self.locations:
            if location.country is not None and location.country.code:
                return location.country.code.upper()
        return None

    @property
    def supports_online_socks(self) -> bool:
        return any(
            technology.identifier == _SOCKS_TECHNOLOGY
            and technology.pivot is not None
            and technology.pivot.status == "online"
            for technology in self.technologies
        )


_NORD_SERVERS = TypeAdapter(list[_NordServer])


class NordSocksEgressSource:
    source = "nord_socks"
    startup_priority = -10
    deduplicate_exit_ips = True
    publish_qualification_progress = True
    qualification_publish_batch_size = 8
    qualification_attempts = 1
    qualification_snapshot_attempts = 3
    qualification_snapshot_wait_seconds = 1.0
    refresh_immediately = True
    requires_routed_http = True

    def __init__(
        self,
        access_token: SecretStr,
        *,
        max_routes: int,
        catalog_limit: int,
        qualification_concurrency: int,
        refresh_interval_seconds: float,
        source_max_concurrency: int | None = None,
        client: httpx.AsyncClient | None = None,
        standby: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._access_token = access_token
        # Every Nord SOCKS connection is an authenticated session that counts against the
        # account's simultaneous-connection limit, which the managed VPN tunnels share. While
        # ``standby`` reports the VPN source as serving (or still starting), this source
        # publishes nothing so it cannot starve the tunnels into AUTH_FAILED.
        self._standby = standby
        self._standing_by: bool | None = None
        self._catalog_limit = catalog_limit
        self.qualification_target_routes = max_routes
        self.qualification_concurrency = max(qualification_concurrency, 1)
        self.refresh_interval_seconds = max(refresh_interval_seconds, 1.0)
        self.pool_max_concurrency = source_max_concurrency
        self._client: httpx.AsyncClient | RoutedHttpxClient | None = client
        self._closed = False

    async def start(self) -> tuple[ProxyEndpoint, ...]:
        if self._client is None:
            return ()
        return await self._discover_routes()

    def bind_http_transport(self, transport: HttpTransport) -> None:
        if self._client is None:
            self._client = RoutedHttpxClient(transport)

    async def start_remote(self) -> tuple[ProxyEndpoint, ...]:
        return await self._discover_routes()

    async def refresh(self) -> tuple[ProxyEndpoint, ...]:
        return await self._discover_routes()

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True

    async def _discover_routes(self) -> tuple[ProxyEndpoint, ...]:
        if self._standby is not None:
            standing_by = await self._standby()
            if standing_by != self._standing_by:
                log.info("nord_socks_standby" if standing_by else "nord_socks_active")
                self._standing_by = standing_by
            if standing_by:
                return ()
        credentials, servers = await asyncio.gather(
            self._fetch_credentials(),
            self._fetch_servers(),
        )
        username = credentials.username.get_secret_value()
        password = credentials.password.get_secret_value()
        candidates = sorted(
            (server for server in servers if server.status == "online" and server.supports_online_socks),
            key=lambda server: (
                server.load if server.load is not None else 10_000,
                server.hostname,
                server.id,
            ),
        )
        return tuple(
            ProxyEndpoint(
                id=f"nord_socks:{server.id}",
                url=str(
                    URL.build(
                        scheme="socks5h",
                        host=server.hostname,
                        port=1080,
                        user=username,
                        password=password,
                    )
                ),
                source=self.source,
                country=server.country_code,
                max_concurrency=1,
                supports_static=True,
                supports_browser=True,
                trust_class="trusted",
            )
            for server in candidates
        )

    async def _fetch_credentials(self) -> NordServiceCredentials:
        try:
            if self._client is None:
                raise EgressSourceError(self.source, "routed HTTP is unavailable")
            response = await self._client.get(
                _CREDENTIALS_URL,
                auth=("token", self._access_token.get_secret_value()),
                timeout=10.0,
            )
            response.raise_for_status()
            return NordServiceCredentials.model_validate(response.json())
        except (httpx.HTTPError, ValidationError, ValueError, TypeError, RuntimeError) as exc:
            raise EgressSourceError("nord", "credential discovery failed") from exc

    async def _fetch_servers(self) -> list[_NordServer]:
        try:
            if self._client is None:
                raise EgressSourceError(self.source, "routed HTTP is unavailable")
            response = await self._client.get(
                _SERVERS_URL,
                params={
                    "limit": self._catalog_limit,
                    "filters[servers_technologies][identifier]": _SOCKS_TECHNOLOGY,
                },
                timeout=10.0,
            )
            response.raise_for_status()
            return _NORD_SERVERS.validate_python(response.json())
        except (httpx.HTTPError, ValidationError, ValueError, TypeError, RuntimeError) as exc:
            raise EgressSourceError("nord", "server discovery failed") from exc
